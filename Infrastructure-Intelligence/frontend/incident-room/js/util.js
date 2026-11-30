// Tiny DOM helpers. EVERYTHING dynamic goes through textContent / setAttribute - never HTML strings - so incident text can never inject markup.
export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (k === "text") el.textContent = v;
    else el.setAttribute(k, v === true ? "" : String(v));
  }
  append(el, kids);
  return el;
}
export function append(el, kids) {
  for (const k of kids.flat(Infinity)) {
    if (k === null || k === undefined || k === false) continue;
    el.append(k.nodeType ? k : document.createTextNode(String(k)));
  }
  return el;
}
export const clear = (el) => { while (el.firstChild) el.removeChild(el.firstChild); return el; };
export const uuid = () => (crypto.randomUUID ? crypto.randomUUID() : "k-" + Date.now().toString(36) + Math.random().toString(36).slice(2, 12));

export function fmtTime(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  return isNaN(d) ? String(iso) : d.toISOString().replace("T", " ").replace(/\.\d+Z$/, "Z").replace(/:\d\dZ$/, "Z");
}
export function fmtSeconds(totalSeconds) {
  const s = Math.abs(Math.floor(totalSeconds));
  const hh = Math.floor(s / 3600), mm = Math.floor((s % 3600) / 60), ss = s % 60;
  const p = (n) => String(n).padStart(2, "0");
  return (hh ? p(hh) + ":" : "") + p(mm) + ":" + p(ss);
}
export const pct = (x) => (x === null || x === undefined ? "-" : Math.round(x * 100) + "%");
export const num = (x, d = 2) => (x === null || x === undefined ? "-" : Number(x).toFixed(d));
export const short = (id) => String(id || "").slice(0, 8);
export const pretty = (o) => JSON.stringify(o, null, 2);

export function pill(text, cls) { return h("span", { class: "pill " + (cls || "") }, text); }
export function priorityPill(p) { return h("span", { class: "pill " + p, title: "Priority " + p }, h("span", { class: "sev " + p, "aria-hidden": "true" }), p); }
export function empty(text) { return h("div", { class: "empty" }, text); }
export function card(title, count, ...kids) {
  return h("section", { class: "card" }, h("h2", {}, title, count !== undefined && count !== null ? h("span", { class: "count" }, "(" + count + ")") : null), ...kids);
}
