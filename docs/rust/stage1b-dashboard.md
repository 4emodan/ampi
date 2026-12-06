# Stage 1b: the dashboard in Rust (pilot design, draft 2, 2026-12-07)

**Draft 2 applies skeptic review 1; §11 at the end overrides earlier sections.**

Plan: `Trends-watch/docs/plan-ampi-rust.md` stage 1b and §4b (draft 6, 3e34778). Owner's design:
the "Ampi Dashboard" canvas (artboards Main = Pulse, Flows, Adapters, Setup), owner's rules in
memory: no permanent help text, a "?" tour, light and dark, mobile-friendly, strict but playful,
roles later (D-RW-11).

## 1. Goal and limits

The first Rust process on the server. It replaces `src/ampi_dash/dash.py` behind the same socket
unit, user and nginx site, and proves: `unix-rpc` (client + activation), `web-session` (guard,
CSRF, cookie, headers), the static musl build, the sha256 manifest, the install switch and
switching back to dash.py.

**It talks only today's daemon protocol** (`web.login`, `web.logout`, the `hub.*` set, as the
`ampidash` user). So the pilot shows what the daemon can give today, in the owner's new shell.
Panels of the design that need data no daemon command gives yet (Parts health, Links round trips,
live log lines, per-day run counts) are **not faked**: they are left out of the pilot and listed in
§9 as follow-ups, each a new daemon command made in Python first.

No new feature in the daemon beyond the sign-in change (§5).

## 2. Screens (owner's shell, today's data)

Nav: Pulse, Flows, Adapters, Setup (+ Sign out). Below 900 px the nav becomes a top bar (CSS
container query, as the canvas). Footer of the nav: "Owner" (roles later) and the session's
remaining time is **not** shown (the daemon does not expose it).

| screen | route | data | writes |
|---|---|---|---|
| Pulse | `/` | `hub.home` | stop everything; turn on again |
| Pulse › Log | `/log` | `hub.activity` (filters watcher/op/status, paging `before`) | — |
| Flows | `/flows` | `hub.watchers` | pause; turn on (approval); deliver to topic |
| Adapters | `/adapters?scope=…&q=…&mine=1` | `hub.abilities`, `hub.topics`, `hub.watchers` (scope list) | set modes (`hub.set`) |
| Setup | `/setup` | `hub.overview` | — |
| Setup › Topics | `/setup/topics` | `hub.topics` | role (approval); forget |
| Setup › Given | `/setup/given` | `hub.given` | revoke |
| Setup › Phone | `/setup/phone` | `hub.phone` | modes (`hub.phoneset`), another app |
| Sign in | `/login?k=…` | — | `POST /login` |

Pulse maps the canvas: headline = Ampi's verdict, computed from `stopped`, `changes`, failing
watchers and pending count, in her voice ("All quiet. Nobody misbehaves." / "N things want a word.
The rest behave." / "On hold. Watchers wait, chat still answers."); "Waiting on you" = `pending`
with "Approve in Telegram" (approvals stay in Telegram: deciding on the web would be a new security
surface, owner's call later); "Today" = `today` counts (actions by status, labelled as actions, not
runs) and the watcher list; "Log" card = the latest 6 actions with a link to `/log`. The hold
button of the canvas = today's "Stop everything" / "Turn on again" (`hub.stop`,
`hub.resume {everything}`).

Flows is a read-only list in the pilot (watcher cards: status, triggers, tools, limits, grants,
delivery); the node graph comes with stage 4.

## 3. No-script patterns (plan §4b item 5)

