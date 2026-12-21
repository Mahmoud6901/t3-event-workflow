// Loaded only in a temporary copy of the dashboard by test_dashboard_pages.py.
(async function () {
  "use strict";
  const find = (selector) => document.querySelector(selector);
  function check(condition, message) {
    if (!condition) throw new Error(message);
  }
  async function until(ready, message) {
    for (let i = 0; i < 200; i++) {
      if (ready()) return;
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    throw new Error(message);
  }
  const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const projectKey = "t3wf-dashboard-project";
  localStorage.setItem(projectKey, "proj-shop");
  document.documentElement.lang = "en";
  document.documentElement.dataset.theme = "dark";

  // Drive the real interval callback without depending on wall-clock timing.
  let poll, period;
  window.setInterval = (callback, ms) => {
    poll = callback;
    period = ms;
    return 1;
  };
  window.clearInterval = () => { poll = null; };
  function hide(hidden) {
    Object.defineProperty(document, "hidden", { configurable: true, value: hidden });
    document.dispatchEvent(new Event("visibilitychange"));
  }
  function choose(id) {
    const select = find("#flow-project");
    select.value = id;
    select.dispatchEvent(new Event("change"));
  }
  // The server's change events, sent by the test as a write to the project's database would.
  const streams = [];
  window.EventSource = class {
    constructor(url) {
      this.url = url;
      streams.push(this);
    }
    close() {
      this.closed = true;
    }
  };
  const open = () => streams.filter((stream) => !stream.closed);
  function push() {
    check(open().length === 1, "One open stream");
    return open()[0].onmessage({ data: "" });
  }
  const request = window.fetch;
  const calls = [];
  let snapshot, hold, saving, single = false;
  window.fetch = async (path, options) => {
    check(!options.method || options.method === "GET" || (path === "/api/apply" && JSON.parse(options.body).dryRun),
      "Flow must be read-only");
    if (path === "/api/apply") saving = JSON.parse(options.body).requests;
    if (path.startsWith("/api/flow?")) {
      calls.push(path);
      if (hold) return hold;
      if (snapshot) return Response.json(snapshot);
    }
    const response = await request(path, options);
    if (single && path === "/api/state") {
      const state = await response.json();
      return Response.json({ ...state, projects: state.projects.slice(0, 1) });
    }
    return response;
  };

  await until(() => find(".flow-stages"), "Initial load");
  const body = () => find("#flow-content").textContent;
  check(period === 30000 && calls.join() === "/api/flow?project=proj-shop", "Only poll the remembered project");
  check(open().length === 1 && open()[0].url === "/api/flow/events?project=proj-shop", "Listen to the remembered project");
  check(body().includes("Add cart discount") && !body().includes("M30"), "Shop isolation");
  check(find(".has-alert") && !find(".flow-ring") && body().includes("No lessons"), "Blocked and empty states");
  check(!find(".flow-move") && !find(".is-changed"), "First paint is still");
  choose("proj-app");
  check(!body() && localStorage.getItem(projectKey) === "proj-app", "Reset and remember only the id");
  await until(() => find(".flow-ring"), "App load");
  check(open().length === 1 && open()[0].url === "/api/flow/events?project=proj-app", "Listen to the chosen project only");
  check(body().includes("M30") && !body().includes("Add cart discount"), "App isolation");
  check(!find(".flow-move") && !find(".is-changed"), "Switch is still");
  check(document.querySelectorAll(".flow-chart rect").length === 30 && find('.flow-chart rect[height="0"]'), "Sparse chart");
  const ring = find(".flow-ring.is-active");
  check(getComputedStyle(ring).animationName === (reduced ? "none" : "flowRotate"), "Worker motion");
  check(getComputedStyle(find(".flow-ring:not(.is-active)")).animationName === "none", "Idle worker");
  find("#flow-gate summary").click();
  const link = find("#flow-gate a");
  check(find("#flow-gate").open && document.querySelectorAll("#flow-gate a").length === 1, "Only linked requests");
  check(link.host === "github.com" && link.rel === "noopener noreferrer" && link.target === "_blank", "Safe link");
  link.focus();
  const idle = calls.length;
  await push();
  check(calls.length === idle + 1, "An event loads the board");
  check(ring.isConnected && document.activeElement === link, "An unchanged board preserves focus and rings");

  const left = () => find(".flow-stages section").getBoundingClientRect().left;
  const background = () => getComputedStyle(find(".flow-stages")).backgroundColor;
  const dark = background();
  check(left() < 100 && document.documentElement.dir === "ltr", "English order");
  find("#theme-btn").click();
  check(background() !== dark && document.documentElement.dataset.theme === "light", "Light theme");
  find("#theme-btn").click();
  check(background() === dark, "Dark theme");
  find("#lang-btn").click();
  check(document.documentElement.dir === "rtl" && left() > innerWidth / 2, "Arabic order");
  check(find("#flow-gate").textContent.includes("طلبان"), "Arabic dual");
  find("#lang-btn").click();

  const before = calls.length;
  const tick = poll;
  hide(true);
  await tick();
  check(!poll && !open().length && calls.length === before, "Hidden tab neither polls nor listens");
  snapshot = await (await request("/api/flow?project=proj-app")).json();
  const task = snapshot.queue.shift();
  snapshot.running.push({ ...task, step: "docs", model: "sample" });
  snapshot.alerts.push({ ...task, kind: "ci" });
  snapshot.shipped.total++;
  snapshot.lessons.latest.push("<img src=x>");
  hide(false);
  await until(() => find(".is-new-alert"), "Refresh on show");
  check(calls.length === before + 1 && !find(".flow-lessons img"), "Exactly one read, safe text");
  check(open().length === 1, "Listen again once shown");
  check(!!find(".flow-move") === !reduced, "Travel follows motion preference");
  check(find("#flow-total.is-changed") && (!reduced || find(".flow-task.is-changed")), "Counter and static highlight");

  snapshot.waitingOnUser.push({ ...snapshot.running.pop(), kind: "pr", link: null });
  snapshot.alerts.pop();
  await push();
  check(find(".flow-diamond").textContent === "3" && !find(".is-new-alert"), "Gate arrival, no repeated alert");
  check(find(reduced ? ".flow-diamond.is-changed" : ".flow-move"), "Gate feedback");
  snapshot.waitingOnUser.pop();
  snapshot.shipped.total++;
  await poll();
  check(find("#flow-total.is-changed") && find(".flow-diamond").textContent === "2", "Gate to shipped");
  check(reduced ? !find(".flow-move") : find(".flow-move").textContent === task.id, "Merged box");

  let release;
  hold = new Promise((resolve) => { release = resolve; });
  const pending = calls.length;
  const slow = poll();
  await until(() => calls.length === pending + 1, "Slow read starts");
  await poll();
  check(calls.length === pending + 1, "No overlapping polls");
  choose("proj-shop");
  check(!body() && !find(".flow-move"), "Discard in-flight movement");
  hold = snapshot = null;
  release(Response.json({ ok: true, projectId: "proj-app" }));
  await slow;
  await until(() => find(".flow-stages"), "New selection after slow response");
  check(body().includes("Add cart discount") && !find("#flow-gate").open, "No stale data or open gate");

  choose("proj-docs-site");
  await until(() => find("#flow-message").textContent.includes("Couldn’t refresh"), "Unavailable project");
  check(!body() && !find("#flow-project").disabled, "A failed project leaves the picker usable");
  single = true;
  find("#reload-btn").click();
  await until(() => find(".flow-ring"), "Single remaining project");
  check(find("#flow-project").options.length === 1 && find("#flow-project").value === "proj-app", "Auto-select");
  find("#nav-projects-btn").click();
  check(find(".projects-grid") && period === 10000, "Project list and settings refresh");
  find(".project-card a").click();
  await until(() => find(".summary-grid"), "Single editor");

  // The implementer takes as many models as the user likes; the dialog stays open until it is closed.
  const trigger = () => find('[data-focus-id="roleModel:implementer"]');
  const option = (model) => find(`#model-dialog [data-model="${model}"]`);
  const shown = () => trigger().textContent;
  await until(trigger, "Implementer model");
  check(document.querySelectorAll(".pair-item").length === 2, "The shipped pair");
  trigger().click();
  await until(() => option("gpt-6.2-sol"), "Model list");
  for (const model of ["gpt-6.2-astra", "claude-opus-5-5", "gpt-6.2-sol"]) option(model).click();
  check(find("#model-dialog").open && document.querySelectorAll('#model-dialog [aria-pressed="true"]').length === 3, "Three picked");
  option("claude-opus-5-5").click();
  option("claude-sonnet-5-5").click();
  find("#model-dialog [data-close-dialog]").click();
  check(shown().includes("gpt-6.2-astra / gpt-6.2-sol / claude-sonnet-5-5"), "Chosen models show");
  check(document.querySelectorAll(".pair-item").length === 3, "One effort each");
  const effort = find('[data-focus-id="pairEffort:gpt-6.2-sol"]');
  effort.value = "medium";
  effort.dispatchEvent(new Event("change"));
  find("#save-btn").click();
  await until(() => saving && find("#save-dialog").open, "Review changes");
  check(JSON.stringify(saving[0].changes) === JSON.stringify([{ op: "pick", role: "implementer",
    models: ["gpt-6.2-astra", "gpt-6.2-sol", "claude-sonnet-5-5"], efforts: { "gpt-6.2-sol": "medium" } }]), "One pick with its models");
  check(!find("#save-dialog").textContent.includes("cannot"), "Not refused");
  find("#save-cancel-btn").click();
  trigger().click();
  await until(() => option("gpt-6.2-sol"), "Model list again");
  option("gpt-6.2-sol").click();
  option("claude-sonnet-5-5").click();
  find("#model-close-btn").click();
  check(!find(".pair-item") && shown().includes("gpt-6.2-astra"), "One model is a plain choice");
  trigger().click();
  await until(() => option("gpt-6.2-astra"), "Model list for the default");
  option("gpt-6.2-astra").click();
  find("#model-close-btn").click();
  check(document.querySelectorAll(".pair-item").length === 2, "None chosen is the default pair");
  find(".breadcrumb").click();
  check(find(".projects-grid"), "Projects breadcrumb");
  find("#nav-multi-btn").click();
  await until(() => find(".multi-picker"), "Multi editor");
  find("#nav-flow-btn").click();
  await until(() => find(".flow-stages"), "Return to Flow");
  document.title = "Flow passed " + (reduced ? "reduced" : "normal");
})().catch((error) => { document.title = "Failed " + error.message; });
