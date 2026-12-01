"use strict";
(() => {
  const { api, el, show, say, row, told, button } = Hub;
  const MODES = ["off", "read", "ask", "full"];
  const WORDS = { off: "Off", read: "Read", ask: "Ask", full: "Full" };
  const APP = /^[A-Za-z][A-Za-z0-9_]{0,60}(\.[A-Za-z0-9_]{1,60}){1,8}$/;

  // Off · Read · Ask · Full, as the other pages' switches.
  const seg = (label, value, fn) => {
    const box = el("div", { class: "seg", role: "radiogroup", "aria-label": label });
    const set = (m) => { for (const b of box.children) { b.setAttribute("aria-checked", String(b.dataset.m === m)); b.tabIndex = b.dataset.m === m ? 0 : -1; } };
    for (const m of MODES) {
      const b = el("button", { type: "button", role: "radio", "data-m": m }, WORDS[m]);
      b.addEventListener("click", async () => {
        if (b.dataset.m === value) return;
        set(m);
        try { await fn(m); } catch (e) { set(value); say(e.message, true); }
      });
      b.addEventListener("keydown", (e) => {
        const next = { ArrowRight: b.nextElementSibling, ArrowLeft: b.previousElementSibling }[e.key];
        if (next) { e.preventDefault(); next.focus(); next.click(); }
      });
      box.append(b);
    }
    set(value);
    return box;
  };

  const load = () => show(async (out) => {
    const p = await api("GET", "api/phone");
    out.replaceChildren();
    if (!p.configured) {
      out.append(el("p", { class: "empty" }, "Ampi's phone isn't set up on this box ([device] in config.toml; docs/DEVICE.md)."));
      return;
    }
    const waiting = p.waiting || {};
    const change = async (app, old, now) => {
      const r = await api("POST", "api/phoneset", { changes: { [app]: [old, now] } });
      told(r, "Saved.");
      await load();
    };
    const wait = (app) => (waiting[app] ? `waiting for your Approve in Telegram: ${WORDS[waiting[app]]}` : "");

    out.append(el("p", { class: "note" }, "Off: Ampi neither sees nor touches the app. Read: she may read its screens. "
      + "Ask: each change asks you. Full: changes without asking in your own chat (watchers only as you approved them)."));

    out.append(el("h2", {}, "Apps without a setting of their own"), el("div", { class: "panel" },
      row("Every other app", wait("*") || "a new app starts here", seg("Mode for every other app", p.default, (m) => change("*", p.default, m)))));

    const panel = el("div", { class: "panel" });
    if (!p.known) panel.append(el("p", { class: "note" }, "Only apps with a setting are listed. Ask Ampi for “device apps” to list every app on her phone here."));
    for (const a of p.apps) {
      const notes = [a.label && a.label !== a.app ? a.app : "", a.system ? "system app" : "", a.from === "box" ? "set on the box" : "",
        a.explicit ? "" : "as every other app", a.note, wait(a.app)].filter(Boolean).join(" · ");
      panel.append(row(a.label || a.app, notes, a.never
        ? el("span", { class: "tag off" }, "never used: it acts on its own later")
        : seg(`Mode for ${a.label || a.app}`, a.mode, (m) => change(a.app, a.mode, m))));
    }
    if (!p.apps.length) panel.append(el("p", { class: "empty" }, "No app has a setting yet."));
    out.append(el("h2", {}, "Apps"), panel);

    const input = el("input", { type: "text", placeholder: "com.example.app", "aria-label": "Package name", autocomplete: "off", spellcheck: "false" });
    const pick = el("select", { "aria-label": "Mode" }, ...MODES.map((m) => el("option", { value: m }, WORDS[m])));
    pick.value = "ask";
    const set = button("Set", async () => {
      const app = input.value.trim();
      if (!APP.test(app)) { say("A package name, like com.wolt.android.", true); return; }
      const now = (p.apps.find((x) => x.app === app) || {}).mode || p.default;
      if (now === pick.value) { say(`${app} is already ${WORDS[now]}.`); return; }
      await change(app, now, pick.value);
    });
    out.append(el("h2", {}, "Another app"), el("div", { class: "panel" }, el("div", { class: "row2 wrap" }, input, pick, set)));

    out.append(el("h2", {}, "Set on the box only"), el("div", { class: "panel" },
      row("Your fingerprint for approvals", "approvals also need it on your own phone (the Ampi app)", el("span", { class: p.confirm_on_phone ? "tag" : "tag off" }, p.confirm_on_phone ? "On" : "Off")),
      row("Ampi's own chat in Telegram", "never touched on her phone; recognised by these names", el("span", {}, (p.guard || []).join(", ") || "not set"))),
    el("p", { class: "note" }, "These two are in [device] of /home/ampitools/config.toml, which only root can change, so nothing here or in Telegram can loosen them."));
  });
  load();
})();
