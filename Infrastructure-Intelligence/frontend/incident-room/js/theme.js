// Light / dark theme with a persisted preference. Storage can be blocked or throw (private windows): every access is guarded.
const KEY = "ii.theme";
const mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

export function getPreference() {
  try { return localStorage.getItem(KEY) || "system"; } catch (e) { return "system"; }
}
export function effective(pref = getPreference()) {
  return pref === "dark" || (pref === "system" && mq && mq.matches) ? "dark" : "light";
}
export function apply(pref = getPreference()) {
  document.documentElement.setAttribute("data-theme", effective(pref));
  const b = document.getElementById("theme-toggle");
  if (b) {
    const dark = effective(pref) === "dark";
    b.textContent = dark ? "☀" : "☾";                       // sun when dark (switch to light), moon when light
    b.setAttribute("aria-pressed", String(dark));
    b.setAttribute("title", dark ? "Switch to light theme" : "Switch to dark theme");
  }
}
export function setPreference(pref) {
  try { localStorage.setItem(KEY, pref); } catch (e) { /* not persisted; still applied for this page */ }
  apply(pref);
}
export function toggle() { setPreference(effective() === "dark" ? "light" : "dark"); }
export function init() {
  apply();
  const b = document.getElementById("theme-toggle");
  if (b) b.addEventListener("click", toggle);
  if (mq && mq.addEventListener) mq.addEventListener("change", () => { if (getPreference() === "system") apply(); });
}