- **Writes:** plain `<form method="post">` with a hidden CSRF token, then 303 back to the page
  with `?done=<code>` (a fixed enum: saved, asked, paused, …) and, for approvals, `&req=<id>`
  (digits only). The page renders the matching sentence ("Request #N waits for your Approve in
  Telegram (30 minutes).").
- **Old value checks:** each switch row carries the value it was rendered with
  (`old.<op>` hidden field); the handler sends `changes: {op: [old, new]}` only for rows that
  differ, as abilities.js does. The daemon's "reload the page" error is shown as such.
- **Two-press confirms** (`twice`): a `<details>` whose summary is the action ("Stop everything")
  and whose body holds the confirming form ("Yes, stop all of it").
- **Unsaved-changes prompt:** dropped (no script). A single Save per form.
- **Scope, filters, search, paging:** query parameters, server-side (`?scope=`, `?q=`, `?mine=1`,
  `?name=&op=&status=&before=`), replacing the `#s=`/`#w=` fragments.
- **Deliver select** submits with a "Move" button next to it (no change-event submit).
- **Tour ("?")**: a `popover` element opened by `<button popovertarget>` (no script), holding the
  steps of the current screen as a short list. No highlight-spotlight (it needs script).
- **Theme:** `prefers-color-scheme` by default; a theme switch is a form posting to `/theme`
  (`light | dark | auto`) that sets a `__Host-ampi-theme` cookie (not secret, SameSite=Strict) and
  303s back. The page's root element gets the theme class server-side.
- **Live log:** a "Refresh" link; no polling.

## 4. Requests to the daemon

Exactly dash.py's mapping (field whitelist per POST, `scope: "chat"` default on GETs, `before` only
if `\d{1,15}`), over `unix-rpc` `client::ask_async` to `AMPI_TOOLS_SOCKET` (default
`/run/ampi-tools/tools.sock`), 20 s timeout, 4 MiB reply limit. Errors: daemon error starting
"signed out" or "this link" → signed-out page (and the cookie cleared); other errors → the page
with the error sentence; socket unreachable → 503 page "Ampi's tools service isn't reachable; try
again". Stage 0's dashboard contract tests (the part that stays, design R2) must pass against the
binary with `AMPI_CT_DASH` pointing at it.

## 5. Sign-in (changes Python too)

- Link: daemon's `WebSessions.new_link` returns `{url}/ampi/login?k={key}`.
- Rust: `GET /login?k=KEY` renders a page with one form (hidden `k`, button "Sign in"); it never
  redeems. `POST /login` (guard: Origin required; no CSRF yet, there is no session) →
  `web.login {key}` → cookie `__Host-ampi` (Max-Age 43200) → 303 to `./`. A bad or used key →
  "This link was used or is too old: send /dashboard to Ampi again."
- Python (switching back keeps working): dash.py answers `GET /login?k=KEY` (key shape checked)
  with `303 Location: ./#k=KEY`, so its script-based sign-in still works with the new link.
- Tests: Python unit tests for both; the contract test signs in through `/login` against either.

## 6. Security headers and guards

- `Guard::ampi(AMPI_DASH_URL)`; pages use `NavPolicy::SignedOut`; every POST requires the exact
  Origin and a valid CSRF token (HMAC of the session cookie value) before any daemon call
  (`POST /login` and `POST /theme` excepted: `/theme` is harmless and Origin-checked).
- CSP per route: `Csp::READ` for read pages, `Csp::FORMS` for pages with forms; never script.
- `Cache-Control: no-store` everywhere except the stylesheet and fonts? — no fonts (below); the
  stylesheet is served with `no-store` too in the pilot (tiny).
