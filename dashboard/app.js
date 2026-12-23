// T3 event workflow dashboard.
// Plain JavaScript, no dependencies, talks only to this server's /api/ routes.
(function () {
  "use strict";

  const ROLES = ["lead", "implementer", "reviewer", "devops", "docs"];
  const MODEL_ROLES = ["orchestrator", ...ROLES];
  const SWITCHES = ["lead", "reviewer", "devops", "docs", "ci", "jevEffort", "decide"];
  const STANDARD_EFFORTS = ["low", "medium", "high", "xhigh", "max"];
  const FINISHED_STATES = new Set(["merged", "dropped", "unchanged"]);
  const WORKING_STATES = new Set(["implementing", "reviewing", "merging"]);
  const ATTENTION_STATES = new Set(["asking", "blocked", "ci_failed"]);
  const THEME_KEY = "t3wf-dashboard-theme";
  const LANG_KEY = "t3wf-dashboard-lang";
  const FLOW_KEY = "t3wf-dashboard-project";
  const SHORTCUT_NAME = "T3 Lineup";
  const DASHBOARD_CMD = "t3-workflow dashboard";

  const app = {
    strings: null,
    lang: document.documentElement.lang === "ar" ? "ar" : "en",
    theme: document.documentElement.dataset.theme === "light" ? "light" : "dark",
    pluralRules: {},
    route: { view: "flow", ids: [] },
    currentHash: window.location.hash || "#/",
    flowProject: null,
    flow: null, // A fresh object for every selection, even when switching away and back.
    locked: false,
    networkError: null,
    state: null, // { t3Running, projects: [{ id, name, answered, control, error? }] }
    catalog: null, // { known, providers, models, reason? }
    settingsById: {}, // { [pid]: settingsSnapshot }
    projectErrors: {}, // { [pid]: { status, error } }
    staged: {}, // { [pid]: { [fieldKey]: value } }
    applyAllRoles: {}, // { [role]: true } on the single-project page
    loadedAt: null,
    busy: false,
    lastResults: null, // { kind: "save"|"action", entries: [...] }
    pendingDryRun: null, // { plan, response }
    pendingLeaveAction: null,
    pickerContext: null,
    multiMenuOpen: false,
    taskFilter: {}, // { [pid]: "active"|"queued"|"open"|"finished" }
    expandedTasks: {}, // { [`${pid}:${taskId}`]: true }
    showFinishedPlans: {}, // { [pid]: true }
    openDetails: { modelsSwitches: false, otherDetails: false },
    suppressHashPrompt: false,
  };

  // ---------- DOM helpers ----------
  const $ = (id) => document.getElementById(id);

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === null || v === undefined || v === false) continue;
        if (k === "class") node.className = v;
        else if (k === "text") node.textContent = String(v);
        else if (k === "checked") node.checked = Boolean(v);
        else if (k === "disabled") node.disabled = Boolean(v);
        else if (k === "hidden") node.hidden = Boolean(v);
        else if (k === "value") node.value = String(v);
        else if (k === "open") node.open = Boolean(v);
        else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
        else node.setAttribute(k, v === true ? "" : String(v));
      }
    }
    if (children !== undefined && children !== null) appendChildren(node, children);
    return node;
  }

  function appendChildren(parent, children) {
    if (Array.isArray(children)) {
      for (const c of children) appendChildren(parent, c);
    } else if (children instanceof Node) {
      parent.appendChild(children);
    } else if (children !== null && children !== undefined && children !== false) {
      parent.appendChild(document.createTextNode(String(children)));
    }
  }

  function bdiLtr(value) {
    return el("bdi", { dir: "ltr", text: value });
  }

  function bdiAuto(value) {
    return el("bdi", { dir: "auto", text: value });
  }

  function codeLtr(value) {
    return el("code", { dir: "ltr", text: value });
  }

  // ---------- i18n ----------
  function getPluralRules(lang) {
    if (!app.pluralRules[lang]) {
      app.pluralRules[lang] = new Intl.PluralRules(lang);
    }
    return app.pluralRules[lang];
  }

  function rawString(key) {
    const table = app.strings && (app.strings[app.lang] || app.strings.en);
    if (table && Object.prototype.hasOwnProperty.call(table, key)) return table[key];
    const fallback = app.strings && app.strings.en;
    if (fallback && Object.prototype.hasOwnProperty.call(fallback, key)) return fallback[key];
    return key;
  }

  function formatPlain(template, params) {
    if (!params) return String(template);
    return String(template).replace(/\{(\w+)\}/g, (_, k) =>
      Object.prototype.hasOwnProperty.call(params, k) ? String(params[k]) : "{" + k + "}"
    );
  }

  function t(key, params) {
    return formatPlain(rawString(key), params);
  }

  function tp(key, count, params) {
    const entry = rawString(key);
    const num = Number(count) || 0;
    let template;
    if (entry && typeof entry === "object") {
      const cat = getPluralRules(app.lang).select(num);
      template = entry[cat] || entry.other || Object.values(entry)[0] || key;
    } else {
      template = String(entry);
    }
    return formatPlain(template, Object.assign({ n: num }, params || {}));
  }

  function renderTemplate(template, nodes) {
    const frag = document.createDocumentFragment();
    const parts = String(template).split(/(\{\w+\})/g);
    for (const part of parts) {
      const match = /^\{(\w+)\}$/.exec(part);
      if (match && nodes && Object.prototype.hasOwnProperty.call(nodes, match[1])) {
        appendChildren(frag, nodes[match[1]]);
      } else if (part) {
        frag.appendChild(document.createTextNode(part));
      }
    }
    return frag;
  }

  function tn(key, nodes) {
    return renderTemplate(rawString(key), nodes);
  }

  function tpn(key, count, nodes) {
    const entry = rawString(key);
    const num = Number(count) || 0;
    let template;
    if (entry && typeof entry === "object") {
      const cat = getPluralRules(app.lang).select(num);
      template = entry[cat] || entry.other || Object.values(entry)[0] || key;
    } else {
      template = String(entry);
    }
    return renderTemplate(template, Object.assign({ n: String(num) }, nodes || {}));
  }

  // Static label helpers so every key in strings.json is written plainly for tests.
  function stateLabel(control) {
    if (control === "active") return t("state.active");
    if (control === "paused") return t("state.paused");
    if (control === "stopped") return t("state.stopped");
    return t("state.mixed");
  }

  function roleLabel(role) {
    if (role === "orchestrator") return t("role.orchestrator");
    if (role === "lead") return t("role.lead");
    if (role === "implementer") return t("role.implementer");
    if (role === "reviewer") return t("role.reviewer");
    if (role === "devops") return t("role.devops");
    if (role === "docs") return t("role.docs");
    return role;
  }

  function switchLabel(key) {
    if (key === "lead") return t("switch.lead");
    if (key === "reviewer") return t("switch.reviewer");
    if (key === "devops") return t("switch.devops");
    if (key === "docs") return t("switch.docs");
    if (key === "ci") return t("switch.ci");
    if (key === "jevEffort") return t("switch.jevEffort");
    if (key === "decide") return t("switch.decide");
    return key;
  }

  function switchDesc(key) {
    if (key === "lead") return t("switch.leadDesc");
    if (key === "reviewer") return t("switch.reviewerDesc");
    if (key === "devops") return t("switch.devopsDesc");
    if (key === "docs") return t("switch.docsDesc");
    if (key === "ci") return t("switch.ciDesc");
    if (key === "jevEffort") return t("switch.jevEffortDesc");
    if (key === "decide") return t("switch.decideDesc");
    return "";
  }

  function taskStateLabel(state) {
    if (state === "waiting") return t("tasks.state.waiting");
    if (state === "ready") return t("tasks.state.ready");
    if (state === "implementing") return t("tasks.state.implementing");
    if (state === "review_needed") return t("tasks.state.review_needed");
    if (state === "reviewing") return t("tasks.state.reviewing");
    if (state === "approved") return t("tasks.state.approved");
    if (state === "asking") return t("tasks.state.asking");
    if (state === "confirmed") return t("tasks.state.confirmed");
    if (state === "merging") return t("tasks.state.merging");
    if (state === "ci_failed") return t("tasks.state.ci_failed");
    if (state === "pipeline_wait") return t("tasks.state.pipeline_wait");
    if (state === "blocked") return t("tasks.state.blocked");
    if (state === "merged") return t("tasks.state.merged");
    if (state === "dropped") return t("tasks.state.dropped");
    if (state === "unchanged") return t("tasks.state.unchanged");
    return state;
  }

  function planStatusLabel(status) {
    if (status === "done") return t("tasks.planStatus.done");
    return t("tasks.planStatus.open");
  }

  function sourceLabel(src) {
    if (src === "task") return t("source.task");
    if (src === "project" || src === "pick") return t("source.project");
    return t("source.default");
  }

  function formatTime(date) {
    if (!date) return "";
    try {
      return new Intl.DateTimeFormat(app.lang === "ar" ? "ar" : "en", {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      }).format(date);
    } catch (e) {
      return date.toTimeString().slice(0, 8);
    }
  }

  // ---------- theme & language ----------
  function applyChrome() {
    const root = document.documentElement;
    root.lang = app.lang;
    root.dir = app.lang === "ar" ? "rtl" : "ltr";
    root.dataset.theme = app.theme;

    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", app.theme === "dark" ? "#000000" : "#fcfcfc");

    if (!app.strings) return;
    document.title = t("app.title");
    $("skip-link").textContent = t("app.skipToContent");
    $("brand-sub").textContent = t("app.subtitle");
    $("reload-btn-text").textContent = t("nav.reload");
    $("reload-btn").setAttribute("aria-label", t("nav.reload"));
    $("lang-btn").textContent = t("nav.langSwitch");
    $("lang-btn").setAttribute("aria-label", t("nav.langSwitchLabel"));

    $("nav-pills").setAttribute("aria-label", t("nav.viewsLabel"));
    $("nav-flow-btn").textContent = t("nav.flow");
    $("nav-projects-btn").textContent = t("nav.home");
    $("nav-multi-btn").textContent = t("nav.multi");

    const themeLabel = app.theme === "dark" ? t("nav.themeToLight") : t("nav.themeToDark");
    $("theme-btn").setAttribute("aria-label", themeLabel);
    $("theme-btn").setAttribute("title", themeLabel);

    $("save-dialog-title").textContent = t("save.dialogTitle");
    $("save-cancel-btn").textContent = t("save.cancel");
    $("save-confirm-btn").textContent = t("save.confirm");
    $("model-search-label").textContent = t("picker.searchLabel");
    $("model-search").placeholder = t("picker.searchPlaceholder");
    $("model-close-btn").textContent = t("picker.close");
    $("leave-dialog-title").textContent = t("leave.title");
    $("leave-dialog-body").textContent = t("leave.body");
    $("leave-stay-btn").textContent = t("leave.stay");
    $("leave-discard-btn").textContent = t("leave.discard");
    $("discard-btn").textContent = t("save.discardAll");

    document.querySelectorAll("[data-close-dialog]").forEach((btn) => {
      btn.setAttribute("aria-label", t("picker.close"));
    });

    updateLoadedAt();
    syncNavPills();
  }

  function preferredFlowProjectId() {
    const projects = (app.state && app.state.projects) || [];
    if (!projects.length) return null;
    if (projectMeta(app.flowProject)) return app.flowProject;
    const answering = projects.find((p) => p.answered);
    return answering ? answering.id : projects[0].id;
  }

  function syncNavPills() {
    const nav = $("nav-pills");
    const ready = Boolean(!app.locked && app.state && app.state.t3Running && app.state.projects && app.state.projects.length);
    nav.hidden = !ready;
    if (!ready) return;

    const flowBtn = $("nav-flow-btn");
    const projectsBtn = $("nav-projects-btn");
    const multiBtn = $("nav-multi-btn");

    if (app.route.view === "flow") flowBtn.setAttribute("aria-current", "page");
    else flowBtn.removeAttribute("aria-current");
    if (app.route.view === "home" || app.route.view === "single") projectsBtn.setAttribute("aria-current", "page");
    else projectsBtn.removeAttribute("aria-current");
    if (app.route.view === "multi") multiBtn.setAttribute("aria-current", "page");
    else multiBtn.removeAttribute("aria-current");
  }

  function updateLoadedAt() {
    const loadedEl = $("loaded-at");
    const reloadBtn = $("reload-btn");
    if (app.loadedAt && !app.locked && app.state && app.state.t3Running) {
      loadedEl.textContent = t("nav.loadedAt", { time: formatTime(app.loadedAt) });
      loadedEl.hidden = false;
      reloadBtn.hidden = false;
    } else {
      loadedEl.hidden = true;
      reloadBtn.hidden = true;
    }
  }

  // ---------- API ----------
  async function apiGet(path, signal) {
    const resp = await fetch(path, { method: "GET", credentials: "same-origin", cache: "no-store", signal });
    if (signal && signal.aborted) return null;
    noteBuild(resp);
    if (resp.status === 403) {
      app.locked = true;
      return { locked: true, status: 403, data: null };
    }
    let data = null;
    try {
      data = await resp.json();
    } catch (e) {
      data = null;
    }
    return { locked: false, status: resp.status, ok: resp.ok, data };
  }

  // The server restarts with new page files after an update; an open page reloads itself at its next quiet poll.
  function noteBuild(resp) {
    const build = resp.headers.get("X-Dashboard-Build");
    noteBuildId(build);
  }

  function noteBuildId(build) {
    if (!build) return;
    if (!app.build) app.build = build;
    else if (build !== app.build) app.newBuild = true;
  }

  async function apiPost(path, payload) {
    const resp = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (resp.status === 403) {
      app.locked = true;
      return { locked: true, status: 403, data: null };
    }
    let data = null;
    try {
      data = await resp.json();
    } catch (e) {
      data = null;
    }
    return { locked: false, status: resp.status, ok: resp.ok, data };
  }

  async function fetchCatalog() {
    const res = await apiGet("/api/catalog");
    if (res.locked) return res;
    if (res.ok && res.data) app.catalog = res.data;
    return res;
  }

  async function fetchProjectSettings(ids) {
    const results = await Promise.all(
      ids.map(async (id) => {
        const res = await apiGet("/api/projects/" + encodeURIComponent(id) + "/settings");
        return { id, res };
      })
    );
    for (const { id, res } of results) {
      if (res.locked) return true;
      if (res.ok && res.data && res.data.ok) {
        app.settingsById[id] = res.data;
        delete app.projectErrors[id];
      } else {
        delete app.settingsById[id];
        app.projectErrors[id] = {
          status: res.status,
          error: (res.data && res.data.error) || t("home.noAnswer"),
        };
      }
    }
    return false;
  }

  // ---------- routing ----------
  function parseHash(hash) {
    const clean = (hash || "#/").replace(/^#/, "");
    const [rawPath, rawQuery = ""] = clean.split("?");
    const path = rawPath || "/";
    if (path.startsWith("/project/")) {
      const id = decodeURIComponent(path.slice("/project/".length));
      if (id) return { view: "single", ids: [id] };
    }
    if (path === "/projects") {
      const params = new URLSearchParams(rawQuery);
      const rawIds = params.get("ids");
      if (rawIds !== null) {
        const ids = rawIds
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
        return { view: "multi", ids: Array.from(new Set(ids)), explicitIds: true };
      }
      return { view: "multi", ids: [], explicitIds: false };
    }
    return { view: path === "/list" ? "home" : "flow", ids: [] };
  }

  function multiHashFor(ids) {
    if (!ids.length) return "#/projects";
    return "#/projects?ids=" + ids.map((id) => encodeURIComponent(id)).join(",");
  }

  function projectHashFor(id) {
    return "#/project/" + encodeURIComponent(id);
  }

  function navigateTo(hash) {
    app.suppressHashPrompt = true;
    app.currentHash = hash;
    if (window.location.hash !== hash) {
      window.location.hash = hash;
    }
    app.suppressHashPrompt = false;
    handleRouteChange();
  }

  function confirmIfDirty(action) {
    if (!hasUnsavedChanges()) {
      action();
      return;
    }
    app.pendingLeaveAction = action;
    $("leave-dialog").showModal();
  }

  // ---------- project & catalog helpers ----------
  function projectMeta(pid) {
    if (!app.state || !app.state.projects) return null;
    return app.state.projects.find((p) => p.id === pid) || null;
  }

  function projectName(pid) {
    const meta = projectMeta(pid);
    return (meta && meta.name) || pid;
  }

  function activeProjectIds() {
    return app.route.ids.filter((id) => Boolean(app.settingsById[id]));
  }

  function catalogKnown() {
    return Boolean(app.catalog && app.catalog.known);
  }

  function catalogEntryFor(modelId) {
    if (!catalogKnown() || !modelId) return null;
    const list = app.catalog.models || [];
    // Prefer the first provider match, matching flow.py's PROVIDERS order.
    return list.find((m) => m.model === modelId) || null;
  }

  function offeredEffortsFor(modelId, fallbackStandard) {
    if (!catalogKnown()) return null;
    const entry = catalogEntryFor(modelId);
    if (entry) return Array.isArray(entry.efforts) ? entry.efforts : [];
    return fallbackStandard ? STANDARD_EFFORTS.slice() : null;
  }

  // ---------- value & staging model ----------
  function deepEqual(a, b) {
    if (a === b) return true;
    if (Array.isArray(a) && Array.isArray(b)) {
      if (a.length !== b.length) return false;
      for (let i = 0; i < a.length; i++) {
        if (a[i] !== b[i]) return false;
      }
      return true;
    }
    return false;
  }

  // The models that take turns as the project's implementer: the ones chosen, else the shipped pair.
  function pairModelsFor(pid) {
    const chosen = effectiveFieldValue(pid, "roleModel:implementer");
    if (Array.isArray(chosen)) return chosen;
    const snap = app.settingsById[pid];
    return (snap && snap.models && snap.models.implementer && snap.models.implementer.shippedPair) || [];
  }

  function allPairModels(pids) {
    const seen = [];
    for (const pid of pids) {
      for (const m of pairModelsFor(pid)) {
        if (!seen.includes(m)) seen.push(m);
      }
    }
    return seen;
  }

  function baseFieldValue(snap, key) {
    if (!snap) return undefined;
    if (key === "stop") return false;
    if (key.startsWith("switch:")) {
      const name = key.slice("switch:".length);
      return Boolean(snap.switches && snap.switches[name]);
    }
    if (key === "docsPaths") return (snap.docsPaths || []).slice();
    if (key === "guarded") return (snap.guarded || []).slice();
    if (key === "quietMinutes") return snap.quietMinutes;
    if (key.startsWith("roleModel:")) {
      const role = key.slice("roleModel:".length);
      const info = snap.models && snap.models[role];
      return info && info.modelSource === "pick" ? info.models || info.model : "default";
    }
    if (key.startsWith("roleEffort:")) {
      const role = key.slice("roleEffort:".length);
      const info = snap.models && snap.models[role];
      return info && info.effortSource === "pick" ? info.effort : "default";
    }
    if (key.startsWith("pairEffort:")) {
      const model = key.slice("pairEffort:".length);
      const info = snap.models && snap.models.implementer && snap.models.implementer.pair && snap.models.implementer.pair[model];
      return info && info.ownEffort ? info.effort : "default";
    }
    if (key.startsWith("planSkipDocs:")) {
      const planName = key.slice("planSkipDocs:".length);
      const plan = (snap.plans || []).find((p) => p.name === planName);
      return Boolean(plan && plan.skipDocs);
    }
    if (key.startsWith("taskSkip:")) {
      const rest = key.slice("taskSkip:".length);
      const sep = rest.lastIndexOf(":");
      const taskId = rest.slice(0, sep);
      const role = rest.slice(sep + 1);
      const task = (snap.tasks || []).find((x) => x.id === taskId);
      return Boolean(task && Array.isArray(task.skips) && task.skips.includes(role));
    }
    if (key.startsWith("taskPick:")) {
      const parts = key.split(":");
      const taskId = parts[1];
      const role = parts[2];
      const prop = parts[3];
      const task = (snap.tasks || []).find((x) => x.id === taskId);
      const tpObj = task && task.picks && task.picks[role];
      return (tpObj && tpObj[prop]) || "default";
    }
    return undefined;
  }

  function effectiveFieldValue(pid, key) {
    const pStaged = app.staged[pid];
    if (pStaged && Object.prototype.hasOwnProperty.call(pStaged, key)) {
      return pStaged[key];
    }
    return baseFieldValue(app.settingsById[pid], key);
  }

  function isFieldStagedFor(pid, key) {
    return Boolean(app.staged[pid] && Object.prototype.hasOwnProperty.call(app.staged[pid], key));
  }

  function isFieldModified(pids, key) {
    return pids.some((pid) => isFieldStagedFor(pid, key));
  }

  function setProjectField(pid, key, newValue) {
    const snap = app.settingsById[pid];
    if (!snap) return;
    if (key === "stop" && snap.control === "stopped") {
      clearProjectField(pid, key);
      return;
    }
    const base = baseFieldValue(snap, key);
    if (deepEqual(newValue, base)) {
      clearProjectField(pid, key);
      return;
    }
    if (!app.staged[pid]) app.staged[pid] = {};
    app.staged[pid][key] = Array.isArray(newValue) ? newValue.slice() : newValue;
  }

  function clearProjectField(pid, key) {
    if (app.staged[pid]) {
      delete app.staged[pid][key];
      if (!Object.keys(app.staged[pid]).length) delete app.staged[pid];
    }
  }

  function setSharedField(pids, key, newValue) {
    for (const pid of pids) {
      setProjectField(pid, key, newValue);
    }
  }

  function clearSharedField(pids, key) {
    for (const pid of pids) {
      clearProjectField(pid, key);
    }
  }

  // A model that no longer takes turns keeps no staged effort.
  function dropStrayPairEfforts(pids) {
    for (const pid of pids) {
      const members = pairModelsFor(pid);
      for (const key of Object.keys(app.staged[pid] || {})) {
        if (key.startsWith("pairEffort:") && !members.includes(key.slice("pairEffort:".length))) clearProjectField(pid, key);
      }
    }
  }

  function clearAllStaged() {
    app.staged = {};
    app.applyAllRoles = {};
  }

  function sharedFieldState(pids, key) {
    if (!pids.length) return { mixed: false, value: undefined, modified: false };
    const first = effectiveFieldValue(pids[0], key);
    let mixed = false;
    for (let i = 1; i < pids.length; i++) {
      if (!deepEqual(effectiveFieldValue(pids[i], key), first)) {
        mixed = true;
        break;
      }
    }
    return {
      mixed,
      value: mixed ? undefined : first,
      modified: isFieldModified(pids, key),
    };
  }

  // ---------- effective model/effort & source resolution ----------
  function effectiveRoleDisplay(snap, pid, role) {
    const info =
      (snap.models && snap.models[role]) ||
      (role === "orchestrator"
        ? { model: "set in T3", modelSource: "default", effort: null, effortSource: "default" }
        : { model: "", modelSource: "default", effort: "", effortSource: "default" });
    const stagedModel = effectiveFieldValue(pid, "roleModel:" + role);
    const stagedEffort = effectiveFieldValue(pid, "roleEffort:" + role);
    const isPair = role === "implementer" && (stagedModel === "default" || Array.isArray(stagedModel));
    const modelSource = stagedModel !== "default" ? "project" : "default";
    const modelValue = isPair ? pairModelsFor(pid) : stagedModel !== "default" ? stagedModel : info.model;
    const effortSource = stagedEffort !== "default" ? "project" : "default";
    const effortValue =
      role === "orchestrator"
        ? stagedModel !== "default" && stagedEffort !== "default"
          ? stagedEffort
          : null
        : stagedEffort !== "default"
        ? stagedEffort
        : info.effort;
    return { isPair, modelValue, modelSource, effortValue, effortSource, pickModel: stagedModel, pickEffort: stagedEffort };
  }

  function effectiveTaskRoleDisplay(snap, pid, task, role) {
    const taskModel = effectiveFieldValue(pid, "taskPick:" + task.id + ":" + role + ":model");
    const taskEffort = effectiveFieldValue(pid, "taskPick:" + task.id + ":" + role + ":effort");
    const proj = effectiveRoleDisplay(snap, pid, role);

    let modelValue;
    let modelSource;
    let isPair = false;
    if (taskModel !== "default") {
      modelValue = taskModel;
      modelSource = "task";
    } else if (proj.modelSource === "project") {
      modelValue = proj.modelValue;
      modelSource = "project";
      isPair = proj.isPair;
    } else {
      modelValue = proj.modelValue;
      modelSource = "default";
      isPair = proj.isPair;
    }

    let effortValue;
    let effortSource;
    if (taskEffort !== "default") {
      effortValue = taskEffort;
      effortSource = "task";
    } else if (proj.effortSource === "project") {
      effortValue = proj.effortValue;
      effortSource = "project";
    } else {
      effortValue = proj.effortValue;
      effortSource = "default";
    }

    return { taskModel, taskEffort, modelValue, modelSource, isPair, effortValue, effortSource };
  }

  // ---------- building operations & localized descriptions ----------
  function describePickDetail(op) {
    const parts = [];
    if (op.models) parts.push(tn("change.pickPartModels", { list: bdiLtr(op.models.join(", ")) }));
    if (Object.prototype.hasOwnProperty.call(op, "model")) {
      if (op.model === "default") {
        parts.push(
          el("span", {
            text: op.role === "orchestrator" ? t("models.setInT3") : t("change.pickPartModelDefault"),
          })
        );
      } else {
        parts.push(tn("change.pickPartModel", { value: bdiLtr(op.model) }));
      }
    }
    if (Object.prototype.hasOwnProperty.call(op, "effort")) {
      if (op.effort === "default") {
        parts.push(el("span", { text: t("change.pickPartEffortDefault") }));
      } else {
        parts.push(tn("change.pickPartEffort", { value: bdiLtr(op.effort) }));
      }
    }
    if (op.efforts && typeof op.efforts === "object") {
      const pairFrag = document.createDocumentFragment();
      const entries = Object.entries(op.efforts);
      entries.forEach(([m, v], idx) => {
        if (idx > 0) pairFrag.appendChild(document.createTextNode(", "));
        pairFrag.appendChild(bdiLtr(m));
        pairFrag.appendChild(document.createTextNode(": "));
        pairFrag.appendChild(v === "default" ? document.createTextNode(t("models.default")) : bdiLtr(v));
      });
      parts.push(tn("change.pickPartPair", { pairs: pairFrag }));
    }
    const detail = document.createDocumentFragment();
    parts.forEach((p, i) => {
      if (i > 0) detail.appendChild(document.createTextNode(", "));
      detail.appendChild(p);
    });
    return detail;
  }

  function formatPathsNode(paths) {
    return bdiLtr((paths || []).join(", "));
  }

  function describeOp(pid, op, meta, dryOrApplyResult) {
    const pName = projectName(pid);
    if (op.op === "control") {
      if (op.action === "stop") {
        const count =
          dryOrApplyResult && typeof dryOrApplyResult.cancelled === "number"
            ? dryOrApplyResult.cancelled
            : (app.settingsById[pid] && app.settingsById[pid].workingWorkers) || 0;
        if (count > 0) {
          return tpn("change.stopCancel", count, { project: bdiAuto(pName) });
        }
        return tn("change.stopNone", { project: bdiAuto(pName) });
      }
      if (op.action === "activate") return tn("change.control.activate", { project: bdiAuto(pName) });
      if (op.action === "pause") return tn("change.control.pause", { project: bdiAuto(pName) });
      return tn("change.control.resume", { project: bdiAuto(pName) });
    }
    if (op.op === "lead" || op.op === "reviewer" || op.op === "devops" || op.op === "ci" || op.op === "jevEffort" || op.op === "decide") {
      return op.on ? tn("change.switchOn", { name: switchLabel(op.op) }) : tn("change.switchOff", { name: switchLabel(op.op) });
    }
    if (op.op === "docs") {
      if (Object.prototype.hasOwnProperty.call(op, "on")) {
        return op.on ? tn("change.switchOn", { name: switchLabel("docs") }) : tn("change.switchOff", { name: switchLabel("docs") });
      }
      return tn("change.docsPaths", { paths: formatPathsNode(op.paths || []) });
    }
    if (op.op === "guarded") {
      if (!op.paths || !op.paths.length) return el("span", { text: t("change.guardedNone") });
      return tn("change.guarded", { paths: formatPathsNode(op.paths) });
    }
    if (op.op === "quiet") {
      return tpn("change.quiet", op.minutes, { n: bdiLtr(String(op.minutes)) });
    }
    if (op.op === "pick") {
      const detail = describePickDetail(op);
      if (op.task) {
        const taskLabel = (meta && meta.taskName) || op.task;
        return tn("change.pickTask", { role: roleLabel(op.role), task: bdiAuto(taskLabel), detail });
      }
      return tn("change.pickRole", { role: roleLabel(op.role), detail });
    }
    if (op.op === "skip") {
      if (op.role === "docs") {
        return op.on
          ? tn("change.skipPlanDocsOn", { plan: bdiAuto(op.plan) })
          : tn("change.skipPlanDocsOff", { plan: bdiAuto(op.plan) });
      }
      const taskLabel = (meta && meta.taskName) || op.task;
      return op.on
        ? tn("change.skipTaskOn", { role: roleLabel(op.role), task: bdiAuto(taskLabel) })
        : tn("change.skipTaskOff", { role: roleLabel(op.role), task: bdiAuto(taskLabel) });
    }
    return el("span", { text: op.op });
  }

  function buildRoleApplyAllItem(pid, role) {
    const effModel = effectiveFieldValue(pid, "roleModel:" + role);
    const effEffort = effectiveFieldValue(pid, "roleEffort:" + role);
    const keys = ["roleModel:" + role, "roleEffort:" + role];
    if (role === "orchestrator") {
      const op = effModel === "default" ? { op: "pick", role, model: "default" } : { op: "pick", role, model: effModel, effort: effEffort };
      return { op, keys, applyAllRole: role, meta: {} };
    }
    const several = Array.isArray(effModel);
    const op = { op: "pick", role, [several ? "models" : "model"]: effModel, effort: effEffort };
    if (role === "implementer" && (several || effModel === "default")) {
      const pairObj = {};
      for (const pm of pairModelsFor(pid)) {
        const pk = "pairEffort:" + pm;
        keys.push(pk);
        pairObj[pm] = effectiveFieldValue(pid, pk);
      }
      if (Object.keys(pairObj).length) op.efforts = pairObj;
    }
    return { op, keys, applyAllRole: role, meta: {} };
  }

  function buildApplyPlan() {
    const pids = activeProjectIds();
    const isSingle = app.route.view === "single" && pids.length === 1;
    const allRoles = isSingle ? MODEL_ROLES.filter((r) => Boolean(app.applyAllRoles[r])) : [];
    const allRoleSet = new Set(allRoles);
    const requests = [];
    const byProject = [];
    const byProjectMap = new Map();
    let totalChanges = 0;

    for (const pid of pids) {
      const st = app.staged[pid];
      const snap = app.settingsById[pid];
      if (!st || !snap) continue;
      const items = [];

      if (st.stop === true && snap.control !== "stopped") {
        items.push({ op: { op: "control", action: "stop" }, keys: ["stop"], meta: {} });
      }

      for (const sw of SWITCHES) {
        const k = "switch:" + sw;
        if (Object.prototype.hasOwnProperty.call(st, k)) {
          items.push({ op: { op: sw, on: Boolean(st[k]) }, keys: [k], meta: {} });
        }
      }

      if (Object.prototype.hasOwnProperty.call(st, "docsPaths")) {
        items.push({ op: { op: "docs", paths: st.docsPaths }, keys: ["docsPaths"], meta: {} });
      }

      if (Object.prototype.hasOwnProperty.call(st, "guarded")) {
        items.push({ op: { op: "guarded", paths: st.guarded }, keys: ["guarded"], meta: {} });
      }

      if (Object.prototype.hasOwnProperty.call(st, "quietMinutes")) {
        items.push({ op: { op: "quiet", minutes: st.quietMinutes }, keys: ["quietMinutes"], meta: {} });
      }

      for (const role of MODEL_ROLES) {
        if (allRoleSet.has(role)) continue;
        const mk = "roleModel:" + role;
        const ek = "roleEffort:" + role;
        const hasM = Object.prototype.hasOwnProperty.call(st, mk);
        const hasE = Object.prototype.hasOwnProperty.call(st, ek);
        const pairKeys = [];
        const pairObj = {};
        if (role === "implementer") {
          for (const pm of pairModelsFor(pid)) {
            const pk = "pairEffort:" + pm;
            if (Object.prototype.hasOwnProperty.call(st, pk)) {
              pairKeys.push(pk);
              pairObj[pm] = st[pk];
            }
          }
        }
        if (hasM || hasE || pairKeys.length) {
          const op = { op: "pick", role };
          const keys = [];
          if (hasM) {
            op[Array.isArray(st[mk]) ? "models" : "model"] = st[mk];
            keys.push(mk);
          }
          if (hasE) {
            op.effort = st[ek];
            keys.push(ek);
          }
          if (pairKeys.length) {
            op.efforts = pairObj;
            keys.push(...pairKeys);
          }
          items.push({ op, keys, meta: {} });
        }
      }

      for (const plan of snap.plans || []) {
        const pk = "planSkipDocs:" + plan.name;
        if (Object.prototype.hasOwnProperty.call(st, pk)) {
          items.push({
            op: { op: "skip", plan: plan.name, role: "docs", on: Boolean(st[pk]) },
            keys: [pk],
            meta: { planName: plan.name },
          });
        }
      }

      for (const task of snap.tasks || []) {
        for (const skipRole of ["reviewer", "devops"]) {
          const sk = "taskSkip:" + task.id + ":" + skipRole;
          if (Object.prototype.hasOwnProperty.call(st, sk)) {
            items.push({
              op: { op: "skip", task: task.id, role: skipRole, on: Boolean(st[sk]) },
              keys: [sk],
              meta: { taskName: task.name },
            });
          }
        }
        for (const pickRole of ["implementer", "reviewer"]) {
          const mk = "taskPick:" + task.id + ":" + pickRole + ":model";
          const ek = "taskPick:" + task.id + ":" + pickRole + ":effort";
          const hasM = Object.prototype.hasOwnProperty.call(st, mk);
          const hasE = Object.prototype.hasOwnProperty.call(st, ek);
          if (hasM || hasE) {
            const op = { op: "pick", task: task.id, role: pickRole };
            const keys = [];
            if (hasM) {
              op.model = st[mk];
              keys.push(mk);
            }
            if (hasE) {
              op.effort = st[ek];
              keys.push(ek);
            }
            items.push({ op, keys, meta: { taskName: task.name } });
          }
        }
      }

      if (items.length) {
        totalChanges += items.length;
        requests.push({ projectId: pid, changes: items.map((x) => x.op) });
        const slot = { projectId: pid, items };
        byProject.push(slot);
        byProjectMap.set(pid, slot);
      }
    }

    if (allRoles.length) {
      const sourcePid = pids[0];
      const sourceSnap = app.settingsById[sourcePid];
      if (sourceSnap) {
        const allItems = allRoles.map((role) => buildRoleApplyAllItem(sourcePid, role));
        requests.push({ allProjects: true, changes: allItems.map((x) => x.op) });
        const boundIds = ((app.state && app.state.projects) || []).map((p) => p.id);
        const targetIds = boundIds.length ? boundIds.slice() : [sourcePid];
        if (!targetIds.includes(sourcePid)) targetIds.unshift(sourcePid);
        for (const targetPid of targetIds) {
          const cloned = allItems.map((item) => ({
            op: item.op,
            keys: targetPid === sourcePid ? item.keys : [],
            applyAllRole: item.applyAllRole,
            meta: item.meta,
          }));
          let slot = byProjectMap.get(targetPid);
          if (!slot) {
            slot = { projectId: targetPid, items: [] };
            byProject.push(slot);
            byProjectMap.set(targetPid, slot);
          }
          slot.items.push(...cloned);
          totalChanges += cloned.length;
        }
      }
    }

    return { requests, byProject, totalChanges, projectCount: byProject.length };
  }

  function hasUnsavedChanges() {
    return buildApplyPlan().totalChanges > 0;
  }

  // ---------- immediate control actions ----------
  async function runImmediateControl(action) {
    const pids = activeProjectIds();
    const targetState = action === "pause" ? "paused" : "active";
    const targetPids = pids.filter((pid) => app.settingsById[pid] && app.settingsById[pid].control !== targetState);
    if (!targetPids.length || app.busy) return;

    app.busy = true;
    render();
    const requests = targetPids.map((pid) => ({
      projectId: pid,
      changes: [{ op: "control", action }],
    }));

    try {
      const resp = await apiPost("/api/apply", { dryRun: false, requests });
      if (resp.locked) {
        app.busy = false;
        render();
        return;
      }
      const entries = [];
      const rawResults = (resp.data && Array.isArray(resp.data.results) && resp.data.results) || [];
      targetPids.forEach((pid, idx) => {
        const r = rawResults[idx] || { projectId: pid, ok: false, error: (resp.data && resp.data.error) || t("msg.error.title") };
        const op = { op: "control", action };
        const perItem = [];
        if (Array.isArray(r.results) && r.results[0]) {
          const single = r.results[0];
          perItem.push({
            ok: Boolean(single.ok),
            op,
            meta: {},
            result: single,
            error: single.error || null,
            warn: Array.isArray(single.warn) ? single.warn : [],
          });
        } else {
          perItem.push({
            ok: Boolean(r.ok),
            op,
            meta: {},
            result: null,
            error: r.error || null,
            warn: [],
          });
        }
        entries.push({
          projectId: pid,
          items: perItem,
          wake: Boolean(r.wake),
          woken: r.woken,
          wakeError: r.wakeError || null,
        });
      });

      app.lastResults = { kind: "action", entries };
      await refreshSelectedAndState();
    } catch (e) {
      app.networkError = String(e);
    } finally {
      app.busy = false;
      render();
    }
  }

  // ---------- dry run & save ----------
  async function startSavePreview() {
    const plan = buildApplyPlan();
    if (!plan.totalChanges || app.busy) return;

    app.busy = true;
    updateSaveBar();
    try {
      const resp = await apiPost("/api/apply", { dryRun: true, requests: plan.requests });
      if (resp.locked) {
        render();
        return;
      }
      if (!resp.ok || !resp.data || !resp.data.ok) {
        app.lastResults = {
          kind: "save",
          entries: [
            {
              projectId: null,
              items: [{ ok: false, op: null, meta: {}, result: null, error: (resp.data && resp.data.error) || t("msg.error.title"), warn: [] }],
              wake: false,
            },
          ],
        };
        render();
        return;
      }
      app.pendingDryRun = { plan, response: resp.data };
      app.busy = false;
      renderSaveDialog();
      $("save-dialog").showModal();
    } catch (e) {
      app.networkError = String(e);
      render();
    } finally {
      app.busy = false;
      updateSaveBar();
    }
  }

  function renderSaveDialog() {
    const body = $("save-dialog-body");
    body.textContent = "";
    const pending = app.pendingDryRun;
    if (!pending) return;

    const { plan, response } = pending;
    const rawEntries = Array.isArray(response.results) ? response.results : [];
    const entryByProject = new Map();
    for (const r of rawEntries) {
      if (r && r.projectId) entryByProject.set(r.projectId, r);
    }
    const summaryText = t("save.summary", {
      changes: tp("save.changesCount", plan.totalChanges),
      projects: tp("save.projectsCount", plan.projectCount),
    });
    body.appendChild(el("p", { class: "preview-summary", text: summaryText }));

    let anyRefused = false;
    let validCount = 0;
    const allWarnings = [];

    plan.byProject.forEach((proj, pIdx) => {
      const entry = entryByProject.get(proj.projectId) || rawEntries[pIdx] || { ok: false, error: t("home.noAnswer") };
      const box = el("div", { class: "preview-project" });
      box.appendChild(el("p", { class: "preview-project-name" }, bdiAuto(projectName(proj.projectId))));
      const list = el("ul", { class: "preview-list" });
      const restartingIds = new Set();

      if (!Array.isArray(entry.results)) {
        anyRefused = true;
        proj.items.forEach((item) => {
          list.appendChild(
            el("li", { class: "preview-item" }, [
              el("div", { class: "preview-item-row" }, [
                el("span", { class: "badge badge-error", text: t("save.willRefuse") }),
                el("span", null, describeOp(proj.projectId, item.op, item.meta, null)),
              ]),
              el("span", { class: "result-error-text", dir: "ltr" }, bdiLtr(entry.error || t("home.noAnswer"))),
            ])
          );
        });
      } else {
        proj.items.forEach((item, iIdx) => {
          const r = entry.results[iIdx] || { ok: false, error: t("home.noAnswer") };
          const row = el("li", { class: "preview-item" });
          if (r.ok) {
            validCount += 1;
            if (Array.isArray(r.restarting)) {
              for (const w of r.restarting) {
                if (w && w.id) restartingIds.add(w.id);
              }
            }
            row.appendChild(
              el("div", { class: "preview-item-row" }, [
                el("span", { class: "badge badge-active", text: t("save.willApply") }),
                el("span", null, describeOp(proj.projectId, item.op, item.meta, r)),
              ])
            );
          } else {
            anyRefused = true;
            row.appendChild(
              el("div", { class: "preview-item-row" }, [
                el("span", { class: "badge badge-error", text: t("save.willRefuse") }),
                el("span", null, describeOp(proj.projectId, item.op, item.meta, r)),
              ])
            );
            row.appendChild(el("span", { class: "result-error-text", dir: "ltr" }, bdiLtr(r.error || "")));
          }
          if (Array.isArray(r.warn)) {
            for (const w of r.warn) {
              if (w && !allWarnings.includes(w)) allWarnings.push(w);
            }
          }
          list.appendChild(row);
        });
      }

      box.appendChild(list);
      if (restartingIds.size > 0) {
        box.appendChild(el("p", { class: "preview-restart-note", text: tp("save.restartingWorkers", restartingIds.size) }));
      }
      body.appendChild(box);
    });

    if (allWarnings.length) {
      const warnBox = el("div", { class: "preview-warnings" });
      warnBox.appendChild(el("p", { class: "preview-warnings-title", text: t("save.warningsTitle") }));
      for (const w of allWarnings) {
        warnBox.appendChild(el("p", { dir: "ltr" }, bdiLtr(w)));
      }
      body.appendChild(warnBox);
    }

    if (validCount === 0) {
      body.appendChild(el("p", { class: "card-note", text: t("save.noneApplicable") }));
    } else if (anyRefused) {
      body.appendChild(el("p", { class: "card-note", text: t("save.refusalsNote") }));
    }

    $("save-confirm-btn").disabled = validCount === 0 || app.busy;
  }

  async function confirmSave() {
    const pending = app.pendingDryRun;
    if (!pending || app.busy) return;
    const { plan } = pending;

    app.busy = true;
    $("save-confirm-btn").disabled = true;
    $("save-confirm-btn").textContent = t("save.saving");

    try {
      const resp = await apiPost("/api/apply", { dryRun: false, requests: plan.requests });
      $("save-dialog").close();
      app.pendingDryRun = null;
      if (resp.locked) {
        render();
        return;
      }

      const rawEntries = (resp.data && Array.isArray(resp.data.results) && resp.data.results) || [];
      const entryByProject = new Map();
      for (const r of rawEntries) {
        if (r && r.projectId) entryByProject.set(r.projectId, r);
      }
      const resultEntries = [];
      let anyRefused = false;
      const applyAllRefused = new Set();
      const applyAllSeen = new Set();

      plan.byProject.forEach((proj, pIdx) => {
        const entry =
          entryByProject.get(proj.projectId) ||
          rawEntries[pIdx] ||
          { ok: false, error: (resp.data && resp.data.error) || t("home.noAnswer") };
        const itemsOut = [];

        if (!Array.isArray(entry.results)) {
          anyRefused = true;
          // Project-level failure: every staged change for this project stays staged.
          proj.items.forEach((item) => {
            if (item.applyAllRole) {
              applyAllSeen.add(item.applyAllRole);
              applyAllRefused.add(item.applyAllRole);
            }
            itemsOut.push({
              ok: false,
              op: item.op,
              meta: item.meta,
              result: null,
              error: entry.error || t("home.noAnswer"),
              warn: [],
            });
          });
        } else {
          proj.items.forEach((item, iIdx) => {
            const r = entry.results[iIdx] || { ok: false, error: t("home.noAnswer") };
            if (item.applyAllRole) applyAllSeen.add(item.applyAllRole);
            if (r.ok) {
              for (const k of item.keys) clearProjectField(proj.projectId, k);
              itemsOut.push({
                ok: true,
                op: item.op,
                meta: item.meta,
                result: r,
                error: null,
                warn: Array.isArray(r.warn) ? r.warn : [],
              });
            } else {
              anyRefused = true;
              if (item.applyAllRole) applyAllRefused.add(item.applyAllRole);
              // Refused change stays staged so the user can correct it.
              itemsOut.push({
                ok: false,
                op: item.op,
                meta: item.meta,
                result: r,
                error: r.error || t("home.noAnswer"),
                warn: Array.isArray(r.warn) ? r.warn : [],
              });
            }
          });
        }

        resultEntries.push({
          projectId: proj.projectId,
          items: itemsOut,
          wake: Boolean(entry.wake),
          woken: entry.woken,
          wakeError: entry.wakeError || null,
        });
      });

      for (const role of applyAllSeen) {
        if (!applyAllRefused.has(role)) delete app.applyAllRoles[role];
      }

      app.lastResults = { kind: "save", entries: resultEntries, anyRefused };
      await refreshSelectedAndState();
    } catch (e) {
      $("save-dialog").close();
      app.networkError = String(e);
    } finally {
      app.busy = false;
      $("save-confirm-btn").textContent = t("save.confirm");
      render();
    }
  }

  async function refreshSelectedAndState() {
    const stateRes = await apiGet("/api/state");
    if (stateRes.locked) return;
    if (stateRes.ok && stateRes.data && stateRes.data.ok) {
      app.state = stateRes.data;
    }
    if (app.route.ids.length) {
      await fetchProjectSettings(app.route.ids);
    }
    app.loadedAt = new Date();
    updateLoadedAt();
  }

  // ---------- model picker dialog ----------
  async function openModelPicker(context) {
    app.pickerContext = context;
    const dialog = $("model-dialog");
    const search = $("model-search");
    const body = $("model-dialog-body");
    $("model-dialog-title").textContent = t("picker.title", { target: context.targetLabel });
    search.value = "";
    search.disabled = true;
    body.textContent = "";
    body.appendChild(el("p", { class: "card-note", text: t("picker.loading") }));
    dialog.showModal();

    try {
      const res = await fetchCatalog();
      if (res.locked) {
        dialog.close();
        render();
        return;
      }
      if (!catalogKnown()) {
        render();
      }
    } catch (e) {
      // Keep last known catalog or show error below.
    }
    search.disabled = !catalogKnown();
    renderModelPickerList();
    if (catalogKnown()) search.focus();
  }

  // The project's implementer takes as many models as the user likes; every other choice is one model.
  function picksSeveral(ctx) {
    return !ctx.isTask && ctx.role === "implementer";
  }

  function pickedModels(ctx) {
    return ctx.mixed ? [] : [].concat(ctx.currentModel).filter((m) => m !== "default");
  }

  function renderModelPickerList() {
    const body = $("model-dialog-body");
    body.textContent = "";
    const ctx = app.pickerContext;
    if (!ctx) return;
    const several = picksSeveral(ctx);
    const picked = pickedModels(ctx);

    if (!catalogKnown()) {
      const box = el("div", { class: "notice-box" }, [
        el("p", { text: t("models.catalogUnknown") }),
        app.catalog && app.catalog.reason ? el("p", { class: "notice-detail", dir: "ltr" }, bdiLtr(app.catalog.reason)) : null,
      ]);
      body.appendChild(box);
      return;
    }

    const query = ($("model-search").value || "").trim().toLowerCase();
    const terms = query ? query.split(/\s+/).filter(Boolean) : [];

    // Default option always shown when search is empty or matches "default" / localized default.
    const defaultWord = t("models.default").toLowerCase();
    const showDefault = !terms.length || terms.every((w) => "default".includes(w) || defaultWord.includes(w));
    if (showDefault) {
      const descText = ctx.isTask
        ? t("picker.defaultTaskDesc")
        : ctx.role === "orchestrator"
        ? t("picker.defaultOrchestratorDesc")
        : ctx.role === "implementer"
        ? t("picker.defaultPairDesc")
        : t("picker.defaultDesc");
      const isSelected = !ctx.mixed && ctx.currentModel === "default";
      body.appendChild(
        el(
          "button",
          {
            type: "button",
            class: "picker-item" + (isSelected ? " is-selected" : ""),
            onclick: () => chooseModelFromPicker("default"),
          },
          [
            el("div", { class: "picker-item-head" }, [
              el("span", { class: "picker-item-name", text: t("models.default") }),
            ]),
            el("span", { class: "picker-item-meta", text: descText }),
          ]
        )
      );
    }

    if (several) body.appendChild(el("p", { class: "field-hint", text: t("picker.severalNote") }));

    // Group by provider in catalog order; approved models first in each group.
    const groups = new Map();
    for (const entry of app.catalog.models || []) {
      const hay = (entry.model + " " + entry.provider).toLowerCase();
      if (terms.length && !terms.every((w) => hay.includes(w))) continue;
      if (!groups.has(entry.provider)) groups.set(entry.provider, []);
      groups.get(entry.provider).push(entry);
    }

    if (!groups.size && !showDefault) {
      body.appendChild(el("p", { class: "card-note", text: t("picker.noMatches") }));
      return;
    }

    for (const [provider, entries] of groups.entries()) {
      entries.sort((a, b) => {
        if (Boolean(a.approved) !== Boolean(b.approved)) return a.approved ? -1 : 1;
        return a.model.localeCompare(b.model);
      });
      const section = el("div", { class: "picker-group" });
      section.appendChild(el("h3", { class: "picker-group-title" }, bdiLtr(provider)));

      for (const entry of entries) {
        const isSelected = picked.includes(entry.model);
        const effortsText =
          entry.efforts && entry.efforts.length
            ? tn("picker.efforts", { list: bdiLtr(entry.efforts.join(", ")) })
            : el("span", { text: t("picker.noEfforts") });

        const btn = el(
          "button",
          {
            type: "button",
            class: "picker-item" + (isSelected ? " is-selected" : ""),
            "aria-pressed": several ? String(isSelected) : null,
            "data-model": entry.model,
            onclick: () => (several ? toggleModelInPicker(entry.model) : chooseModelFromPicker(entry.model)),
          },
          [
            el("div", { class: "picker-item-head" }, [
              several ? el("span", { class: "picker-check", "aria-hidden": "true", text: isSelected ? "✓" : "" }) : null,
              el("span", { class: "picker-item-name" }, bdiLtr(entry.model)),
              entry.approved ? el("span", { class: "badge badge-active", text: t("picker.approved") }) : null,
            ]),
            el("span", { class: "picker-item-meta" }, effortsText),
            !entry.approved ? el("span", { class: "picker-item-unapproved", text: t("picker.unapprovedNote") }) : null,
          ]
        );
        section.appendChild(btn);
      }
      body.appendChild(section);
    }
  }

  // Adds or removes one of the implementer's models; the dialog stays open for the next one.
  function toggleModelInPicker(model) {
    const ctx = app.pickerContext;
    const picked = pickedModels(ctx);
    const next = picked.includes(model) ? picked.filter((m) => m !== model) : picked.concat(model);
    ctx.mixed = false;
    ctx.currentModel = next.length > 1 ? next : next[0] || "default";
    const pids = activeProjectIds();
    setSharedField(pids, "roleModel:implementer", ctx.currentModel);
    const offered = next.length === 1 ? offeredEffortsFor(next[0], false) : null;
    if (offered && offered.length === 0) clearSharedField(pids, "roleEffort:implementer");
    dropStrayPairEfforts(pids);
    render();
    const body = $("model-dialog-body");
    const top = body.scrollTop;
    renderModelPickerList();
    body.scrollTop = top;
    const again = [...body.querySelectorAll("[data-model]")].find((b) => b.dataset.model === model);
    if (again) again.focus({ preventScroll: true });
  }

  function chooseModelFromPicker(modelValue) {
    const ctx = app.pickerContext;
    if (!ctx) return;
    const focusId = ctx.focusId;
    if (ctx.isTask) {
      setProjectField(ctx.projectId, "taskPick:" + ctx.taskId + ":" + ctx.role + ":model", modelValue);
      // If the newly picked model takes no effort setting, clear any staged effort for it.
      if (modelValue !== "default") {
        const offered = offeredEffortsFor(modelValue, false);
        if (offered && offered.length === 0) {
          clearProjectField(ctx.projectId, "taskPick:" + ctx.taskId + ":" + ctx.role + ":effort");
        }
      }
    } else {
      const pids = activeProjectIds();
      setSharedField(pids, "roleModel:" + ctx.role, modelValue);
      if (ctx.role === "implementer") dropStrayPairEfforts(pids);
      if (modelValue === "default" && ctx.role === "orchestrator") {
        clearSharedField(pids, "roleEffort:" + ctx.role);
      } else if (modelValue !== "default") {
        const offered = offeredEffortsFor(modelValue, false);
        if (offered && offered.length === 0) {
          clearSharedField(pids, "roleEffort:" + ctx.role);
        } else if (ctx.role === "orchestrator" && offered) {
          for (const pid of pids) {
            const cur = effectiveFieldValue(pid, "roleEffort:" + ctx.role);
            if (cur !== "default" && !offered.includes(cur)) {
              setProjectField(pid, "roleEffort:" + ctx.role, "default");
            }
          }
        }
      }
    }
    $("model-dialog").close();
    app.pickerContext = null;
    render(focusId);
  }

  // ---------- rendering: standalone messages ----------
  function renderStandaloneMessage(title, bodyNode, showReload) {
    $("save-bar").hidden = true;
    const main = $("main");
    main.textContent = "";
    const actions = showReload
      ? el("div", { class: "message-actions" }, [
          el("button", {
            type: "button",
            class: "btn btn-primary",
            text: t("nav.reload"),
            onclick: () => loadAll(),
          }),
        ])
      : null;
    main.appendChild(
      el("section", { class: "message-card" }, [
        el("h1", { text: title }),
        el("p", null, bodyNode),
        actions,
      ])
    );
  }

  function svgChevron() {
    return el("span", { class: "settings-chevron", "aria-hidden": "true" });
  }

  // ---------- Project flow ----------
  function diffFlow(prev, next) {
    if (!prev || prev.projectId !== next.projectId) return [];
    const running = new Set(next.running.map((item) => item.id));
    const gate = new Set(next.waitingOnUser.map((item) => item.id));
    const present = new Set([...running, ...gate, ...next.queue.map((item) => item.id), ...next.alerts.map((item) => item.id)]);
    const moves = [];
    for (const { id } of prev.queue) {
      if (running.has(id)) moves.push({ id, from: "queue", to: "loop" });
    }
    for (const { id } of prev.running) {
      if (gate.has(id)) moves.push({ id, from: "loop", to: "gate" });
    }
    if (next.shipped.total > prev.shipped.total) {
      for (const [from, items] of [["loop", prev.running], ["gate", prev.waitingOnUser]]) {
        for (const { id } of items) {
          // Plans can leave the gate on approval, but only tasks can merge.
          if (!id.startsWith("spec:") && !present.has(id)) moves.push({ id, from, to: "shipped" });
        }
      }
    }
    return moves;
  }

  function resetFlow() {
    if (app.flow) app.flow.controller.abort();
    app.flow = null;
  }

  function selectFlowProject(id) {
    resetFlow();
    app.flowProject = id;
    try {
      localStorage.setItem(FLOW_KEY, id);
    } catch (e) {}
    app.flow = { id, controller: new AbortController(), data: null, unavailable: false };
    $("flow-content").replaceChildren();
    $("flow-message").textContent = t("nav.loading");
    watchFlow();
    quietRefresh(true);
  }

  function renderFlow() {
    $("save-bar").hidden = true;
    const picker = el("select", {
      id: "flow-project", class: "select",
      onchange: (event) => selectFlowProject(event.target.value),
    }, app.state.projects.map((p) => el("option", { value: p.id, text: p.name, dir: "auto" })));
    picker.value = preferredFlowProjectId();
    const kept = { gate: $("flow-gate")?.open, daily: $("flow-daily")?.open };
    $("main").replaceChildren(
      el("div", { class: "page-head flow-head" }, [
        el("h1", { class: "page-title", text: t("flow.title") }),
        el("label", { class: "flow-picker" }, [t("source.project"), picker]),
      ]),
      el("p", { id: "flow-message", role: "status" }),
      // Stays mounted across redraws so screen readers announce new merges.
      el("p", { id: "flow-live", class: "sr-only", "aria-live": "polite" }),
      el("div", { id: "flow-content" })
    );
    if (!app.flow) {
      selectFlowProject(picker.value);
    } else {
      // Language changes redraw the same snapshot without replaying moves.
      if (app.flow.data) {
        app.flowKept = kept;
        drawFlow(app.flow.data, null);
        app.flowKept = null;
      }
      if (app.flow.unavailable) $("flow-message").textContent = t("flow.unavailable");
      else if (!app.flow.data) $("flow-message").textContent = t("nav.loading");
    }
  }

  async function refreshFlow(selection) {
    let result;
    try {
      result = await apiGet("/api/flow?project=" + encodeURIComponent(selection.id),
        AbortSignal.any([selection.controller.signal, AbortSignal.timeout(POLL_TIMEOUT_MS)]));
    } catch (e) {
      // Keep the last good snapshot until the next successful poll.
    }
    if (app.flow !== selection) return;
    if (app.locked) {
      resetFlow();
      render();
      return;
    }
    if (document.hidden) return;
    const data = result && result.data;
    selection.unavailable = !(result && result.ok && data && data.ok && data.projectId === selection.id);
    if (selection.unavailable) {
      $("flow-message").textContent = t("flow.unavailable");
      return;
    }
    $("flow-message").textContent = "";
    const day = new Date().toISOString().slice(0, 10);
    // Leave unchanged DOM (including focus and spinning rings) alone between polls.
    if (day !== selection.day || JSON.stringify(data) !== JSON.stringify(selection.data)) {
      drawFlow(data, selection.data);
      selection.data = data;
      selection.day = day;
    }
    app.loadedAt = new Date();
    updateLoadedAt();
  }

  function flowTask(item, alerts, prev) {
    const type = { bug: t("flow.bug"), feature: t("flow.feature"), ask: t("flow.ask"), task: t("source.task") };
    const steps = {
      leadNote: t("flow.note"), implementer: t("flow.build"), reviewerChecks: t("flow.review"),
      devops: t("role.devops"), docs: t("flow.docs"),
    };
    const body = el("div", { class: "flow-task-body" }, [
      el("div", { class: "flow-meta" }, [type[item.type], bdiLtr(item.id)]),
      bdiAuto(item.title),
    ]);
    const row = el("li", { class: "flow-task", "data-flow-task": item.id });
    if (item.step) {
      const ring = $("flow-ring").content.firstElementChild.cloneNode(true);
      const active = item.model !== null;
      if (active) ring.classList.add("is-active");
      row.appendChild(ring);
      body.appendChild(el("div", { class: "flow-step" }, [
        el("strong", { text: steps[item.step] }),
        active ? el("span", { class: "sr-only", text: t("tasks.workerRunning") }) : null,
        active ? bdiLtr(item.model) : t("flow.noWorker"),
      ]));
    }
    if (alerts.length) {
      const labels = { ci: t("tasks.state.ci_failed"), checks: t("flow.checks"), blocked: t("tasks.state.blocked") };
      row.classList.add("has-alert");
      if (prev && alerts.some((a) => !prev.alerts.some((old) => old.id === item.id && old.kind === a.kind))) {
        row.classList.add("is-new-alert");
      }
      body.appendChild(el("div", { class: "flow-alert" }, [
        el("strong", { text: t("flow.alert") }), " · ", alerts.map((a) => labels[a.kind]).join(" · "),
      ]));
    }
    row.appendChild(body);
    return row;
  }

  function flowGate(items) {
    const list = el("ul", { class: "flow-list" });
    for (const item of items) {
      let title = bdiAuto(item.title);
      if (item.link) {
        try {
          const url = new URL(item.link);
          if (url.protocol === "https:" && url.host === "github.com") {
            title = el("a", {
              href: url.href, target: "_blank", rel: "noopener noreferrer", "data-focus-id": "gate:" + item.id,
            }, title);
          }
        } catch (e) {
          // An invalid link still leaves a readable request.
        }
      }
      list.appendChild(el("li", { class: "flow-task" }, el("div", null, [
        el("div", { class: "flow-meta", text: item.kind === "plan" ? t("flow.plan") : t("flow.pr") }),
        title,
      ])));
    }
    const count = items.length;
    return el("details", { id: "flow-gate", open: $("flow-gate")?.open ?? app.flowKept?.gate }, [
      el("summary", { "data-focus-id": "gate" }, [
        el("span", { class: "flow-diamond", "aria-hidden": "true", text: count }),
        el("span", { class: "sr-only", text: tp("flow.waiting", count) }),
        el("span", { class: "flow-open", text: t("flow.open") }),
        el("span", { class: "flow-close", text: t("flow.close") }),
      ]),
      count ? list : el("p", { class: "card-note", text: t("flow.emptyGate") }),
    ]);
  }

  function flowShipped(shipped, prev) {
    const chart = $("flow-chart").content.firstElementChild.cloneNode(true);
    const dates = new Intl.DateTimeFormat(app.lang, { month: "short", day: "numeric", timeZone: "UTC" });
    const today = Date.now();
    const days = Array.from({ length: 30 }, (_, i) => {
      const date = new Date(today - (29 - i) * 86400000);
      return { label: dates.format(date), count: shipped.daily[date.toISOString().slice(0, 10)] || 0 };
    });
    const peak = Math.max(...days.map((d) => d.count));
    const top = Math.max(2, Math.ceil(peak / 2) * 2);
    const list = el("ol", { class: "flow-list", tabindex: "0", "data-focus-id": "days", "aria-label": t("flow.daily") });
    days.forEach(({ label, count }, i) => {
      const height = 100 * count / top;
      const bar = document.createElementNS(chart.namespaceURI, "rect");
      bar.setAttribute("x", i * 10 + 1);
      bar.setAttribute("y", 100 - height);
      bar.setAttribute("width", 8);
      bar.setAttribute("height", height);
      const title = document.createElementNS(chart.namespaceURI, "title");
      title.textContent = label + " · " + tp("flow.merges", count);
      bar.appendChild(title);
      chart.appendChild(bar);
      list.appendChild(el("li", null, [label, el("span", { text: tp("flow.merges", count) })]));
    });
    const changed = prev && shipped.total !== prev.shipped.total;
    if (changed && $("flow-live")) $("flow-live").textContent = shipped.total.toLocaleString(app.lang) + " " + t("flow.total");
    return [
      el("div", { class: "flow-total" }, [
        el("strong", { id: "flow-total", class: changed ? "is-changed" : "", text: shipped.total.toLocaleString(app.lang) }),
        t("flow.total"),
      ]),
      el("div", { class: "flow-plot" }, [
        el("div", { class: "flow-scale" }, [top, el("span", { text: top / 2 }), "0"]),
        chart,
        el("div", { class: "flow-dates" }, [days[0].label, el("span", { text: days[14].label }), days[29].label]),
      ]),
      el("details", { id: "flow-daily", open: $("flow-daily")?.open ?? app.flowKept?.daily }, [
        el("summary", { "data-focus-id": "daily", text: t("flow.daily") }), list,
      ]),
    ];
  }

  function drawFlow(data, prev) {
    const content = $("flow-content");
    const focus = content.contains(document.activeElement) && document.activeElement.dataset.focusId;
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const moves = diffFlow(prev, data);
    const taskNode = (id) => content.querySelector('[data-flow-task="' + CSS.escape(id) + '"]');
    for (const move of moves) {
      if (!reduced) {
        const source = move.from === "gate" ? content.querySelector(".flow-diamond") : taskNode(move.id);
        move.start = source.getBoundingClientRect();
      }
    }

    const alerts = new Map();
    for (const item of data.alerts) {
      if (!alerts.has(item.id)) alerts.set(item.id, []);
      alerts.get(item.id).push(item);
    }
    function tasks(items, empty) {
      if (!items.length) return el("p", { class: "card-note", text: empty });
      return el("ul", { class: "flow-list" }, items.map((item) => {
        const row = flowTask(item, alerts.get(item.id) || [], prev);
        alerts.delete(item.id);
        return row;
      }));
    }
    const queue = tasks(data.queue, t("tasks.emptyQueued"));
    const loops = tasks(data.running, t("tasks.emptyActive"));
    // Blocked tasks may be present only in alerts, without a running worker.
    const blocked = [...alerts.values()].map((group) => group[0]);
    function heading(title, count) {
      return el("h2", { class: "card-title" }, [
        title, count === undefined ? null : el("span", { class: "flow-count", text: count }),
      ]);
    }
    const { count, latest } = data.lessons;
    content.replaceChildren(
      el("div", { class: "flow-stages" }, [
        el("section", null, [heading(t("flow.queue"), data.queue.length), queue]),
        el("section", null, [heading(t("flow.loops"), data.running.length), loops, blocked.length ? tasks(blocked) : null]),
        el("section", null, [heading(t("flow.gate")), flowGate(data.waitingOnUser)]),
        el("section", null, [heading(t("flow.shipped")), flowShipped(data.shipped, prev)]),
      ]),
      el("section", { class: "card flow-lessons" }, [
        heading(t("flow.lessons"), count),
        count ? el("ul", null, latest.map((line) => el("li", null, bdiAuto(line))))
          : el("p", { class: "card-note", text: t("flow.noLessons") }),
      ])
    );
    if (focus) {
      const target = content.querySelector('[data-focus-id="' + CSS.escape(focus) + '"]') || $("flow-gate").firstElementChild;
      target.focus({ preventScroll: true });
    }
    for (const { id, start, to } of moves) {
      const target = to === "loop" ? taskNode(id) : to === "gate" ? content.querySelector(".flow-diamond") : $("flow-total");
      if (reduced) {
        target.classList.add("is-changed");
        continue;
      }
      const end = target.getBoundingClientRect();
      const box = el("span", { class: "flow-move", "aria-hidden": "true" }, bdiLtr(id));
      content.appendChild(box);
      const center = (r) => `translate(${r.left + r.width / 2}px, ${r.top + r.height / 2}px) translate(-50%, -50%)`;
      const animation = box.animate([
        { transform: center(start) }, { transform: center(end), opacity: 0.4 },
      ], { duration: 600, easing: "ease-in-out" });
      animation.onfinish = () => box.remove();
    }
  }

  // ---------- rendering: Home page ----------
  function renderHome() {
    $("save-bar").hidden = true;
    const main = $("main");
    main.textContent = "";
    const projects = (app.state && app.state.projects) || [];
    const answeringIds = projects.filter((p) => p.answered).map((p) => p.id);

    const head = el("div", { class: "page-head" }, [
      el("div", { class: "page-head-left" }, [
        el("h1", { class: "page-title", text: t("home.title") }),
        el("p", { class: "page-intro", text: t("home.intro") }),
      ]),
      el("div", { class: "page-head-actions" }, [
        el("a", {
          class: "btn btn-primary",
          href: multiHashFor(answeringIds),
          text: t("nav.multi"),
        }),
      ]),
    ]);
    main.appendChild(head);

    const grid = el("ul", { class: "projects-grid" });
    for (const p of projects) {
      let badge;
      if (!p.answered) {
        badge = el("span", { class: "badge badge-error" }, [
          el("span", { class: "dot dot-red", "aria-hidden": "true" }),
          t("home.noAnswer"),
        ]);
      } else {
        const cls = p.control === "active" ? "badge-green" : p.control === "paused" ? "badge-amber" : "badge-neutral";
        const dotCls = p.control === "active" ? "dot-green" : p.control === "paused" ? "dot-amber" : "dot-muted";
        badge = el("span", { class: "badge " + cls }, [
          el("span", { class: "dot " + dotCls, "aria-hidden": "true" }),
          stateLabel(p.control),
        ]);
      }

      const top = el("div", null, [
        el("div", { class: "project-card-top" }, [
          el("span", { class: "project-card-name" }, bdiAuto(p.name)),
          badge,
        ]),
        !p.answered && p.error
          ? el("p", { class: "project-card-error", dir: "ltr" }, bdiLtr(p.error))
          : null,
      ]);

      const foot = el("div", { class: "project-card-foot" }, [
        el("a", {
          class: "btn btn-sm",
          href: projectHashFor(p.id),
          text: t("home.openProject"),
        }),
      ]);

      grid.appendChild(el("li", { class: "project-card" }, [top, foot]));
    }
    main.appendChild(grid);
  }

  // ---------- rendering: unified project / several-projects editor ----------
  function renderEditor() {
    const main = $("main");
    main.textContent = "";
    const isMulti = app.route.view === "multi";
    const pids = activeProjectIds();

    // Header
    const headLeft = el("div", { class: "page-head-left" }, [
      el("a", {
        class: "breadcrumb",
        href: "#/list",
        text: t("nav.home"),
        onclick: (e) => {
          e.preventDefault();
          confirmIfDirty(() => {
            clearAllStaged();
            app.lastResults = null;
            navigateTo("#/list");
          });
        },
      }),
      el("h1", { class: "page-title" }, isMulti ? t("multi.title") : bdiAuto(projectName(app.route.ids[0]))),
    ]);

    const headActions = el("div", { class: "page-head-actions" });
    if (!isMulti) {
      headActions.appendChild(
        el("a", {
          class: "btn btn-ghost",
          href: multiHashFor(app.route.ids),
          text: t("nav.multi"),
          onclick: (e) => {
            e.preventDefault();
            confirmIfDirty(() => {
              clearAllStaged();
              app.lastResults = null;
              navigateTo(multiHashFor(app.route.ids));
            });
          },
        })
      );
    }
    main.appendChild(el("div", { class: "page-head" }, [headLeft, headActions]));

    // Multi-project dropdown selector (only in multi mode)
    if (isMulti) {
      main.appendChild(renderMultiSelector());
    }

    // Single project error case (project did not answer or unknown)
    if (!isMulti && !pids.length) {
      $("save-bar").hidden = true;
      const pid = app.route.ids[0];
      const err = app.projectErrors[pid];
      const title = err && err.status === 404 ? t("msg.projectNotFound.title") : t("msg.projectError.title");
      main.appendChild(
        el("section", { class: "message-card" }, [
          el("h2", { text: title }),
          err && err.error ? el("p", { dir: "ltr" }, bdiLtr(err.error)) : null,
          el("div", { class: "message-actions" }, [
            el("button", { type: "button", class: "btn btn-primary", text: t("nav.reload"), onclick: () => loadAll() }),
            el("a", { class: "btn", href: "#/list", text: t("nav.home") }),
          ]),
        ])
      );
      return;
    }

    // Multi-project with 0 selected projects
    if (isMulti && !pids.length) {
      $("save-bar").hidden = true;
      main.appendChild(
        el("section", { class: "card" }, [
          el("p", { class: "card-note", text: t("multi.noneSelected") }),
        ])
      );
      return;
    }

    // Results region (aria-live)
    const resultsRegion = el("section", {
      class: "results-region",
      "aria-live": "polite",
      id: "results-region",
    });
    if (app.lastResults) {
      resultsRegion.appendChild(renderResultsPanel(app.lastResults));
    }
    main.appendChild(resultsRegion);

    if (!isMulti) {
      const pid = pids[0];
      main.appendChild(renderSummaryGrid(pid));
      main.appendChild(renderSinglePlansAndTasks(pid));
      main.appendChild(renderSettingsAccordions(pids));
    } else {
      const sections = el("div", { class: "sections" });
      sections.appendChild(renderControlsSection(pids));
      sections.appendChild(renderModelsSection(pids));
      sections.appendChild(renderSwitchesSection(pids));
      sections.appendChild(renderOtherSection(pids));
      sections.appendChild(renderTasksSection(pids, true));
      sections.appendChild(renderFixedSection(pids, true));
      main.appendChild(sections);
    }

    updateSaveBar();
  }

  function renderSummaryGrid(pid) {
    const snap = app.settingsById[pid];
    const currentState = snap.control;
    const totalWorking = snap.workingWorkers || 0;
    const stopStaged = isFieldModified([pid], "stop");
    const startAction = currentState === "paused" ? "resume" : "activate";
    const repo = (snap.fixed && snap.fixed.repo) || projectName(pid);

    const stateDotCls =
      currentState === "active" ? "dot-green" : currentState === "paused" ? "dot-amber" : "dot-muted";

    const t3Card = el("div", { class: "summary-card" }, [
      el("div", { class: "summary-meta" }, [
        el("div", { class: "summary-label", text: t("summary.t3Code") }),
        el("div", { class: "summary-value", text: t("summary.running") }),
      ]),
      el("span", { class: "badge badge-green" }, [
        el("span", { class: "dot dot-green", "aria-hidden": "true" }),
        el("span", { text: t("summary.connected") }),
      ]),
    ]);

    const stateCard = el("div", { class: "summary-card" }, [
      el("div", { class: "summary-meta" }, [
        el("div", { class: "summary-label", text: t("summary.currentState") }),
        el("div", { class: "summary-value" }, [
          el("span", { class: "dot " + stateDotCls, "aria-hidden": "true" }),
          el("span", { text: stateLabel(currentState) }),
        ]),
        el("div", { class: "summary-sub", text: stopStaged ? t("controls.stopNote") : t("controls.immediateNote") }),
      ]),
      el("div", { class: "summary-actions" }, [
        currentState !== "active"
          ? el("button", {
              type: "button",
              class: "btn btn-sm",
              disabled: app.busy,
              text: app.busy ? t("controls.acting") : startAction === "resume" ? t("controls.resume") : t("controls.activate"),
              "data-focus-id": "ctrl:start",
              onclick: () => runImmediateControl(startAction),
            })
          : null,
        currentState !== "paused"
          ? el("button", {
              type: "button",
              class: "btn btn-sm",
              disabled: app.busy,
              text: t("controls.pause"),
              "data-focus-id": "ctrl:pause",
              onclick: () => runImmediateControl("pause"),
            })
          : null,
        el("button", {
          type: "button",
          class: "btn btn-sm " + (stopStaged ? "btn-danger-active" : "btn-danger"),
          disabled: app.busy || currentState === "stopped",
          "aria-pressed": stopStaged ? "true" : "false",
          text: stopStaged ? t("controls.stopStaged") : t("controls.stop"),
          "data-focus-id": "ctrl:stop",
          onclick: () => {
            if (stopStaged) clearSharedField([pid], "stop");
            else setSharedField([pid], "stop", true);
            render("ctrl:stop");
          },
        }),
      ]),
    ]);

    const workersCard = el("div", { class: "summary-card" }, [
      el("div", { class: "summary-meta" }, [
        el("div", { class: "summary-label", text: t("summary.activeWorkers") }),
        el("div", { class: "summary-value" }, [
          totalWorking > 0 ? el("span", { class: "dot dot-working dot-pulse", "aria-hidden": "true" }) : null,
          el("span", { text: String(totalWorking) }),
        ]),
      ]),
      el("span", { class: "badge badge-neutral badge-mono" }, bdiLtr(repo)),
    ]);

    return el("section", { class: "summary-grid", "aria-label": t("section.controls") }, [t3Card, stateCard, workersCard]);
  }

  function hasModifiedModelsOrSwitches(pids) {
    for (const sw of SWITCHES) {
      if (isFieldModified(pids, "switch:" + sw)) return true;
    }
    for (const role of MODEL_ROLES) {
      if (isFieldModified(pids, "roleModel:" + role) || isFieldModified(pids, "roleEffort:" + role)) return true;
      if (app.route.view === "single" && app.applyAllRoles[role]) return true;
    }
    for (const pm of allPairModels(pids)) {
      if (isFieldModified(pids, "pairEffort:" + pm)) return true;
    }
    return false;
  }

  function hasModifiedOther(pids) {
    return (
      isFieldModified(pids, "docsPaths") ||
      isFieldModified(pids, "guarded") ||
      isFieldModified(pids, "quietMinutes")
    );
  }

  function renderSettingsAccordions(pids) {
    const stack = el("div", { class: "settings-stack" });

    const modMS = hasModifiedModelsOrSwitches(pids);
    const msDetails = el("details", {
      class: "settings-details",
      open: Boolean(app.openDetails.modelsSwitches),
      ontoggle: (e) => {
        app.openDetails.modelsSwitches = e.currentTarget.open;
      },
    });
    msDetails.appendChild(
      el("summary", { class: "settings-summary", "data-focus-id": "acc:modelsSwitches" }, [
        el("span", { class: "settings-summary-left" }, [
          el("span", { text: t("section.modelsAndSwitches") }),
          modMS ? el("span", { class: "badge badge-pending", text: t("field.modified") }) : null,
        ]),
        svgChevron(),
      ])
    );
    msDetails.appendChild(
      el("div", { class: "settings-body" }, [
        el("div", null, [
          el("div", { class: "settings-subhead" }, [
            el("h3", { class: "settings-subtitle", text: t("section.models") }),
            el("p", { class: "card-note", text: t("models.orchestratorNote") }),
          ]),
          renderModelsBody(pids),
        ]),
        el("hr", { class: "settings-divider" }),
        el("div", null, [
          el("div", { class: "settings-subhead" }, [
            el("h3", { class: "settings-subtitle", text: t("section.switches") }),
          ]),
          renderSwitchesBody(pids),
        ]),
      ])
    );
    stack.appendChild(msDetails);

    const modOther = hasModifiedOther(pids);
    const otherDetails = el("details", {
      class: "settings-details",
      open: Boolean(app.openDetails.otherDetails),
      ontoggle: (e) => {
        app.openDetails.otherDetails = e.currentTarget.open;
      },
    });
    otherDetails.appendChild(
      el("summary", { class: "settings-summary", "data-focus-id": "acc:otherDetails" }, [
        el("span", { class: "settings-summary-left" }, [
          el("span", { text: t("section.otherAndDetails") }),
          modOther ? el("span", { class: "badge badge-pending", text: t("field.modified") }) : null,
        ]),
        svgChevron(),
      ])
    );
    otherDetails.appendChild(
      el("div", { class: "settings-body" }, [
        el("div", null, [
          el("div", { class: "settings-subhead" }, [
            el("h3", { class: "settings-subtitle", text: t("section.other") }),
          ]),
          renderOtherBody(pids),
        ]),
        el("hr", { class: "settings-divider" }),
        el("div", null, [
          el("div", { class: "settings-subhead" }, [
            el("h3", { class: "settings-subtitle", text: t("section.fixed") }),
          ]),
          renderFixedBody(pids, false),
        ]),
      ])
    );
    stack.appendChild(otherDetails);

    return stack;
  }

  function renderMultiSelector() {
    const projects = (app.state && app.state.projects) || [];
    const selectedSet = new Set(app.route.ids);
    const answeringIds = projects.filter((p) => p.answered).map((p) => p.id);
    const selectedAnswering = answeringIds.filter((id) => selectedSet.has(id));

    const details = el("details", {
      class: "multi-picker",
      open: app.multiMenuOpen,
      ontoggle: (e) => {
        app.multiMenuOpen = e.currentTarget.open;
      },
    });

    details.appendChild(
      el("summary", { "data-focus-id": "multi-summary" }, [
        el("span", { text: t("multi.chooseLabel") + ": " }),
        el("strong", { text: tp("multi.selectedCount", selectedAnswering.length) }),
      ])
    );

    const menu = el("div", { class: "multi-menu" });
    menu.appendChild(
      el("div", { class: "multi-menu-head" }, [
        el("button", {
          type: "button",
          class: "btn btn-sm btn-ghost",
          text: t("multi.selectAll"),
          onclick: () => applyMultiSelection(answeringIds),
        }),
        el("button", {
          type: "button",
          class: "btn btn-sm btn-ghost",
          text: t("multi.clearAll"),
          onclick: () => applyMultiSelection([]),
        }),
      ])
    );

    const allSelected = answeringIds.length > 0 && selectedAnswering.length === answeringIds.length;
    const someSelected = selectedAnswering.length > 0 && !allSelected;
    const allCb = el("input", {
      type: "checkbox",
      checked: allSelected,
      disabled: !answeringIds.length,
      "data-focus-id": "multi-cb:all",
      onchange: (e) => {
        const wantAll = e.target.checked;
        if (hasUnsavedChanges()) {
          e.target.checked = !wantAll;
        }
        applyMultiSelection(wantAll ? answeringIds : [], "multi-cb:all");
      },
    });
    if (someSelected) {
      allCb.indeterminate = true;
      allCb.setAttribute("aria-checked", "mixed");
    }
    menu.appendChild(
      el("label", { class: "multi-option multi-option-all" + (!answeringIds.length ? " is-disabled" : "") }, [
        allCb,
        el("span", { class: "multi-option-text" }, [
          el("span", { class: "multi-option-row" }, [
            el("span", { text: t("multi.allProjects") }),
            el("span", { class: "badge badge-neutral", text: String(answeringIds.length) }),
          ]),
        ]),
      ])
    );

    for (const p of projects) {
      const checked = selectedSet.has(p.id) && p.answered;
      const badgeCls = !p.answered
        ? "badge-error"
        : p.control === "active"
        ? "badge-active"
        : p.control === "paused"
        ? "badge-paused"
        : "badge-stopped";
      const badgeText = !p.answered ? t("multi.unavailable") : stateLabel(p.control);

      const cb = el("input", {
        type: "checkbox",
        checked,
        disabled: !p.answered,
        "data-focus-id": "multi-cb:" + p.id,
        onchange: (e) => {
          const wantChecked = e.target.checked;
          // Revert checkbox immediately if dirty until dialog resolves.
          if (hasUnsavedChanges()) {
            e.target.checked = !wantChecked;
          }
          const next = wantChecked
            ? Array.from(new Set([...app.route.ids, p.id]))
            : app.route.ids.filter((id) => id !== p.id);
          applyMultiSelection(next, "multi-cb:" + p.id);
        },
      });

      const label = el("label", { class: "multi-option" + (!p.answered ? " is-disabled" : "") }, [
        cb,
        el("span", { class: "multi-option-text" }, [
          el("span", { class: "multi-option-row" }, [
            el("span", null, bdiAuto(p.name)),
            el("span", { class: "badge " + badgeCls, text: badgeText }),
          ]),
          !p.answered && p.error ? el("span", { class: "result-error-text", dir: "ltr" }, bdiLtr(p.error)) : null,
        ]),
      ]);
      menu.appendChild(label);
    }

    details.appendChild(menu);

    return el("div", { class: "multi-bar" }, [
      details,
      el("p", { class: "multi-hint", text: t("multi.mixedHint") }),
    ]);
  }

  function applyMultiSelection(nextIds, focusId) {
    const cleanNext = nextIds.filter((id) => {
      const meta = projectMeta(id);
      return meta && meta.answered;
    });
    const current = activeProjectIds();
    if (deepEqual(cleanNext, current)) return;

    confirmIfDirty(async () => {
      clearAllStaged();
      app.lastResults = null;
      app.route = { view: "multi", ids: cleanNext, explicitIds: true };
      const hash = multiHashFor(cleanNext);
      app.suppressHashPrompt = true;
      app.currentHash = hash;
      if (window.location.hash !== hash) window.location.hash = hash;
      app.suppressHashPrompt = false;

      const missing = cleanNext.filter((id) => !app.settingsById[id]);
      if (missing.length) {
        const locked = await fetchProjectSettings(missing);
        if (locked) {
          render();
          return;
        }
      }
      render(focusId);
    });
  }

  function renderResultsPanel(results) {
    const panel = el("div", { class: "result-panel" });
    panel.appendChild(
      el("div", { class: "result-panel-head" }, [
        el("h2", { text: results.kind === "action" ? t("result.actionTitle") : t("result.title") }),
        el("button", {
          type: "button",
          class: "btn btn-sm btn-ghost",
          text: t("result.dismiss"),
          onclick: () => {
            app.lastResults = null;
            render();
          },
        }),
      ])
    );

    if (results.anyRefused) {
      panel.appendChild(el("p", { class: "card-note", text: t("result.refusedKept") }));
    }

    for (const entry of results.entries) {
      const projBox = el("div", { class: "result-project" });
      if (entry.projectId) {
        projBox.appendChild(el("p", { class: "result-project-name" }, bdiAuto(projectName(entry.projectId))));
      }
      const list = el("ul", { class: "result-items" });
      for (const item of entry.items) {
        const descNode = item.op
          ? describeOp(entry.projectId, item.op, item.meta, item.result)
          : el("span", { text: t("save.dialogTitle") });
        const li = el("li", { class: "result-item" }, [
          el("span", {
            class: "badge " + (item.ok ? "badge-active" : "badge-error"),
            text: item.ok ? t("result.applied") : t("result.refused"),
          }),
          el("span", null, descNode),
        ]);
        if (!item.ok && item.error) {
          li.appendChild(el("span", { class: "result-error-text", dir: "ltr" }, bdiLtr(item.error)));
        }
        list.appendChild(li);
        if (item.warn && item.warn.length) {
          for (const w of item.warn) {
            list.appendChild(el("li", { class: "result-warn-text", dir: "ltr" }, bdiLtr(w)));
          }
        }
      }
      projBox.appendChild(list);

      if (entry.wake && entry.woken === false) {
        projBox.appendChild(
          el("div", { class: "wake-warning" }, [
            el("span", { text: t("result.wakeFailed") }),
            entry.wakeError ? el("span", { class: "wake-error-detail", dir: "ltr" }, bdiLtr(entry.wakeError)) : null,
          ])
        );
      }
      panel.appendChild(projBox);
    }

    return panel;
  }

  // ---------- Controls section ----------
  function renderControlsSection(pids) {
    const states = pids.map((pid) => app.settingsById[pid].control);
    const allSame = states.every((s) => s === states[0]);
    const currentState = allSame ? states[0] : "mixed";
    const totalWorking = pids.reduce((acc, pid) => acc + (app.settingsById[pid].workingWorkers || 0), 0);

    const anyNotActive = states.some((s) => s !== "active");
    const anyNotPaused = states.some((s) => s !== "paused");
    const anyNotStopped = states.some((s) => s !== "stopped");
    const stopStaged = isFieldModified(pids, "stop");
    const startAction = states.every((s) => s === "paused" || s === "active") && states.includes("paused") ? "resume" : "activate";

    const badgeCls =
      currentState === "active"
        ? "badge-active"
        : currentState === "paused"
        ? "badge-paused"
        : currentState === "stopped"
        ? "badge-stopped"
        : "badge-mixed";

    const workersLabel =
      totalWorking > 0 ? tp("controls.workingWorkers", totalWorking) : t("controls.workingNone");

    const card = el("section", { class: "card", "aria-labelledby": "sec-controls" });
    card.appendChild(
      el("div", { class: "card-head" }, [
        el("h2", { class: "card-title", id: "sec-controls", text: t("section.controls") }),
      ])
    );

    const dotCls =
      currentState === "active"
        ? "dot-green"
        : currentState === "paused"
        ? "dot-amber"
        : currentState === "stopped"
        ? "dot-muted"
        : "dot-amber";

    card.appendChild(
      el("div", { class: "controls-grid" }, [
        el("div", { class: "controls-meta" }, [
          el("span", { class: "field-label", text: t("controls.stateLabel") + ":" }),
          el("span", { class: "badge " + badgeCls }, [
            el("span", { class: "dot " + dotCls, "aria-hidden": "true" }),
            stateLabel(currentState),
          ]),
          el("span", { class: "badge badge-neutral", text: workersLabel }),
        ]),
        el("div", { class: "controls-buttons" }, [
          // Activating and resuming do the same in the engine, so one button starts work: it says Resume after a pause.
          el("button", {
            type: "button",
            class: "btn",
            disabled: app.busy || !anyNotActive,
            text: app.busy ? t("controls.acting") : startAction === "resume" ? t("controls.resume") : t("controls.activate"),
            "data-focus-id": "ctrl:start",
            onclick: () => runImmediateControl(startAction),
          }),
          el("button", {
            type: "button",
            class: "btn",
            disabled: app.busy || !anyNotPaused,
            text: t("controls.pause"),
            "data-focus-id": "ctrl:pause",
            onclick: () => runImmediateControl("pause"),
          }),
          el("button", {
            type: "button",
            class: "btn " + (stopStaged ? "btn-danger-active" : "btn-danger"),
            disabled: app.busy || !anyNotStopped,
            "aria-pressed": stopStaged ? "true" : "false",
            text: stopStaged ? t("controls.stopStaged") : t("controls.stop"),
            "data-focus-id": "ctrl:stop",
            onclick: () => {
              if (stopStaged) clearSharedField(pids, "stop");
              else setSharedField(pids, "stop", true);
              render("ctrl:stop");
            },
          }),
        ]),
      ])
    );

    card.appendChild(
      el("div", { class: "controls-notes" }, [
        el("p", { text: t("controls.immediateNote") }),
        el("p", { text: t("controls.stopNote") }),
      ])
    );

    return card;
  }

  // ---------- Models section ----------
  function renderModelsBody(pids) {
    const frag = document.createDocumentFragment();
    if (app.catalog && !app.catalog.known) {
      frag.appendChild(
        el("div", { class: "notice-box" }, [
          el("p", { text: t("models.catalogUnknown") }),
          app.catalog.reason ? el("p", { class: "notice-detail", dir: "ltr" }, bdiLtr(app.catalog.reason)) : null,
        ])
      );
    }

    const rows = el("div", { class: "model-rows" });
    for (const role of MODEL_ROLES) {
      rows.appendChild(renderRoleModelRow(pids, role));
    }
    frag.appendChild(rows);
    return frag;
  }

  function renderModelsSection(pids) {
    const card = el("section", { class: "card", "aria-labelledby": "sec-models" });
    card.appendChild(
      el("div", { class: "card-head" }, [
        el("h2", { class: "card-title", id: "sec-models", text: t("section.models") }),
        el("p", { class: "card-note", text: t("models.orchestratorNote") }),
      ])
    );
    card.appendChild(renderModelsBody(pids));
    return card;
  }

  function renderRoleModelRow(pids, role) {
    const modelState = sharedFieldState(pids, "roleModel:" + role);
    const effortState = sharedFieldState(pids, "roleEffort:" + role);
    const pairList = role === "implementer" ? allPairModels(pids) : [];
    const anyPairMod = pairList.some((m) => isFieldModified(pids, "pairEffort:" + m));
    const applyAll = app.route.view === "single" && Boolean(app.applyAllRoles[role]);
    const rowModified = modelState.modified || effortState.modified || anyPairMod || applyAll;

    // Effective display across selected projects (for default labels & sources).
    const displays = pids.map((pid) => effectiveRoleDisplay(app.settingsById[pid], pid, role));
    const sameModelDisplay = displays.every((d) => deepEqual(d.modelValue, displays[0].modelValue) && d.modelSource === displays[0].modelSource);
    const sameEffortDisplay = displays.every((d) => d.effortValue === displays[0].effortValue && d.effortSource === displays[0].effortSource);

    const severalChosen = Array.isArray(modelState.value);
    const isPairMode = role === "implementer" && !modelState.mixed && (severalChosen || modelState.value === "default");
    const isOrchUnset = role === "orchestrator" && !modelState.mixed && modelState.value === "default";

    // Build model value node
    let modelValueNode;
    if (modelState.mixed || !sameModelDisplay) {
      modelValueNode = el("span", { class: "badge badge-mixed", text: t("field.mixed") });
    } else if (severalChosen) {
      modelValueNode = bdiLtr(modelState.value.join(" / "));
    } else if (isPairMode) {
      modelValueNode = tn("models.defaultPair", { models: bdiLtr((displays[0].modelValue || []).join(" / ")) });
    } else if (isOrchUnset) {
      modelValueNode = el("span", { text: t("models.setInT3") });
    } else if (displays[0].modelSource === "default") {
      modelValueNode = tn("models.defaultWith", { value: bdiLtr(displays[0].modelValue) });
    } else {
      modelValueNode = bdiLtr(displays[0].modelValue);
    }

    const row = el("div", { class: "model-row" + (rowModified ? " is-modified" : "") });
    const roleCol = el("div", { class: "model-role-col" }, [
      el("span", { class: "model-role-name", text: roleLabel(role) }),
      rowModified ? el("span", { class: "badge badge-accent", text: t("field.modified") }) : null,
    ]);

    // Model field
    const modelField = el("div", { class: "field-col" }, [
      el("div", { class: "field-label-row" }, [
        el("span", { class: "field-label", text: t("models.modelLabel") }),
        modelState.modified
          ? el("button", {
              type: "button",
              class: "btn btn-sm btn-ghost",
              text: t("field.undo"),
              onclick: () => {
                clearSharedField(pids, "roleModel:" + role);
                if (role === "implementer") dropStrayPairEfforts(pids);
                render("roleModel:" + role);
              },
            })
          : null,
      ]),
    ]);

    if (catalogKnown()) {
      modelField.appendChild(
        el(
          "button",
          {
            type: "button",
            class: "picker-trigger",
            "data-focus-id": "roleModel:" + role,
            "aria-label": roleLabel(role) + " — " + t("models.modelLabel"),
            onclick: () =>
              openModelPicker({
                isTask: false,
                role,
                targetLabel: roleLabel(role),
                mixed: modelState.mixed,
                currentModel: modelState.value,
                focusId: "roleModel:" + role,
              }),
          },
          [
            el("span", { class: "picker-trigger-value" }, modelValueNode),
            el("span", { class: "picker-trigger-action", text: t("models.changeModel") }),
          ]
        )
      );
    } else {
      modelField.appendChild(el("div", { class: "readonly-value" }, modelValueNode));
    }

    // Effort field (for single-model roles, or when implementer has a picked single model)
    const effortField = el("div", { class: "field-col" });
    if (isPairMode) {
      // Pair efforts are rendered cleanly right below!
      effortField.appendChild(el("span", { class: "field-label", text: t("models.effortLabel") }));
      effortField.appendChild(
        el("div", { class: "readonly-value" }, [
          el("span", { class: "source-tag", text: t("models.pairTitle") }),
        ])
      );
    } else if (isOrchUnset) {
      effortField.appendChild(el("span", { class: "field-label", text: t("models.effortLabel") }));
      effortField.appendChild(el("div", { class: "readonly-value", text: t("models.noEffort") }));
    } else {
      const effortId = "effort-" + role;
      effortField.appendChild(
        el("div", { class: "field-label-row" }, [
          el("label", { class: "field-label", for: effortId, text: t("models.effortLabel") }),
          effortState.modified
            ? el("button", {
                type: "button",
                class: "btn btn-sm btn-ghost",
                text: t("field.undo"),
                onclick: () => {
                  clearSharedField(pids, "roleEffort:" + role);
                  render("roleEffort:" + role);
                },
              })
            : null,
        ])
      );

      if (!catalogKnown()) {
        const effText =
          effortState.mixed || !sameEffortDisplay
            ? el("span", { class: "badge badge-mixed", text: t("field.mixed") })
            : displays[0].effortValue === null
            ? el("span", { text: t("models.default") })
            : displays[0].effortSource === "default"
            ? tn("models.defaultWith", { value: bdiLtr(displays[0].effortValue) })
            : bdiLtr(displays[0].effortValue);
        effortField.appendChild(el("div", { class: "readonly-value" }, effText));
      } else {
        const effectiveModelId = !modelState.mixed && sameModelDisplay && typeof displays[0].modelValue === "string" ? displays[0].modelValue : null;
        // The engine takes a model's own extra levels only when that model is chosen; a default model takes the standard ones.
        const offered =
          effectiveModelId && displays[0].modelSource !== "default" ? offeredEffortsFor(effectiveModelId, true) : STANDARD_EFFORTS.slice();
        if (offered && offered.length === 0) {
          effortField.appendChild(el("div", { class: "readonly-value", text: t("models.noEffort") }));
        } else {
          const select = el("select", {
            id: effortId,
            class: "select",
            "data-focus-id": "roleEffort:" + role,
            onchange: (e) => {
              if (e.target.value === "__mixed__") return;
              setSharedField(pids, "roleEffort:" + role, e.target.value);
              render("roleEffort:" + role);
            },
          });
          if (effortState.mixed) {
            select.appendChild(el("option", { value: "__mixed__", text: t("field.mixed") }));
          }
          const defaultEffLabel =
            sameEffortDisplay && displays[0].effortSource === "default" && displays[0].effortValue
              ? t("models.defaultWith", { value: displays[0].effortValue })
              : t("models.default");
          select.appendChild(el("option", { value: "default", text: defaultEffLabel }));
          const list = offered || STANDARD_EFFORTS;
          for (const eff of list) {
            select.appendChild(el("option", { value: eff, text: eff }));
          }
          if (!effortState.mixed && effortState.value !== "default" && !list.includes(effortState.value)) {
            select.appendChild(el("option", { value: effortState.value, text: effortState.value }));
          }
          select.value = effortState.mixed ? "__mixed__" : effortState.value;
          effortField.appendChild(select);

          // Warn if picked model does not accept the currently effective effort.
          if (effectiveModelId && offered && offered.length && sameEffortDisplay && displays[0].effortValue && !offered.includes(displays[0].effortValue)) {
            effortField.appendChild(el("span", { class: "field-warn", text: t("models.effortMismatch") }));
          }
        }
      }
    }

    row.appendChild(el("div", { class: "model-row-top" }, [roleCol, modelField, effortField]));

    // One effort per model while several take turns as the implementer.
    if (isPairMode && pairList.length) {
      const pairBox = el("div", { class: "pair-box" });
      pairBox.appendChild(el("p", { class: "field-hint", text: t("models.pairNote") }));
      const grid = el("div", { class: "pair-grid" });

      for (const pm of pairList) {
        const key = "pairEffort:" + pm;
        const st = sharedFieldState(pids, key);
        const effId = "pair-eff-" + pm.replace(/[^a-zA-Z0-9_-]/g, "_");
        const pairItem = el("div", { class: "pair-item" + (st.modified ? " is-modified" : "") });

        // Effective fallback effort for this pair model across chosen projects.
        const fallbackEfforts = pids.map((pid) => {
          const snap = app.settingsById[pid];
          const pInfo = snap.models.implementer.pair && snap.models.implementer.pair[pm];
          return pInfo ? pInfo.effort : snap.models.implementer.effort;
        });
        const sameFallback = fallbackEfforts.every((v) => v === fallbackEfforts[0]);

        pairItem.appendChild(
          el("div", { class: "field-label-row" }, [
            el("label", { class: "field-label-strong", for: effId }, bdiLtr(pm)),
            st.modified
              ? el("button", {
                  type: "button",
                  class: "btn btn-sm btn-ghost",
                  text: t("field.undo"),
                  onclick: () => {
                    clearSharedField(pids, key);
                    render(key);
                  },
                })
              : null,
          ])
        );

        if (!catalogKnown()) {
          const valNode = st.mixed
            ? el("span", { class: "badge badge-mixed", text: t("field.mixed") })
            : st.value === "default" && sameFallback
            ? tn("models.defaultWith", { value: bdiLtr(fallbackEfforts[0]) })
            : bdiLtr(st.value === "default" ? fallbackEfforts[0] || t("models.default") : st.value);
          pairItem.appendChild(el("div", { class: "readonly-value" }, valNode));
        } else {
          const offered = offeredEffortsFor(pm, true) || STANDARD_EFFORTS;
          if (offered.length === 0) {
            pairItem.appendChild(el("div", { class: "readonly-value", text: t("models.noEffort") }));
          } else {
            const sel = el("select", {
              id: effId,
              class: "select",
              "data-focus-id": key,
              onchange: (e) => {
                if (e.target.value === "__mixed__") return;
                setSharedField(pids, key, e.target.value);
                render(key);
              },
            });
            if (st.mixed) sel.appendChild(el("option", { value: "__mixed__", text: t("field.mixed") }));
            const defaultLabel =
              sameFallback && !st.modified && st.value === "default"
                ? t("models.defaultWith", { value: fallbackEfforts[0] })
                : t("models.default");
            sel.appendChild(el("option", { value: "default", text: defaultLabel }));
            for (const eff of offered) {
              sel.appendChild(el("option", { value: eff, text: eff }));
            }
            if (!st.mixed && st.value !== "default" && !offered.includes(st.value)) {
              sel.appendChild(el("option", { value: st.value, text: st.value }));
            }
            sel.value = st.mixed ? "__mixed__" : st.value;
            pairItem.appendChild(sel);
          }
        }
        grid.appendChild(pairItem);
      }

      pairBox.appendChild(grid);
      row.appendChild(pairBox);
    }

    if (app.route.view === "single") {
      const cbId = "apply-all-" + role;
      row.appendChild(
        el("div", { class: "model-row-foot" }, [
          el("label", { class: "model-apply-all", for: cbId }, [
            el("input", {
              id: cbId,
              type: "checkbox",
              checked: applyAll,
              "data-focus-id": "applyAll:" + role,
              onchange: (e) => {
                if (e.target.checked) app.applyAllRoles[role] = true;
                else delete app.applyAllRoles[role];
                render("applyAll:" + role);
              },
            }),
            el("span", { text: t("models.applyAll") }),
          ]),
        ])
      );
    }

    return row;
  }

  // ---------- Switches section ----------
  function renderSwitchesBody(pids) {
    const list = el("div", { class: "switch-list" });
    for (const sw of SWITCHES) {
      const key = "switch:" + sw;
      const st = sharedFieldState(pids, key);
      const inputId = "sw-" + sw;

      const cb = el("input", {
        id: inputId,
        type: "checkbox",
        class: "switch-input",
        checked: !st.mixed && Boolean(st.value),
        "data-focus-id": key,
        onchange: (e) => {
          setSharedField(pids, key, Boolean(e.target.checked));
          render(key);
        },
      });
      if (st.mixed) {
        cb.indeterminate = true;
        cb.setAttribute("aria-checked", "mixed");
      }

      const stateText = st.mixed ? t("field.mixed") : st.value ? t("switch.on") : t("switch.off");

      const row = el("div", { class: "switch-row" + (st.modified ? " is-modified" : "") }, [
        el("div", { class: "switch-info" }, [
          el("div", { class: "switch-title-row" }, [
            el("label", { class: "field-label-strong", for: inputId, text: switchLabel(sw) }),
            st.mixed ? el("span", { class: "badge badge-mixed", text: t("field.mixed") }) : null,
            st.modified ? el("span", { class: "badge badge-accent", text: t("field.modified") }) : null,
          ]),
          el("p", { class: "field-hint", text: switchDesc(sw) }),
        ]),
        el("div", { class: "switch-control" }, [
          st.modified
            ? el("button", {
                type: "button",
                class: "btn btn-sm btn-ghost",
                text: t("field.undo"),
                onclick: () => {
                  clearSharedField(pids, key);
                  render(key);
                },
              })
            : null,
          el("span", { class: "field-label", text: stateText }),
          cb,
        ]),
      ]);
      list.appendChild(row);
    }
    return list;
  }

  function renderSwitchesSection(pids) {
    const card = el("section", { class: "card", "aria-labelledby": "sec-switches" });
    card.appendChild(
      el("div", { class: "card-head" }, [
        el("h2", { class: "card-title", id: "sec-switches", text: t("section.switches") }),
      ])
    );
    card.appendChild(renderSwitchesBody(pids));
    return card;
  }

  // ---------- Other settings section ----------
  function parseLines(text) {
    return String(text || "")
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
  }

  function renderOtherBody(pids) {
    const grid = el("div", { class: "other-grid" });

    // Docs paths & guarded paths
    for (const spec of [
      { key: "docsPaths", id: "other-docs-paths", label: t("other.docsPaths"), hint: t("other.docsPathsHint") },
      { key: "guarded", id: "other-guarded", label: t("other.guarded"), hint: t("other.guardedHint") },
    ]) {
      const st = sharedFieldState(pids, spec.key);
      const group = el("div", { class: "field-group" + (st.modified ? " is-modified" : ""), "data-field-group": spec.key });
      const badges = el("span", { class: "switch-title-row", "data-badges": spec.key }, [
        el("label", { class: "field-label-strong", for: spec.id, text: spec.label }),
        st.mixed ? el("span", { class: "badge badge-mixed", text: t("field.mixed") }) : null,
        st.modified ? el("span", { class: "badge badge-accent", text: t("field.modified") }) : null,
      ]);
      const undoBtn = el("button", {
        type: "button",
        class: "btn btn-sm btn-ghost",
        text: t("field.undo"),
        hidden: !st.modified,
        "data-undo": spec.key,
        onclick: () => {
          clearSharedField(pids, spec.key);
          render(spec.key);
        },
      });
      group.appendChild(el("div", { class: "field-label-row" }, [badges, undoBtn]));

      const ta = el("textarea", {
        id: spec.id,
        class: "textarea",
        dir: "ltr",
        placeholder: st.mixed ? t("other.mixedPlaceholder") : "",
        "data-focus-id": spec.key,
        oninput: (e) => {
          setSharedField(pids, spec.key, parseLines(e.target.value));
          syncInlineFieldDecoration(pids, spec.key);
          updateSaveBar();
        },
      });
      ta.value = st.mixed ? "" : (st.value || []).join("\n");
      group.appendChild(ta);
      group.appendChild(el("p", { class: "field-hint", text: spec.hint }));
      grid.appendChild(group);
    }

    // Quiet minutes
    const qSt = sharedFieldState(pids, "quietMinutes");
    const qGroup = el("div", { class: "field-group" + (qSt.modified ? " is-modified" : ""), "data-field-group": "quietMinutes" });
    const qBadges = el("span", { class: "switch-title-row", "data-badges": "quietMinutes" }, [
      el("label", { class: "field-label-strong", for: "other-quiet", text: t("other.quietMinutes") }),
      qSt.mixed ? el("span", { class: "badge badge-mixed", text: t("field.mixed") }) : null,
      qSt.modified ? el("span", { class: "badge badge-accent", text: t("field.modified") }) : null,
    ]);
    const qUndo = el("button", {
      type: "button",
      class: "btn btn-sm btn-ghost",
      text: t("field.undo"),
      hidden: !qSt.modified,
      "data-undo": "quietMinutes",
      onclick: () => {
        clearSharedField(pids, "quietMinutes");
        render("quietMinutes");
      },
    });
    qGroup.appendChild(el("div", { class: "field-label-row" }, [qBadges, qUndo]));

    const qInput = el("input", {
      id: "other-quiet",
      type: "number",
      min: "1",
      step: "1",
      class: "input input-narrow",
      dir: "ltr",
      placeholder: qSt.mixed ? t("field.mixed") : "",
      "data-focus-id": "quietMinutes",
      oninput: (e) => {
        const raw = e.target.value.trim();
        const val = raw === "" ? null : Number(raw);
        setSharedField(pids, "quietMinutes", val);
        syncInlineFieldDecoration(pids, "quietMinutes");
        updateSaveBar();
      },
    });
    qInput.value = qSt.mixed || qSt.value === null || qSt.value === undefined ? "" : String(qSt.value);
    qGroup.appendChild(qInput);
    qGroup.appendChild(el("p", { class: "field-hint", text: t("other.quietMinutesHint") }));
    grid.appendChild(qGroup);

    return grid;
  }

  function renderOtherSection(pids) {
    const card = el("section", { class: "card", "aria-labelledby": "sec-other" });
    card.appendChild(
      el("div", { class: "card-head" }, [
        el("h2", { class: "card-title", id: "sec-other", text: t("section.other") }),
      ])
    );
    card.appendChild(renderOtherBody(pids));
    return card;
  }

  function syncInlineFieldDecoration(pids, key) {
    const group = document.querySelector('[data-field-group="' + key + '"]');
    if (!group) return;
    const st = sharedFieldState(pids, key);
    group.classList.toggle("is-modified", st.modified);
    const undo = group.querySelector('[data-undo="' + key + '"]');
    if (undo) undo.hidden = !st.modified;
    const badges = group.querySelector('[data-badges="' + key + '"]');
    if (badges) {
      const label = badges.querySelector("label");
      badges.textContent = "";
      if (label) badges.appendChild(label);
      if (st.mixed) badges.appendChild(el("span", { class: "badge badge-mixed", text: t("field.mixed") }));
      if (st.modified) badges.appendChild(el("span", { class: "badge badge-accent", text: t("field.modified") }));
    }
  }

  // ---------- Tasks & Plans section ----------
  function isTaskFinished(task) {
    return FINISHED_STATES.has(task.state);
  }

  function isTaskQueued(task) {
    return task.state === "waiting";
  }

  function isTaskWorking(task) {
    return !isTaskFinished(task) && (Boolean(task.worker) || WORKING_STATES.has(task.state));
  }

  function isTaskAttention(task) {
    return ATTENTION_STATES.has(task.state);
  }

  function isTaskActive(task) {
    return !isTaskFinished(task) && !isTaskQueued(task);
  }

  function taskPriority(task) {
    if (isTaskWorking(task)) return 0;
    if (isTaskAttention(task)) return 1;
    if (isTaskActive(task)) return 2;
    if (isTaskQueued(task)) return 3;
    return 4;
  }

  function planPriority(plan, allPlanTasks) {
    if (allPlanTasks.some(isTaskWorking)) return 0;
    if (allPlanTasks.some(isTaskAttention)) return 1;
    if (allPlanTasks.some(isTaskActive)) return 2;
    if (plan.status !== "done" && allPlanTasks.some(isTaskQueued)) return 3;
    if (plan.status !== "done") return 4;
    return 5;
  }

  function taskVisualTone(task) {
    if (task.state === "implementing" || (task.worker && (task.worker.role === "implementer" || task.worker.role === "docs"))) {
      return "implementing";
    }
    if (task.state === "reviewing" || (task.worker && task.worker.role === "reviewer")) {
      return "reviewing";
    }
    if (task.state === "merging" || (task.worker && task.worker.role === "devops")) {
      return "merging";
    }
    if (task.state === "asking") return "asking";
    if (task.state === "blocked" || task.state === "ci_failed") return "error";
    if (task.state === "merged") return "merged";
    if (task.state === "waiting") return "waiting";
    if (isTaskFinished(task)) return "finished";
    return "in-flight";
  }

  function inferredWorkerRole(task) {
    if (task.worker && task.worker.role) return task.worker.role;
    if (task.state === "reviewing") return "reviewer";
    if (task.state === "merging") return "devops";
    if (task.kind === "docs") return "docs";
    return "implementer";
  }

  function taskTabEmptyText(filter) {
    if (filter === "active") return t("tasks.emptyActive");
    if (filter === "queued") return t("tasks.emptyQueued");
    if (filter === "finished") return t("tasks.emptyFinished");
    return t("tasks.emptyOpen");
  }

  function lockedReasonForPlanDocs(plan) {
    if (plan.status === "done") return t("tasks.locked.planDone");
    return t("tasks.locked.docsStarted");
  }

  function lockedReasonForTask(task, control) {
    if (FINISHED_STATES.has(task.state)) return t("tasks.locked.finished");
    if (control === "skipDevops" && task.state === "merging") return t("tasks.locked.merging");
    if (control === "implementer") {
      if (task.kind === "docs") return t("tasks.locked.docsKind");
      if (task.kind === "pipeline") return t("tasks.locked.pipelineKind");
    }
    return t("tasks.locked.finished");
  }

  function computeProjectBoardData(snap) {
    const plans = snap.plans || [];
    const tasks = snap.tasks || [];
    const counts = {
      working: 0,
      attention: 0,
      active: 0,
      queued: 0,
      open: 0,
      finished: 0,
      openPlans: plans.filter((p) => p.status !== "done").length,
      donePlans: plans.filter((p) => p.status === "done").length,
    };
    const allTasksByPlan = new Map();
    for (const task of tasks) {
      if (isTaskWorking(task)) counts.working += 1;
      if (isTaskAttention(task)) counts.attention += 1;
      if (isTaskActive(task)) counts.active += 1;
      if (isTaskQueued(task)) counts.queued += 1;
      if (isTaskFinished(task)) counts.finished += 1;
      if (!allTasksByPlan.has(task.plan)) allTasksByPlan.set(task.plan, []);
      allTasksByPlan.get(task.plan).push(task);
    }
    counts.open = counts.active + counts.queued;

    // Unified plan list (including any synthetic plan names referenced by tasks)
    const planEntries = [];
    const seenPlans = new Set();
    for (let idx = 0; idx < plans.length; idx += 1) {
      const plan = plans[idx];
      seenPlans.add(plan.name);
      const allPlanTasks = allTasksByPlan.get(plan.name) || [];
      planEntries.push({
        plan,
        allPlanTasks,
        priority: planPriority(plan, allPlanTasks),
        order: idx,
      });
    }
    let extraIdx = plans.length;
    for (const [planName, allPlanTasks] of allTasksByPlan.entries()) {
      if (seenPlans.has(planName)) continue;
      const syntheticPlan = { name: planName, status: "open", skipDocs: false, canChangeDocs: false };
      planEntries.push({
        plan: syntheticPlan,
        allPlanTasks,
        priority: planPriority(syntheticPlan, allPlanTasks),
        order: extraIdx,
      });
      extraIdx += 1;
    }
    planEntries.sort((a, b) => a.priority - b.priority || a.order - b.order);

    const defaultFilter =
      counts.active > 0
        ? "active"
        : counts.queued > 0
        ? "queued"
        : counts.openPlans > 0
        ? "open"
        : "finished";

    return { plans, tasks, counts, planEntries, defaultFilter };
  }

  function planBadgeInfo(plan, allPlanTasks) {
    if (plan.status === "done") {
      return { cls: "badge-green", dot: "dot-green", label: planStatusLabel("done") };
    }
    if (allPlanTasks.some((x) => x.state === "blocked" || x.state === "ci_failed")) {
      return { cls: "badge-red", dot: "dot-red", label: t("tasks.planAttention") };
    }
    if (allPlanTasks.some((x) => x.state === "asking")) {
      return { cls: "badge-amber", dot: "dot-amber", label: t("tasks.planAttention") };
    }
    if (allPlanTasks.some((x) => x.state === "implementing" || (x.worker && (x.worker.role === "implementer" || x.worker.role === "docs")))) {
      return { cls: "badge-green", dot: "dot-working", label: t("tasks.planRunning") };
    }
    if (allPlanTasks.some((x) => x.state === "merging" || (x.worker && x.worker.role === "devops"))) {
      return { cls: "badge-cyan", dot: "dot-cyan", label: t("tasks.planMerging") };
    }
    if (allPlanTasks.some((x) => x.state === "reviewing" || (x.worker && x.worker.role === "reviewer"))) {
      return { cls: "badge-pink", dot: "dot-pink", label: t("tasks.planReviewing") };
    }
    return { cls: "badge-neutral", dot: null, label: planStatusLabel(plan.status) };
  }

  function renderPlanCard(pid, plan, allPlanTasks) {
    const skipKey = "planSkipDocs:" + plan.name;
    const skipVal = effectiveFieldValue(pid, skipKey);
    const skipMod = isFieldStagedFor(pid, skipKey);
    const skipId = "plan-skip-" + pid + "-" + plan.name.replace(/[^a-zA-Z0-9_-]/g, "_");

    const total = allPlanTasks.length;
    const done = allPlanTasks.filter(isTaskFinished).length;
    const working = allPlanTasks.filter(isTaskWorking).length;
    const badgeInfo = planBadgeInfo(plan, allPlanTasks);

    const top = el("div", { class: "plan-top" }, [
      el("h3", { class: "plan-title" }, bdiAuto(plan.name)),
      el("div", { class: "plan-badges" }, [
        el("span", { class: "badge " + badgeInfo.cls }, [
          badgeInfo.dot ? el("span", { class: "dot " + badgeInfo.dot, "aria-hidden": "true" }) : null,
          el("span", { text: badgeInfo.label }),
        ]),
        skipMod ? el("span", { class: "badge badge-pending", text: t("field.modified") }) : null,
      ]),
    ]);

    const progressRow =
      total > 0
        ? el("div", { class: "progress-row" }, [
            el("progress", { class: "progress-native", max: String(total), value: String(done) }),
            el("span", { class: "progress-count", text: t("tasks.planProgress", { done, total }) }),
          ])
        : null;

    const skipControl = el("div", null, [
      el("label", { class: "checkbox-row" + (!plan.canChangeDocs ? " is-disabled" : "") }, [
        el("input", {
          id: skipId,
          type: "checkbox",
          checked: Boolean(skipVal),
          disabled: !plan.canChangeDocs,
          "data-focus-id": pid + ":" + skipKey,
          onchange: (e) => {
            setProjectField(pid, skipKey, Boolean(e.target.checked));
            render(pid + ":" + skipKey);
          },
        }),
        el("span", { text: t("tasks.skipDocs") }),
      ]),
      !plan.canChangeDocs ? el("span", { class: "lock-reason", text: lockedReasonForPlanDocs(plan) }) : null,
    ]);

    return el(
      "article",
      { class: "plan-card" + (working > 0 ? " has-working" : "") + (skipMod ? " is-modified" : "") },
      [top, el("div", null, [progressRow, skipControl])]
    );
  }

  function renderSegmentedTabs(pid, counts, activeFilter, ariaLabel) {
    const tabs = [
      { id: "active", label: t("tasks.tabActive", { n: counts.active }), dot: counts.working > 0 || counts.active > 0 },
      { id: "queued", label: t("tasks.tabQueued", { n: counts.queued }), dot: false },
      { id: "open", label: t("tasks.tabOpen", { n: counts.open }), dot: false },
      { id: "finished", label: t("tasks.tabFinished", { n: counts.finished }), dot: false },
    ];
    const bar = el("div", { class: "segmented", role: "tablist", "aria-label": ariaLabel });
    for (const tab of tabs) {
      const focusId = pid + ":tab:" + tab.id;
      const selected = activeFilter === tab.id;
      bar.appendChild(
        el(
          "button",
          {
            type: "button",
            role: "tab",
            class: "seg-btn",
            "aria-selected": selected ? "true" : "false",
            "data-focus-id": focusId,
            onclick: () => {
              app.taskFilter[pid] = tab.id;
              render(focusId);
            },
          },
          [
            tab.dot ? el("span", { class: "dot dot-green", "aria-hidden": "true" }) : null,
            el("span", { text: tab.label }),
          ]
        )
      );
    }
    return bar;
  }

  function filterAndSortTasks(tasks, activeFilter) {
    const matches = (task) => {
      if (activeFilter === "active") return isTaskActive(task);
      if (activeFilter === "queued") return isTaskQueued(task);
      if (activeFilter === "open") return !isTaskFinished(task);
      return isTaskFinished(task);
    };
    return tasks.filter(matches).sort((a, b) => taskPriority(a) - taskPriority(b));
  }

  function renderSinglePlansAndTasks(pid) {
    const snap = app.settingsById[pid];
    const frag = document.createDocumentFragment();
    const { plans, tasks, counts, planEntries, defaultFilter } = computeProjectBoardData(snap);

    if (!plans.length && !tasks.length) {
      frag.appendChild(
        el("section", { class: "section-block", "aria-labelledby": "sec-plans" }, [
          el("div", { class: "section-header" }, [
            el("h2", { class: "section-title", id: "sec-plans", text: t("section.plans") }),
          ]),
          el("p", { class: "task-empty-note", text: t("tasks.empty") }),
        ])
      );
      return frag;
    }

    // ---- Plans Section ----
    const showDonePlans = Boolean(app.showFinishedPlans[pid]) || counts.openPlans === 0;
    const visiblePlanEntries = showDonePlans
      ? planEntries
      : planEntries.filter((e) => e.plan.status !== "done");

    const plansSection = el("section", { class: "section-block", "aria-labelledby": "sec-plans" });
    const plansHead = el("div", { class: "section-header" }, [
      el("h2", { class: "section-title", id: "sec-plans", text: t("section.plans") }),
      counts.donePlans > 0 && counts.openPlans > 0
        ? el("button", {
            type: "button",
            class: "btn btn-sm btn-ghost",
            "data-focus-id": pid + ":toggle-done-plans",
            text: showDonePlans
              ? t("tasks.hideFinishedPlans")
              : t("tasks.showFinishedPlans", { n: counts.donePlans }),
            onclick: () => {
              app.showFinishedPlans[pid] = !showDonePlans;
              render(pid + ":toggle-done-plans");
            },
          })
        : null,
    ]);
    plansSection.appendChild(plansHead);

    const overviewBar = el("div", { class: "overview-bar" }, [
      el("div", { class: "overview-pills" }, [
        el("span", { class: "badge badge-pill " + (counts.working > 0 ? "badge-green" : "badge-neutral") }, [
          el("span", { class: "dot " + (counts.working > 0 ? "dot-green dot-pulse" : "dot-muted"), "aria-hidden": "true" }),
          el("span", { text: tp("tasks.summaryWorking", counts.working) }),
        ]),
        counts.attention > 0
          ? el("span", { class: "badge badge-pill badge-amber" }, [
              el("span", { class: "dot dot-amber", "aria-hidden": "true" }),
              el("span", { text: tp("tasks.summaryAttention", counts.attention) }),
            ])
          : null,
        el("span", { class: "badge badge-pill badge-sky", text: tp("tasks.summaryQueued", counts.queued) }),
        el("span", { class: "badge badge-pill badge-neutral", text: tp("tasks.summaryFinished", counts.finished) }),
      ]),
      el("p", { class: "overview-note", text: t("tasks.queuedExplain") }),
    ]);
    plansSection.appendChild(overviewBar);

    if (visiblePlanEntries.length) {
      const plansGrid = el("div", { class: "plans-grid" });
      for (const entry of visiblePlanEntries) {
        plansGrid.appendChild(renderPlanCard(pid, entry.plan, entry.allPlanTasks));
      }
      plansSection.appendChild(plansGrid);
    }
    frag.appendChild(plansSection);

    // ---- Tasks Section ----
    const activeFilter = app.taskFilter[pid] || defaultFilter;
    const visibleTasks = filterAndSortTasks(tasks, activeFilter);

    const tasksSection = el("section", { class: "section-block", "aria-labelledby": "sec-tasks-only" });
    tasksSection.appendChild(
      el("div", { class: "section-header" }, [
        el("h2", { class: "section-title", id: "sec-tasks-only", text: t("section.tasksOnly") }),
      ])
    );

    tasksSection.appendChild(
      el("div", { class: "overview-bar" }, [
        renderSegmentedTabs(pid, counts, activeFilter, t("section.tasksOnly")),
        counts.attention > 0
          ? el("span", { class: "attention-tag" }, [
              el("span", { class: "dot dot-amber", "aria-hidden": "true" }),
              el("span", { text: tp("tasks.summaryAttention", counts.attention) }),
            ])
          : null,
      ])
    );

    if (!visibleTasks.length) {
      tasksSection.appendChild(el("p", { class: "task-empty-note", text: taskTabEmptyText(activeFilter) }));
    } else {
      const tasksGrid = el("ul", { class: "tasks-grid" });
      for (const task of visibleTasks) {
        tasksGrid.appendChild(renderTaskCard(pid, snap, task));
      }
      tasksSection.appendChild(tasksGrid);
    }
    frag.appendChild(tasksSection);

    return frag;
  }

  function renderTasksSection(pids, isMulti) {
    const card = el("section", { class: "card", "aria-labelledby": "sec-tasks" });
    card.appendChild(
      el("div", { class: "card-head" }, [
        el("h2", { class: "card-title", id: "sec-tasks", text: t("section.tasks") }),
      ])
    );

    for (const pid of pids) {
      const snap = app.settingsById[pid];
      const group = el("div", { class: "project-task-group" });
      if (isMulti) {
        group.appendChild(el("h3", { class: "project-group-heading" }, bdiAuto(projectName(pid))));
      }

      const { plans, tasks, counts, planEntries, defaultFilter } = computeProjectBoardData(snap);
      if (!plans.length && !tasks.length) {
        group.appendChild(el("p", { class: "card-note", text: t("tasks.empty") }));
        card.appendChild(group);
        continue;
      }

      const activeFilter = app.taskFilter[pid] || defaultFilter;
      const visibleTasks = filterAndSortTasks(tasks, activeFilter);

      group.appendChild(
        el("div", { class: "overview-bar" }, [
          renderSegmentedTabs(pid, counts, activeFilter, t("section.tasks")),
          counts.attention > 0
            ? el("span", { class: "attention-tag" }, [
                el("span", { class: "dot dot-amber", "aria-hidden": "true" }),
                el("span", { text: tp("tasks.summaryAttention", counts.attention) }),
              ])
            : null,
        ])
      );

      if (planEntries.length) {
        const plansGrid = el("div", { class: "plans-grid" });
        for (const entry of planEntries) {
          plansGrid.appendChild(renderPlanCard(pid, entry.plan, entry.allPlanTasks));
        }
        group.appendChild(plansGrid);
      }

      if (!visibleTasks.length) {
        group.appendChild(el("p", { class: "task-empty-note", text: taskTabEmptyText(activeFilter) }));
      } else {
        const tasksGrid = el("ul", { class: "tasks-grid" });
        for (const task of visibleTasks) {
          tasksGrid.appendChild(renderTaskCard(pid, snap, task));
        }
        group.appendChild(tasksGrid);
      }

      card.appendChild(group);
    }

    return card;
  }

  function renderTaskCard(pid, snap, task) {
    const can = task.canChange || {};
    const skipRevKey = "taskSkip:" + task.id + ":reviewer";
    const skipDevKey = "taskSkip:" + task.id + ":devops";
    const implModKey = "taskPick:" + task.id + ":implementer:model";
    const implEffKey = "taskPick:" + task.id + ":implementer:effort";
    const revModKey = "taskPick:" + task.id + ":reviewer:model";
    const revEffKey = "taskPick:" + task.id + ":reviewer:effort";

    const modified = [skipRevKey, skipDevKey, implModKey, implEffKey, revModKey, revEffKey].some((k) =>
      isFieldStagedFor(pid, k)
    );
    const working = isTaskWorking(task);
    const tone = taskVisualTone(task);
    const expandKey = pid + ":" + task.id;
    const expanded = modified || Boolean(app.expandedTasks[expandKey]);

    const stateBadgeCls =
      tone === "implementing"
        ? "badge-green"
        : tone === "reviewing"
        ? "badge-pink"
        : tone === "merging"
        ? "badge-cyan"
        : tone === "merged"
        ? "badge-green"
        : tone === "error"
        ? "badge-red"
        : tone === "asking"
        ? "badge-amber"
        : tone === "waiting"
        ? "badge-sky"
        : tone === "in-flight"
        ? "badge-accent"
        : "badge-neutral";

    const liveDotCls =
      tone === "reviewing" ? "dot-pink" : tone === "merging" ? "dot-cyan" : "dot-working";

    const stateBadge = el("span", { class: "badge " + stateBadgeCls }, [
      working ? el("span", { class: "dot " + liveDotCls + " dot-pulse", "aria-hidden": "true" }) : null,
      el("span", { text: taskStateLabel(task.state) }),
    ]);

    const kindBadge =
      task.kind === "docs"
        ? el("span", { class: "badge badge-accent", text: t("tasks.kindDocs") })
        : task.kind === "pipeline"
        ? el("span", { class: "badge badge-accent", text: t("tasks.kindPipeline") })
        : null;

    const prBadge =
      task.pr !== null && task.pr !== undefined
        ? el("span", { class: "task-pr-pill" }, bdiLtr("#" + task.pr))
        : null;

    const planChip = task.plan ? el("span", { class: "task-plan-chip", title: task.plan }, bdiAuto(task.plan)) : null;

    const skipRevVal = Boolean(effectiveFieldValue(pid, skipRevKey));
    const skipDevVal = Boolean(effectiveFieldValue(pid, skipDevKey));
    const hasCustomModel =
      effectiveFieldValue(pid, implModKey) !== "default" ||
      effectiveFieldValue(pid, implEffKey) !== "default" ||
      effectiveFieldValue(pid, revModKey) !== "default" ||
      effectiveFieldValue(pid, revEffKey) !== "default";

    const toggleFocusId = pid + ":toggle:" + task.id;
    const toggleBtn = el("button", {
      type: "button",
      class: "btn btn-sm btn-ghost",
      "aria-expanded": expanded ? "true" : "false",
      "data-focus-id": toggleFocusId,
      text: expanded ? t("tasks.hideSettings") : t("tasks.customize"),
      onclick: () => {
        app.expandedTasks[expandKey] = !expanded;
        render(toggleFocusId);
      },
    });

    const head = el("div", { class: "task-head" }, [
      el("div", { class: "task-title-block" }, [
        el("div", { class: "task-title-row" }, [
          el("span", { class: "task-name" }, bdiAuto(task.name)),
          stateBadge,
          modified ? el("span", { class: "badge badge-pending", text: t("field.modified") }) : null,
        ]),
        el("div", { class: "task-meta-row" }, [
          planChip,
          prBadge,
          kindBadge,
          !expanded && hasCustomModel ? el("span", { class: "task-meta-pill", text: t("tasks.customModel") }) : null,
          !expanded && skipRevVal ? el("span", { class: "task-meta-pill", text: t("tasks.skippedReviewer") }) : null,
          !expanded && skipDevVal ? el("span", { class: "task-meta-pill", text: t("tasks.skippedDevops") }) : null,
        ]),
      ]),
      toggleBtn,
    ]);

    // Live worker activity strip
    let workerBanner = null;
    if (working) {
      if (task.worker) {
        const modelText = task.worker.effort
          ? task.worker.model + " (" + task.worker.effort + ")"
          : task.worker.model;
        workerBanner = el("div", { class: "working-strip is-" + tone }, [
          el("span", { class: "dot " + liveDotCls + " dot-pulse", "aria-hidden": "true" }),
          el("span", { class: "working-label", text: t("tasks.workerRunning") }),
          el("span", { class: "working-sep", "aria-hidden": "true", text: "·" }),
          el("span", { class: "working-role", text: roleLabel(task.worker.role) }),
          el("span", { class: "working-sep", "aria-hidden": "true", text: "·" }),
          el("span", { class: "working-model" }, bdiLtr(modelText)),
        ]);
      } else {
        workerBanner = el("div", { class: "working-strip is-" + tone }, [
          el("span", { class: "dot " + liveDotCls + " dot-pulse", "aria-hidden": "true" }),
          el("span", { class: "working-label", text: t("tasks.workerRunningFallback") }),
          el("span", { class: "working-sep", "aria-hidden": "true", text: "·" }),
          el("span", { class: "working-role", text: roleLabel(inferredWorkerRole(task)) }),
        ]);
      }
    }

    // Waiting dependencies line
    let waitingLine = null;
    const deps = Array.isArray(task.waitingOn) ? task.waitingOn : [];
    if (isTaskQueued(task) && deps.length > 0) {
      const shownDeps = deps.slice(0, 2);
      const extra = deps.length - shownDeps.length;
      const depsFrag = document.createDocumentFragment();
      shownDeps.forEach((name, idx) => {
        if (idx > 0) depsFrag.appendChild(document.createTextNode(", "));
        depsFrag.appendChild(bdiAuto(name));
      });
      if (extra > 0) {
        depsFrag.appendChild(document.createTextNode(" "));
        depsFrag.appendChild(el("span", { class: "task-deps-more", text: t("tasks.moreDeps", { n: extra }) }));
      }
      waitingLine = el(
        "p",
        { class: "dep-hint", title: deps.join(", ") },
        tn("tasks.waitingOn", { deps: depsFrag })
      );
    }

    // Collapsible customization drawer
    let drawer = null;
    if (expanded) {
      const skipsRow = el("div", { class: "task-skips" });
      for (const s of [
        { key: skipRevKey, label: t("tasks.skipReviewer"), allowed: Boolean(can.skipReviewer), reasonKey: "skipReviewer" },
        { key: skipDevKey, label: t("tasks.skipDevops"), allowed: Boolean(can.skipDevops), reasonKey: "skipDevops" },
      ]) {
        const checked = Boolean(effectiveFieldValue(pid, s.key));
        skipsRow.appendChild(
          el("div", { class: "task-skip-item" }, [
            el("label", { class: "checkbox-row" + (!s.allowed ? " is-disabled" : "") }, [
              el("input", {
                type: "checkbox",
                checked,
                disabled: !s.allowed,
                "data-focus-id": pid + ":" + s.key,
                onchange: (e) => {
                  setProjectField(pid, s.key, Boolean(e.target.checked));
                  render(pid + ":" + s.key);
                },
              }),
              el("span", { text: s.label }),
            ]),
            !s.allowed ? el("span", { class: "lock-reason", text: lockedReasonForTask(task, s.reasonKey) }) : null,
          ])
        );
      }

      const picksGrid = el("div", { class: "task-picks-grid" }, [
        renderTaskRolePick(pid, snap, task, "implementer", Boolean(can.implementer)),
        renderTaskRolePick(pid, snap, task, "reviewer", Boolean(can.reviewer)),
      ]);

      drawer = el("div", { class: "customize-drawer" }, [skipsRow, picksGrid]);
    }

    return el(
      "li",
      { class: "task-card tone-" + tone + (working ? " is-working" : "") + (modified ? " is-modified" : "") },
      [head, workerBanner, waitingLine, drawer]
    );
  }

  function renderTaskRolePick(pid, snap, task, role, allowed) {
    const mk = "taskPick:" + task.id + ":" + role + ":model";
    const ek = "taskPick:" + task.id + ":" + role + ":effort";
    const isMod = isFieldStagedFor(pid, mk) || isFieldStagedFor(pid, ek);
    const info = effectiveTaskRoleDisplay(snap, pid, task, role);

    const box = el("div", { class: "task-pick-box" + (isMod ? " is-modified" : "") });
    box.appendChild(
      el("div", { class: "task-pick-head" }, [
        el("span", { class: "field-label-strong", text: roleLabel(role) }),
        !allowed ? el("span", { class: "lock-reason", text: lockedReasonForTask(task, role) }) : null,
      ])
    );

    // Model display
    const modelNode = info.isPair ? bdiLtr((info.modelValue || []).join(" / ")) : bdiLtr(info.modelValue);

    const modelCol = el("div", { class: "field-col" }, [
      el("div", { class: "field-label-row" }, [
        el("span", { class: "field-label", text: t("models.modelLabel") }),
        el("span", { class: "source-tag", text: t("source.from", { source: sourceLabel(info.modelSource) }) }),
      ]),
    ]);

    if (catalogKnown() && allowed) {
      modelCol.appendChild(
        el(
          "button",
          {
            type: "button",
            class: "picker-trigger",
            "data-focus-id": pid + ":" + mk,
            "aria-label": task.name + " — " + roleLabel(role) + " — " + t("models.modelLabel"),
            onclick: () =>
              openModelPicker({
                isTask: true,
                projectId: pid,
                taskId: task.id,
                role,
                targetLabel: task.name + " (" + roleLabel(role) + ")",
                mixed: false,
                currentModel: info.taskModel,
                focusId: pid + ":" + mk,
              }),
          },
          [
            el("span", { class: "picker-trigger-value" }, modelNode),
            el("span", { class: "picker-trigger-action", text: t("models.changeModel") }),
          ]
        )
      );
    } else {
      modelCol.appendChild(el("div", { class: "readonly-value" }, modelNode));
    }

    // Effort display
    const effId = "task-eff-" + pid + "-" + task.id + "-" + role;
    const effortCol = el("div", { class: "field-col" }, [
      el("div", { class: "field-label-row" }, [
        el("label", { class: "field-label", for: effId, text: t("models.effortLabel") }),
        el("span", { class: "source-tag", text: t("source.from", { source: sourceLabel(info.effortSource) }) }),
      ]),
    ]);

    if (!catalogKnown() || !allowed) {
      effortCol.appendChild(el("div", { class: "readonly-value" }, bdiLtr(info.effortValue)));
    } else {
      const effectiveModelId = typeof info.modelValue === "string" ? info.modelValue : null;
      const offered =
        effectiveModelId && info.modelSource !== "default" ? offeredEffortsFor(effectiveModelId, true) : STANDARD_EFFORTS.slice();
      if (offered && offered.length === 0) {
        effortCol.appendChild(el("div", { class: "readonly-value", text: t("models.noEffort") }));
      } else {
        const sel = el("select", {
          id: effId,
          class: "select",
          "data-focus-id": pid + ":" + ek,
          onchange: (e) => {
            setProjectField(pid, ek, e.target.value);
            render(pid + ":" + ek);
          },
        });
        const defLabel = info.taskEffort === "default" ? t("models.defaultWith", { value: info.effortValue }) : t("models.default");
        sel.appendChild(el("option", { value: "default", text: defLabel }));
        const list = offered || STANDARD_EFFORTS;
        for (const eff of list) {
          sel.appendChild(el("option", { value: eff, text: eff }));
        }
        if (info.taskEffort !== "default" && !list.includes(info.taskEffort)) {
          sel.appendChild(el("option", { value: info.taskEffort, text: info.taskEffort }));
        }
        sel.value = info.taskEffort;
        effortCol.appendChild(sel);

        if (effectiveModelId && offered && offered.length && !offered.includes(info.effortValue)) {
          effortCol.appendChild(el("span", { class: "field-warn", text: t("models.effortMismatch") }));
        }
      }
    }

    box.appendChild(el("div", { class: "task-pick-controls" }, [modelCol, effortCol]));
    return box;
  }

  // ---------- Read-only fixed details ----------
  function renderFixedBody(pids, isMulti) {
    const container = el("div", { class: "fixed-project-list" });
    for (const pid of pids) {
      const fixed = app.settingsById[pid].fixed || {};
      const block = el("div", { class: "project-task-group" });
      if (isMulti) {
        block.appendChild(el("h3", { class: "project-group-heading" }, bdiAuto(projectName(pid))));
      }

      const reqChecks = fixed.requiredChecks || [];
      const reqNode = reqChecks.length
        ? formatPathsNode(reqChecks)
        : el("span", { class: "card-note", text: t("fixed.none") });

      const localChecks = fixed.checks || [];
      let localNode;
      if (localChecks.length) {
        const list = el("ul", { class: "fixed-checks" });
        for (const ck of localChecks) {
          const cmd = Array.isArray(ck.argv) ? ck.argv.join(" ") : "";
          const row = el("li", { class: "fixed-check-row" }, [
            el("strong", null, bdiAuto(ck.name || "")),
            cmd ? codeLtr(cmd) : null,
            ck.cwd && ck.cwd !== "." ? tn("fixed.cwd", { cwd: bdiLtr(ck.cwd) }) : null,
            ck.timeoutSeconds ? el("span", { class: "card-note", text: tp("fixed.seconds", ck.timeoutSeconds) }) : null,
          ]);
          list.appendChild(row);
        }
        localNode = list;
      } else if (fixed.noChecksReason) {
        localNode = tn("fixed.noChecksReason", { reason: bdiLtr(fixed.noChecksReason) });
      } else {
        localNode = el("span", { class: "card-note", text: t("fixed.none") });
      }

      block.appendChild(
        el("dl", { class: "fixed-grid" }, [
          el("div", { class: "fixed-item" }, [
            el("dt", { class: "fixed-key", text: t("fixed.repo") }),
            el("dd", { class: "fixed-val" }, bdiLtr(fixed.repo || "")),
          ]),
          el("div", { class: "fixed-item" }, [
            el("dt", { class: "fixed-key", text: t("fixed.branch") }),
            el("dd", { class: "fixed-val" }, bdiLtr(fixed.branch || "")),
          ]),
          el("div", { class: "fixed-item" }, [
            el("dt", { class: "fixed-key", text: t("fixed.requiredChecks") }),
            el("dd", { class: "fixed-val" }, reqNode),
          ]),
          el("div", { class: "fixed-item" }, [
            el("dt", { class: "fixed-key", text: t("fixed.localChecks") }),
            el("dd", { class: "fixed-val" }, localNode),
          ]),
        ])
      );
      container.appendChild(block);
    }
    return container;
  }

  function renderFixedSection(pids, isMulti) {
    const card = el("section", { class: "card", "aria-labelledby": "sec-fixed" });
    card.appendChild(
      el("div", { class: "card-head" }, [
        el("h2", { class: "card-title", id: "sec-fixed", text: t("section.fixed") }),
      ])
    );
    card.appendChild(renderFixedBody(pids, isMulti));
    return card;
  }

  // ---------- Save bar ----------
  function updateSaveBar() {
    const plan = buildApplyPlan();
    const bar = $("save-bar");
    const status = $("save-bar-status");
    const saveBtn = $("save-btn");
    const discardBtn = $("discard-btn");

    if (plan.totalChanges > 0) {
      bar.hidden = false;
      status.textContent = t("save.summary", {
        changes: tp("save.changesCount", plan.totalChanges),
        projects: tp("save.projectsCount", plan.projectCount),
      });
      status.classList.add("has-changes");
      saveBtn.disabled = app.busy;
      saveBtn.textContent = app.busy ? t("save.checking") : tp("save.buttonCount", plan.totalChanges);
      discardBtn.hidden = false;
      discardBtn.disabled = app.busy;
    } else {
      bar.hidden = true;
      status.textContent = t("save.idle");
      status.classList.remove("has-changes");
      saveBtn.disabled = true;
      saveBtn.textContent = t("save.button");
      discardBtn.hidden = true;
    }
  }

  // ---------- main render dispatcher ----------
  function render(restoreFocusId) {
    if (!app.strings) return;
    applyChrome();

    if (app.locked) {
      renderStandaloneMessage(
        t("msg.locked.title"),
        tn("msg.locked.body", { shortcut: bdiLtr(SHORTCUT_NAME), command: codeLtr(DASHBOARD_CMD) }),
        true
      );
      return;
    }

    if (app.networkError && !app.state) {
      renderStandaloneMessage(t("msg.error.title"), t("msg.error.body"), true);
      return;
    }

    if (!app.state) {
      $("save-bar").hidden = true;
      $("main").textContent = "";
      $("main").appendChild(el("div", { class: "loading-box", text: t("nav.loading") }));
      return;
    }

    // When T3 Code is not running, show only this message and nothing else of the app.
    if (!app.state.t3Running) {
      renderStandaloneMessage(t("msg.t3Stopped.title"), t("msg.t3Stopped.body"), true);
      return;
    }

    // When T3 runs and no project is bound.
    if (!app.state.projects || !app.state.projects.length) {
      renderStandaloneMessage(t("msg.noProjects.title"), t("msg.noProjects.body"), true);
      return;
    }

    if (app.route.view === "flow") {
      renderFlow();
    } else if (app.route.view === "home") {
      renderHome();
    } else {
      renderEditor();
    }

    if (restoreFocusId) {
      const target = document.querySelector('[data-focus-id="' + CSS.escape(restoreFocusId) + '"]');
      if (target && typeof target.focus === "function") target.focus();
    }
  }

  // ---------- loading & lifecycle ----------
  async function handleRouteChange() {
    resetFlow();
    const parsed = parseHash(window.location.hash || "#/");
    app.route = parsed;
    scheduleRefresh();
    app.currentHash = window.location.hash || "#/";
    app.multiMenuOpen = false;

    if (!app.state || app.locked || !app.state.t3Running) {
      render();
      return;
    }

    if (parsed.view === "multi" && !parsed.explicitIds) {
      const answering = (app.state.projects || []).filter((p) => p.answered).map((p) => p.id);
      app.route.ids = answering;
    }

    if (app.route.ids.length) {
      $("main").textContent = "";
      $("main").appendChild(el("div", { class: "loading-box", text: t("nav.loading") }));
      const locked = await fetchProjectSettings(app.route.ids);
      if (locked) {
        render();
        return;
      }
      if (!app.catalog) {
        await fetchCatalog();
      }
    }

    render();
  }

  async function loadAll() {
    resetFlow();
    app.locked = false;
    app.networkError = null;
    app.settingsById = {};
    app.projectErrors = {};
    app.lastResults = null;
    clearAllStaged();

    if (app.strings) {
      $("main").textContent = "";
      $("main").appendChild(el("div", { class: "loading-box", text: t("nav.loading") }));
    }

    try {
      const stateRes = await apiGet("/api/state");
      if (stateRes.locked) {
        render();
        return;
      }
      if (!stateRes.ok || !stateRes.data || !stateRes.data.ok) {
        app.networkError = (stateRes.data && stateRes.data.error) || "HTTP " + stateRes.status;
        render();
        return;
      }
      app.state = stateRes.data;
      app.loadedAt = new Date();

      if (parseHash(window.location.hash).view !== "flow" && app.state.t3Running && app.state.projects.length) {
        const catRes = await fetchCatalog();
        if (catRes.locked) {
          render();
          return;
        }
      }

      await handleRouteChange();
    } catch (e) {
      app.networkError = String(e);
      render();
    }
  }

  // ---------- quiet refresh ----------
  // Only one poll at a time. Flow leaves the picker in place, so it can refresh while the picker has focus.
  // The editors also wait for unsaved changes, dialogs, menus and focused fields.
  // Flow changes arrive pushed by the server; its slow poll catches what lives outside the database, such as local
  // check results.
  const REFRESH_MS = 10000;
  const FLOW_REFRESH_MS = 30000;
  const POLL_TIMEOUT_MS = 15000; // A poll that never answers would stop every later one.
  let refreshTimer;
  let refreshing = false;
  let refreshPending = false;

  function scheduleRefresh() {
    clearInterval(refreshTimer);
    if (!document.hidden) {
      refreshTimer = setInterval(quietRefresh, app.route.view === "flow" ? FLOW_REFRESH_MS : REFRESH_MS);
    }
    watchFlow();
  }

  // One open stream for the shown project while the page is visible. The server sends its build id when the stream
  // opens and again after each change to the project's database; the browser reconnects a dropped stream by itself.
  let flowEvents = null;
  function watchFlow() {
    const id = app.route.view === "flow" && !document.hidden && app.flow ? app.flow.id : null;
    if (flowEvents && flowEvents.id === id) return;
    if (flowEvents) flowEvents.source.close();
    flowEvents = null;
    if (!id) return;
    const source = new EventSource("/api/flow/events?project=" + encodeURIComponent(id));
    source.onmessage = (event) => {
      noteBuildId(event.data);
      return quietRefresh(true);
    };
    flowEvents = { id, source };
  }

  function quiet() {
    if (document.hidden || app.busy || app.locked || !app.state || !app.state.t3Running) return false;
    if (app.route.view === "flow") return Boolean(app.flow);
    if (hasUnsavedChanges() || app.pendingDryRun || app.multiMenuOpen || app.pickerContext) return false;
    if (document.querySelector("dialog[open]")) return false;
    const active = document.activeElement;
    return !(active && active.matches && active.matches("input, select, textarea"));
  }

  async function quietRefresh(immediate = false) {
    if (!quiet()) return;
    if (app.newBuild) {
      window.location.reload();
      return;
    }
    if (refreshing) {
      if (immediate) refreshPending = true;
      return;
    }
    refreshing = true;
    const route = app.route;
    try {
      if (route.view === "flow") {
        await refreshFlow(app.flow);
        return;
      }
      const stateRes = await apiGet("/api/state", AbortSignal.timeout(POLL_TIMEOUT_MS));
      if (stateRes.locked) {
        app.locked = true;
        render();
        return;
      }
      // A failed ask keeps what is shown; the next one tries again.
      if (!stateRes.ok || !stateRes.data || !stateRes.data.ok || !quiet() || route !== app.route) return;
      const ids = app.route.view === "home" ? [] : app.route.ids;
      if (ids.length && (await fetchProjectSettings(ids))) {
        app.locked = true;
        render();
        return;
      }
      if (route !== app.route) return;
      app.state = stateRes.data;
      app.networkError = null;
      app.loadedAt = new Date();
      if (!quiet()) return; // The new data shows with the user's next action.
      const focused = document.activeElement && document.activeElement.dataset && document.activeElement.dataset.focusId;
      const x = window.scrollX, y = window.scrollY;
      render(focused || undefined);
      window.scrollTo(x, y);
    } catch (e) {
      // Offline for a moment: keep the page as it is.
    } finally {
      refreshing = false;
      if (refreshPending) {
        refreshPending = false;
        quietRefresh(true);
      }
    }
  }

  function startQuietRefresh() {
    document.addEventListener("visibilitychange", () => {
      scheduleRefresh();
      if (!document.hidden) quietRefresh(true);
    });
  }

  function wireEvents() {
    $("lang-btn").addEventListener("click", () => {
      app.lang = app.lang === "ar" ? "en" : "ar";
      try {
        localStorage.setItem(LANG_KEY, app.lang);
      } catch (e) {}
      applyChrome();
      render();
      if ($("save-dialog").open) renderSaveDialog();
      if ($("model-dialog").open) renderModelPickerList();
    });

    $("theme-btn").addEventListener("click", () => {
      app.theme = app.theme === "dark" ? "light" : "dark";
      try {
        localStorage.setItem(THEME_KEY, app.theme);
      } catch (e) {}
      applyChrome();
    });

    $("reload-btn").addEventListener("click", () => {
      confirmIfDirty(() => loadAll());
    });

    $("brand-link").addEventListener("click", (e) => {
      e.preventDefault();
      confirmIfDirty(() => {
        clearAllStaged();
        app.lastResults = null;
        navigateTo("#/");
      });
    });

    $("nav-flow-btn").addEventListener("click", () => {
      if (app.route.view === "flow") return;
      confirmIfDirty(() => {
        clearAllStaged();
        app.lastResults = null;
        navigateTo("#/");
      });
    });

    $("nav-projects-btn").addEventListener("click", () => {
      if (app.route.view === "home") return;
      confirmIfDirty(() => {
        clearAllStaged();
        app.lastResults = null;
        navigateTo("#/list");
      });
    });

    $("nav-multi-btn").addEventListener("click", () => {
      if (app.route.view === "multi") return;
      const projects = (app.state && app.state.projects) || [];
      const answeringIds = projects.filter((p) => p.answered).map((p) => p.id);
      confirmIfDirty(() => {
        clearAllStaged();
        app.lastResults = null;
        navigateTo(multiHashFor(answeringIds));
      });
    });

    $("save-btn").addEventListener("click", () => startSavePreview());
    $("discard-btn").addEventListener("click", () => {
      clearAllStaged();
      render();
    });

    $("save-cancel-btn").addEventListener("click", () => {
      $("save-dialog").close();
      app.pendingDryRun = null;
    });
    $("save-confirm-btn").addEventListener("click", () => confirmSave());

    $("model-search").addEventListener("input", () => renderModelPickerList());
    $("model-close-btn").addEventListener("click", () => $("model-dialog").close());
    // However it was closed (the page already shows the choice): the focus goes back to where it was opened.
    $("model-dialog").addEventListener("close", () => {
      if ($("model-dialog").open) return; // The event comes a frame later; the dialog may be open again by then.
      const ctx = app.pickerContext;
      app.pickerContext = null;
      const opener = ctx && document.querySelector(`[data-focus-id="${CSS.escape(ctx.focusId)}"]`);
      if (opener) opener.focus();
    });

    $("leave-stay-btn").addEventListener("click", () => {
      $("leave-dialog").close();
      app.pendingLeaveAction = null;
    });
    $("leave-discard-btn").addEventListener("click", () => {
      const action = app.pendingLeaveAction;
      app.pendingLeaveAction = null;
      $("leave-dialog").close();
      clearAllStaged();
      if (action) action();
    });

    document.querySelectorAll("[data-close-dialog]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const dlg = btn.closest("dialog");
        if (dlg) dlg.close();
      });
    });

    window.addEventListener("hashchange", () => {
      if (app.suppressHashPrompt) return;
      const targetHash = window.location.hash || "#/";
      if (targetHash === app.currentHash) return;
      if (hasUnsavedChanges()) {
        app.suppressHashPrompt = true;
        window.location.hash = app.currentHash;
        app.suppressHashPrompt = false;
        confirmIfDirty(() => {
          clearAllStaged();
          app.lastResults = null;
          navigateTo(targetHash);
        });
        return;
      }
      app.lastResults = null;
      handleRouteChange();
    });

    window.addEventListener("beforeunload", (e) => {
      if (hasUnsavedChanges()) {
        e.preventDefault();
      }
    });
  }

  async function init() {
    try {
      app.flowProject = localStorage.getItem(FLOW_KEY);
    } catch (e) {}
    wireEvents();
    try {
      const resp = await fetch("strings.json", { cache: "no-store" });
      app.strings = await resp.json();
    } catch (e) {
      app.strings = { en: {}, ar: {} };
    }
    applyChrome();
    await loadAll();
    startQuietRefresh();
  }

  init();
})();
