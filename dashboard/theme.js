// Apply the saved or preferred theme and language direction before first paint, without an inline script.
(function () {
  var root = document.documentElement;
  var theme = null;
  var lang = null;
  try {
    theme = localStorage.getItem("t3wf-dashboard-theme");
    lang = localStorage.getItem("t3wf-dashboard-lang");
  } catch (e) {}

  if (theme !== "light" && theme !== "dark") {
    theme = window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  }
  root.dataset.theme = theme;

  if (lang !== "ar" && lang !== "en") {
    var langs = navigator.languages && navigator.languages.length ? navigator.languages : [navigator.language || "en"];
    lang = String(langs[0] || "en").toLowerCase().startsWith("ar") ? "ar" : "en";
  }
  root.lang = lang;
  root.dir = lang === "ar" ? "rtl" : "ltr";

  var meta = document.querySelector('meta[name="theme-color"]');
  if (meta) {
    meta.setAttribute("content", theme === "dark" ? "#000000" : "#fcfcfc");
  }
})();