- Cookie and header strings from `web-session`.
- Body limit 16 KB, `application/x-www-form-urlencoded` only on POST.
- Requests limited to 12 concurrent handlers (dash.py's WORKERS); nginx keeps its rate limits.

## 7. Build and stack

- Ampi's repo gets a Cargo workspace in `rust/` (`rust/Cargo.toml`, `rust/crates/ampi-dash`),
  same lints and MSRV as the shared repo, its own `Cargo.lock`, and `scripts/rust-check.sh`
  (fmt, clippy -D warnings, tests, `--locked`; plus the parsed-HTML check of §8).
- Shared crates by git URL `ssh://git@shared-crates.invalid/shared-crates.git` with `rev`, and
  `[net] git-fetch-with-cli = true` in `rust/.cargo/config.toml` (D-RW-1). The rewrite to the local
  repo is set **per command** by the check script with `GIT_CONFIG_COUNT/KEY/VALUE` environment
  variables, not in anyone's global git config.
- Dependencies (rule 8 for the dashboard, plan §4b item 8): axum, tokio, leptos `=0.8.23` with
  `ssr` only, the two shared crates, serde, serde_json, serde_urlencoded, log + a minimal logger
  to stderr (journald). No tower-http unless a need appears. The exact list goes into the crate's
  README and later cargo-deny's allowlist.
- Leptos rules of §4b item 2 enforced by a grep step in `rust-check.sh`.
- **CSS:** plan §4b item 6 wants Tailwind v4's standalone binary, pinned by sha256. Downloading it
  is the owner's step (a binary from outside); until then the pilot ships a hand-written stylesheet
  `rust/crates/ampi-dash/assets/ampi.css` using the canvas's tokens (light and dark variables),
  class-based, no inline styles. Switching to Tailwind later changes classes, not structure.
- **Fonts:** the canvas uses Inter, JetBrains Mono and Space Grotesk from Google Fonts. External
  fonts are out (CSP); bundling them needs `font-src 'self'` in the shared CSP constants (to agree
  with Vigla). The pilot uses system font stacks; fonts are a follow-up (§9).
- Static musl build: `cargo build --release --locked --target x86_64-unknown-linux-musl` in WSL;
  `rust/dist/manifest.txt` with each artifact's sha256 (not committed binaries).

## 8. Tests and pass criteria

- Unit tests per handler with a fake daemon (in-process `UnixListener` speaking the framing).
- The parsed-HTML test of §4b item 3: every `text/html` response of every route, in every state
  (signed out, data, errors), has no `<script>`, no `<style>`, no `style` attribute — parsed with
  an HTML parser dev-dependency, not substring search.
- Hostile escaping: daemon replies carrying `<script>`, quotes, `&`, RTL marks, very long words in
  every text field render as text.
- Stage 0 dashboard contract tests (the R2 "stays" file) pass with `AMPI_CT_DASH` = the binary.
- Recorded in the pilot report: build time (clean and incremental), binary size, crate count,
  memory at idle and under 12 concurrent requests (unit's `MemoryMax=96M`).
- Owner checks (morning): the pages on the phone, both themes. Deploying is the owner's step.

## 9. Follow-ups (not in the pilot)

1. Daemon `hub.health` (parts status: bridge, tools, hub link, relay, phones via the gateway's
   `status`, tg-reader, certificate days left) → Pulse "Parts" and "Links".
2. Daemon `hub.log` (recent journal lines per unit, filtered and capped, owner-only) → live Log.
3. Per-day run counts per watcher in the keeper → Pulse "Today".
4. Approving on the web (owner's decision; today approvals are Telegram-only).
5. Fonts (`font-src 'self'`), Tailwind binary (owner downloads), roles (D-RW-11).

## 10. Deploy (owner's step, prepared here)

- `deploy/install-dash.sh --rust PATH_TO_BINARY`: verifies the binary's sha256 against the
  manifest, installs it as `/usr/local/lib/ampi-dash/ampi-dash`, and writes a unit drop-in
  `/etc/systemd/system/ampi-dash.service.d/rust.conf` overriding `ExecStart`. Same user, socket,
  environment file and hardening. `--python` removes the drop-in (switch back). dash.py stays
  installed.
- Before the switch, the daemon's sign-in change (§5) and dash.py's `/login` redirect are deployed
  first, so either binary works with the new link.

## 11. Changes after skeptic review 1 (override §1 to §10)

P1. **Referrer-Policy `same-origin`** on Rust pages (web-session's headers): with `no-referrer`
browsers send `Origin: null` on form POSTs and the exact-Origin guard would refuse them all.
Morning check for the owner: one real form POST in Chromium and Firefox.

P2. **The bridge's link scrub** (`bot.py:35`, `#k=` only, used at `bot.py:337`) becomes `[#?&]k=`
with a same-length replacement; `test_dashboard_command.py` updated. The bridge restart joins the
deploy order (§10): daemon + bridge + dash.py first, then the Rust switch.

P3. **Flat routes, one prefix.** nginx strips `/ampi/` and `base-uri 'none'` forbids `<base>`, so
every href, form action and `Location` is absolute with the prefix `/ampi/` (one constant). Routes:
`/`, `/log`, `/flows`, `/adapters`, `/setup`, `/topics`, `/given`, `/phone`, `/login`, `/logout`.
Old Python page URLs (`/abilities`, `/watchers`, `/activity`, `/home`) 303 to their Rust routes. A
test walks every link and form action of every route and checks each resolves to a known route.

P4. **Contract with stage 0:** the dashboard contract tests that both implementations pass are
the invariants of harness R2 (activation fd 3 / LISTEN_PID, cookie strings, Host / Origin /
Sec-Fetch-Site refusals, no-store and frame headers, daemon-down 503), driven through a
per-implementation route table. Request mapping is covered by the Rust crate's fake-daemon tests.

P5. **Typed form values:** `hub.revoke`'s `key` travels as a hidden field holding
`serde_json::to_string(key)`; the handler accepts only an array of 1–2 items, each a string or i64,
and passes it through. `everything` is JSON `true`; `scopes` always a list; `deliver` with empty
topic applies at once, otherwise an approval; `approval` ids are integers.

P6. **Adapters forms:** one form per adapter plus one for `changes.*`; body parsed as ordered pairs,
duplicate keys refused, at most 60 changes per post (the daemon's limit); tested against the
largest scope. Body cap stays 16 KB (nginx too).

P7. **Sign-in errors never clear a cookie.** Only a `signed out` error from a `hub.*` call clears
it. `GET /login` renders its form even for cross-site navigations and only for a key of the right
shape (else the "used or too old" page).

P8. **Runtime under the unit's limits** (`TasksMax=24`, `LimitNOFILE=64`, `CPUQuota=30%`): tokio
`current_thread`; no `spawn_blocking`; connections capped at 12 by a semaphore held per accepted
connection (custom accept loop around the activated listener). A POST is never retried after a
daemon timeout: the page says it may have happened and to reload. Smoke test under the unit's
hardening with `systemd-run` properties in WSL if systemd is available there, else listed.

P9. **Installer:** `--rust BIN` / `--python` parsed alongside `HOST` and `--uninstall`; the drop-in
has an empty `ExecStart=` before the new one; uninstall removes the drop-in directory and the
binary explicitly before its glob `rm`; re-running the installer keeps the drop-in; the switch is
`daemon-reload` then `restart ampi-dash.service` (socket kept). The manifest is committed in the
repo and checked from the checkout.

P10. **Precondition:** the shared crates are merged in Shared-crates `main` and pinned by rev before
the pilot's code starts.

P11. **Redirects and text:** `/theme` dropped (P13); POST handlers redirect to a fixed route chosen
by the handler (never from input); `done` is an enum and `req` ≤ 15 digits, rendered from fixed
text; daemon errors on a POST render as a 409 page with escaped text, never in a URL. Sign out is a
POST with CSRF.

P12. **Key in logs:** nginx config gains `limit_req_log_level warn; limit_conn_log_level warn;` so
`?k=` does not reach the error log on refusals (deploy change, owner's step).

P13. **Scope for the overnight build:** keep every write today's pages have (parity: set, role,
forget, revoke, phoneset, pause, resume, deliver, stop); keep the `?` tour as a popover (owner's
rule; iOS 17+, no fallback) and Ampi's verdict line; drop the theme switch (both themes come from
`prefers-color-scheme`); Flows has the watcher writes (pause, turn on, deliver). The "Today" card
is labelled "Last 24 hours" (keeper counts 24 h). The nav switch is a media query. Leptos with
`default-features = false, features = ["ssr"]`, rendered inside an `Owner`. cargo-deny: the owner
installs it; until then the check script skips it with a printed warning, and that is a listed
gap before the pilot ships.

P15. **Vigla's review.** Git mapping per command with `GIT_CONFIG_PARAMETERS` (WSL git 2.25.1
ignores GIT_CONFIG_COUNT): WSL target `file:///mnt/c/Users/AL/Projects/Shared-crates`, Windows
`C:/Users/AL/Projects/Shared-crates`. Key in logs: nginx `access_log off` is already set for the
whole site (nginx-ampi.conf); an install check asserts it stays off, the Rust side never logs a
query string, and the login page is `no-store` (its Referrer-Policy stays `same-origin`, P1; the
only Referer it can send goes to Ampi itself). CSRF key per process: the service does not exit when
idle, but a restart still invalidates open forms, so a bad token on a valid session answers 303 to
the same page with `?done=stale` ("This page was open too long; here it is again"), never a bare
403.

P16. **Headers on every response**, including axum's own 404/405 and extractor rejections
(413/415/422): one outer layer sets the READ headers if not present; route layers set FORMS inside
it. A test walks every route plus a 404, 405, 413 and 415 and checks each carries a CSP.

P17. **Hostile data in every context:** Vigla's corpus (`<script>alert(1)</script>
[x](javascript:alert(1)) a|b\n**bold** & \`code\``, `<img src=x onerror=alert(1)>`) through every
text field; values with `&`, `#`, `?`, `"`, space and `javascript:` in every value that lands in an
href or a hidden field (scope, watcher name, op, `before`, revoke keys), percent-encoded in URLs and
round-tripped through the handler.

P18. **Memory:** daemon replies are parsed into typed structs per command (serde), not kept as
`Value` trees; measured worst case = 12 concurrent maximum-size (4 MiB) replies, under the unit's
`MemoryMax=96M`.

P19. Every page carries Sign out, so pages are FORMS; the parsed-HTML test covers FORMS and READ
pages alike.

P14. **The morning check judges the pipeline, not the look:** Pulse without Parts / Links / AI
steps is thin by design until the daemon gives that data (§9).
