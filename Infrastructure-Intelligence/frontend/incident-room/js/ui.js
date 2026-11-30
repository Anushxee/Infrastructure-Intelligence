import { h, clear } from "./util.js";

export function toast(message, kind) {
  const root = document.getElementById("toasts");
  const t = h("div", { class: "toast " + (kind || "") }, message);
  root.append(t);
  setTimeout(() => t.remove(), kind === "error" ? 8000 : 4000);
}
/** Accessible modal: focus is moved in, Escape closes, focus returns to the opener. Resolves with the form values or null. */
export function modal(title, fields, submitLabel = "Confirm", note) {
  return new Promise((resolve) => {
    const opener = document.activeElement;
    const root = document.getElementById("modal-root");
    const inputs = {};
    const form = h("form", { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": title },
      h("h2", {}, title), note ? h("p", { class: "muted small" }, note) : null,
      ...fields.map((f) => {
        const id = "m-" + f.name;
        const input = f.type === "textarea" ? h("textarea", { id, name: f.name, required: f.required, maxlength: f.max || 500 })
          : h("input", { id, name: f.name, required: f.required, maxlength: f.max || 300, autocomplete: "off" });
        inputs[f.name] = input;
        return h("div", { class: "field" }, h("label", { for: id }, f.label + (f.required ? " *" : "")), input);
      }),
      h("div", { class: "actions" },
        h("button", { class: "btn", type: "button", id: "m-cancel" }, "Cancel"),
        h("button", { class: "btn primary", type: "submit" }, submitLabel)));
    const back = h("div", { class: "modal-back" }, form);
    const close = (v) => { back.remove(); document.removeEventListener("keydown", onKey); if (opener && opener.focus) opener.focus(); resolve(v); };
    const onKey = (e) => { if (e.key === "Escape") close(null); };
    form.addEventListener("submit", (e) => { e.preventDefault(); close(Object.fromEntries(Object.entries(inputs).map(([k, i]) => [k, i.value.trim()]))); });
    form.querySelector("#m-cancel").addEventListener("click", () => close(null));
    back.addEventListener("mousedown", (e) => { if (e.target === back) close(null); });
    document.addEventListener("keydown", onKey);
    clear(root); root.append(back);
    (Object.values(inputs)[0] || form.querySelector("button")).focus();
  });
}
