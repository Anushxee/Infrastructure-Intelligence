import * as theme from "../theme.js";
import { api, getToken, setToken } from "../api.js";
import { h, card } from "../util.js";
import { toast } from "../ui.js";

export default async function view(main) {
  const token = h("input", { id: "tok", type: "password", autocomplete: "off", value: getToken(), "aria-describedby": "tok-help" });
  const remember = h("input", { id: "rem", type: "checkbox" });
  const radios = ["system", "light", "dark"].map((v) => h("label", { class: "row", for: "th-" + v },
    h("input", { type: "radio", name: "theme", id: "th-" + v, value: v, checked: theme.getPreference() === v, onchange: () => theme.setPreference(v) }), v[0].toUpperCase() + v.slice(1)));
  main.append(h("h1", {}, "Settings"), h("div", { class: "grid cols-2", id: "settings-grid" },
    card("Appearance", null, h("p", { class: "muted small" }, "Your choice is saved in this browser. Dark mode uses charcoal surfaces, not black."), ...radios),
    card("API access", null,
      h("div", { class: "field" }, h("label", { for: "tok" }, "Bearer token"), token,
        h("div", { id: "tok-help", class: "muted small" }, "Kept in this tab's session by default. Your role (viewer / responder / admin) is decided by the server from this token.")),
      h("div", { class: "field row" }, remember, h("label", { for: "rem", class: "" }, "Remember on this device")),
      h("div", { class: "row" },
        h("button", { class: "btn primary", type: "button", onclick: () => { setToken(token.value.trim(), remember.checked); toast("Token saved"); } }, "Save token"),
        h("button", { class: "btn", type: "button", onclick: async () => {
          try { await api.list({ limit: 1 }); toast("Token accepted by the API"); } catch (e) { toast(`${e.code}: ${e.message}`, "error"); }
        } }, "Test connection"),
        h("button", { class: "btn danger", type: "button", onclick: () => { setToken("", false); token.value = ""; toast("Token cleared"); } }, "Clear")))));
}
