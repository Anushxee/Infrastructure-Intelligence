// Runs synchronously in <head> (external file: the CSP forbids inline scripts) so the saved theme is applied BEFORE first paint.
(function () {
  var pref = null;
  try { pref = localStorage.getItem("ii.theme"); } catch (e) { /* storage blocked: fall through */ }
  var dark = pref === "dark" || ((pref === null || pref === "system") && window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
})();
