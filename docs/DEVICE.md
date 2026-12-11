# Ampi's phone (Ampi Device)

A separate Android phone that Ampi operates: it reads the screen, opens apps, presses, types and swipes. The phone
decides nothing. The **Ampi Device** app (`device/`) offers a fixed set of abilities; ampi-tools (`ops_device.py`)
decides who may use them, under the same rights, approvals and watchers as every other adapter.

Plan and decisions: the owner's device plan. Version 1: one Android user, Ampi Device as device owner, stock Android,
locked bootloader, no root.

## How it is connected

On Ampi's box (all of Ampi on one computer at home, the phone on its USB):

```
ampi-tools ─► /run/ampi-device/device.sock ─ adb forward ─USB─► phone: Ampi Device (abstract socket "ampi-device")
           ─► /run/ampi-device/hub.sock    ─ ampi-adb (user ampihub): which phones are plugged in, adopting one
                                              adb's own server: /run/ampi-adb/adb.sock, only ampihub
```

- **ampi-adb** (`src/ampi_hub`, `deploy/ampi-adb.service`) is the only process that uses adb. It keeps the adopted
  phone's forward up (every 15 s; unplugging or restarting drops it) and answers ampi-tools, and only ampi-tools
  (uid checked), with two requests: `phones` and `adopt`. No shell, no other adb command.
- adb's server listens on a Unix socket that only ampihub can open (`ADB_SERVER_SOCKET`), not on TCP 5037, and the
  phone's forward is a Unix socket too, in `/run/ampi-device` (ampihub, group `ampidevice-use` whose only member is
  ampitools; 2750). The assistant's own user (in group ampitools) and the other users on the box (the script sandbox,
  the browsers, tg-reader) reach neither: the phone's socket has no rules of its own, ampi-tools holds them all.
- Before forwarding again (after unplugging, a restart), ampi-adb checks that the device under the adopted serial is
  the adopted model with Ampi Device as its administrator: serials can be faked. Not yet tried on Linux: adb's `localfilesystem:` sockets.
- `[device] address = "unix:/run/ampi-device/device.sock"` and `hub = "unix:/run/ampi-device/hub.sock"` (the defaults).

### Before the box: the phone at home, Ampi on a server

```
server: ampi-tools ─► /run/ampi-device/device.sock ◄─ sshd (user ampidevice: this one socket, nothing else)
                                                          ▲ SSH, started by the home computer (no port open at home)
home:   hub/ampi-hub.sh ─ ssh -R …device.sock:127.0.0.1:7310 ; adb forward tcp:7310 localabstract:ampi-device
                                                          ▼ USB
phone:  Ampi Device app (abstract socket "ampi-device", answers only adbd)
```

- The app listens only on an abstract local socket and answers only the shell user (adbd), so only adb over the USB
  cable reaches it. It has no INTERNET permission. (An app on the phone that runs as the shell user, Shizuku-style,
  could reach it too: none is installed, and installs go through ampi-tools.)
- `adb forward` listens on 127.0.0.1 of the home computer only: nothing else should run there.
- For tests on one computer: `address = "tcp:127.0.0.1:7310"`.

### Setting up the link

1. On the home computer: `ssh-keygen -t ed25519 -N "" -f ~/.ssh/ampi-hub` (a key only for this).
2. On the server: `sudo bash deploy/install-device-link.sh "$(cat ampi-hub.pub)"`, then restart ampi-tools. It adds
   the user `ampidevice` and an sshd drop-in (checked with `sshd -t`, and refused if it would change anything for
   other users), and `/run/ampi-device`, where only that user can make the socket and only ampi-tools can use it.
3. On the home computer, once: `ssh-keyscan -t ed25519 your.server >> ~/.ssh/known_hosts`, and compare the key with
   `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the server. The hub never accepts a new host key itself.
4. Linux: `hub/ampi-device-hub.service` (as its comment says; not deploy/ampi-hub.service, which is the dashboard's). Windows: `hub\ampi-hub.ps1 -Server ampidevice@your.server`.
5. `[device] address = "unix:/run/ampi-device/device.sock"` in the tools' config.toml.

Tested: `scripts/test-device-link.sh` runs the installer's drop-in against a throwaway sshd (OpenSSH 8.2): the socket
works; no shell, no TCP forward either way, no forward to the server's own sockets. (`AllowTcpForwarding no` would also
have stopped the socket forward there; it is `remote` with `PermitListen none`.) The whole chain was tried with a
Windows hub and the emulator: answers through it, a dropped link reconnects, and a lost adb forward shows as no answer.
Not tried yet: the real server's OpenSSH version.
- One JSON line per request, one back: `state`, `apps`, `info`, `stop`, `layout`, `at`, `screenshot`, `tap`, `swipe`,
  `act`, `key`, `open`, `remove`, `wake`, `settings`, `clear`, `permission`. Refusals are codes, which ampi-tools turns
  into fixed words.

## The app's own rules (whatever it is asked)

- Stopped: its notification's **Stop Ampi** (or `device stop` from the owner's chat) stops everything but `state`.
  Only a tap on the phone, **Let Ampi control again**, starts it again.
- Every action names its app. The window at that point must belong to it, and the label there must be the one shown
  (`expect`), or nothing happens.
- It never acts in Ampi Device itself, never removes system apps, and doesn't declare itself an accessibility tool:
  what apps mark as sensitive stays hidden from it.
- Saved logins: only through its channel with ampi-signin (`Vault.java`, docs/COMPANION.md "Signing in to an app on Ampi's
  phone"), into the genuine app's own sign-in form. For 30 seconds afterwards that app is `guarded`: no screenshots, its text
  fields hidden, no touches. As device owner it also turns autofill off, allows only system keyboards and no Credential
  Manager providers (whether that also silences Google Password Manager, a system provider, is not yet checked: keep the
  owner's Google account off this phone).

## The owner's settings: [device] in config.toml

```toml
[device]
address = "unix:/run/ampi-device/device.sock"   # or "tcp:127.0.0.1:7310" on the computer with the phone
default = "ask"                                 # apps not listed: off | read | ask | full
apps = { "com.wolt.android" = "ask", "com.android.settings" = "ask", "com.mybank" = "off" }
guard = ["Ampi", "@your_ampi_bot"]              # how Ampi's bot chat is titled in Telegram
```

- **off**: never read, never photographed, never touched (its windows are left out of every screen).
- **read**: read only. **ask**: every change asks the owner. **full**: changes without asking from the owner's own chat,
  and by approved watchers as declared. Anything else (a group, a forwarded message, an unknown process) asks.
- Back and Home always work (leaving is never a way in). Removing an app, wiping its data (`device clear`) and changing
  its permissions (`device permission`: camera, microphone, location, notifications, photos, contacts) always ask; the
  last two are never for watchers. The phone's own settings (`device settings`: sound, volumes, brightness, screen
  timeout, Wi-Fi, location) are changes in Settings, which is never "full": they ask unless Settings is off or read.
- Reads besides the screen: `device info` (battery, storage, Wi-Fi, sound, Android and its patch), `device find TEXT`
  (numbered elements, as `device screen`), `device wait TEXT` (reads about once a second, 30 s at most) and `device
  wake` (screen on). Same rules as reading the screen.
- **One operation at a time**: an operation on the phone (reading the screen, a press, a post, a Wolt checkout) has the
  phone to itself from its first command to its last; another waits up to 30 s for its turn, then says the phone is busy
  and does nothing. `device stop` never waits; `device wait` and a check shown to the owner let others in between.
- **The hub's Phone page** shows each app's mode (from config.toml, from the phone's last `device apps`, and those set
  there) and changes it, at once; looser only after the owner's Approve in Telegram and their fingerprint when
  `confirm_on_phone` is on. What is set there is kept in ampi-tools' database over config.toml's; `guard` and
  `confirm_on_phone` stay config.toml's only.
- **guard**: Telegram on the phone is signed in as the owner, so a press on an Approve button in Ampi's own chat would
  count as theirs. Whenever a Telegram app shows a title (top fifth of the screen) equal to one of these names, or
  containing the @username, nothing is read or touched and Back is pressed. Without names, Telegram can't be used.
  Still to come: approvals that matter confirmed with a fingerprint on the owner's own phone (device plan, part 6).

## Adopting a phone

Android lets only a person do the first steps, on purpose. `device phones` shows them as a checklist when no phone is
ready:

1. Factory reset the phone. In the setup: Wi-Fi, **skip the Google account**, no screen lock.
2. Settings → About phone → tap Build number 7 times; Developer options → USB debugging on.
3. Plug it into Ampi's box; on the phone tick "Always allow from this computer" and tap Allow.

Then Ampi runs `device adopt SERIAL` from the owner's chat. It **always asks the owner**, with the phone's model,
serial, Android version and security patch on the card. ampi-adb then runs fixed steps, each checked first, so a
second run carries on where one stopped:

| Step | What | Refuses when |
|---|---|---|
| check | serial and model still the approved ones; Android 11+; patch date | accounts on the phone (or they can't be counted), another administrator: **before anything is installed** |
| install | the Ampi Device build from `hub.toml`, only if its SHA-256 matches | the same build already there: skipped; another build: replaced (Android refuses one signed by someone else) |
| owner | `dpm set-device-owner` | Android refuses (accounts, users); its reason is shown |
| hands | turns on the accessibility service | |
| forward | the phone's app at `/run/ampi-device/device.sock` | |
| test | the app answers as administrator, reads the screen, takes a screenshot (up to 90 s: Android keeps a newly installed app's setup off for a while) | |

`device phones` shows each step as it goes. Afterwards the owner signs in to the phone's own Google account by hand:
Ampi never signs in to Google. Releasing a phone: a factory reset (with a release build, nothing else removes device
owner).

**Tried on the emulator** (a wiped `ampi_device`): checked, installed, then Android refused device owner because of the
Google APIs image's quirk (it claims accounts that `dumpsys account` doesn't show; after `adb root`,
`dpm remove-active-admin`, waiting a little and `dpm set-device-owner` it works). The second run skipped install and
owner and finished. Not tried: a real phone, and ampi-adb under systemd on Linux.

### Setting up ampi-adb on the box

1. The owner approves adb (Android platform tools) on the box: outside software.
2. User `ampihub` (adb); group `ampidevice-use` with only `ampitools` in it; a udev rule giving USB phones to group
   ampihub.
3. `/usr/local/lib/ampi-hub/`: `src/ampi_hub` and `deploy/ampi-hub-run.py` as `run.py`, root-owned. The Ampi Device
   build as `ampi-device.apk`; `/etc/ampi-hub/hub.toml` from `deploy/hub.toml.example` with its SHA-256.
4. `deploy/ampi-adb.service`, then `device phones` from the owner's chat.

### By hand (development, the emulator)

1. Factory reset; skip every account during setup (device owner needs a phone without accounts).
2. Developer options → USB debugging on; connect it to the computer.
3. Build and install: `device\build.ps1`, then `adb install -t -r device\out\ampi-device-debug.apk`.
4. `adb shell dpm set-device-owner app.ampi.device/.Admin` (the emulator's quirk: above).
5. `adb shell settings put secure enabled_accessibility_services app.ampi.device/app.ampi.device.Hands` and
   `adb shell settings put secure accessibility_enabled 1`.
6. `adb forward tcp:7310 localabstract:ampi-device`, and add `[device]` to the tools' config.toml.
7. Now add the Google account and the apps.

As device owner it turns off the lock screen, keeps the screen on while charging, and allows its own notification.
The debug build is `testOnly`, so a test device owner can be removed again (`dpm remove-active-admin`).

## Telegram on Ampi's phone (the owner's own account)

Ampi could act as the owner there. What holds, in order of strength:

1. **A Telegram cloud password (two-step verification) on the account: required before signing in on the phone.**
   Without it, a login code read on the phone would let anyone sign in to the account elsewhere.
2. **`confirm_on_phone = true`** (required: Telegram apps are refused without it): every approval also needs the
   owner's fingerprint on their own phone. A tap on Approve in Telegram alone runs nothing.
3. **The bridge ignores the owner's messages and button presses** sent or arriving within 20 s of an action on the
   phone, scheduled or offline-queued ones, and, when it can't ask ampi-tools, button presses. Reject buttons and
   `/cancel` always work. The time of the last action is kept on disk; an action without an answer keeps it quiet
   until the phone answers again; requests reach the phone within 15 s or are refused there (the clocks of the server
   and the phone must agree).
4. **The guard**: Ampi's bot chat (title or @username at the top of a Telegram window), Telegram on the web (its
   address at the top of a browser), never read or touched. Telegram links and addresses are never opened or typed;
   long presses in Telegram (scheduled messages), the system's panels, recents and edge swipes are never used; Back and
   Home at most 6 a minute.
5. **Apps that act later are never used**: automation apps, assistants, shell access (ops_device.NEVER), and no other
   accessibility service is allowed on the phone (device owner). Settings always asks.

What is left: a message Ampi writes as the owner still reaches the bot when it arrives more than 20 s after its last
action on the phone (for example a page in a browser that sends it later). Such a message has the owner's rights in
chat, but every approval still needs the fingerprint. A separate Telegram account on the phone avoids all of this.

## Wolt in the app (ops_wolt.py, ops_wolt_app.py)

The Wolt adapter works only through the official Wolt app on Ampi's phone, signed in to the owner's account (an email
link, opened on that phone). wolt.com's website refuses automated use, so it isn't used at all. Ampi moves through
the app the way a person would and reads what it shows.

- Reading, no approval (the owner's chat and approved watchers):
  - `wolt venues QUERY`: Wolt's search (home → **Search Wolt** → the query → its "Search …" suggestion), the venues
    of the results with delivery fee, distance, time, rating and matching items. Near the address picked in the app.
  - `wolt venue VENUE`, `wolt menu VENUE [--search TEXT]`, `wolt item VENUE ITEM`: a venue by name is the one Wolt's
    search suggests by that name (a wolt.com venue link opens in the app instead); its page's facts; its menu read
    top to bottom (**Search in store** for `--search`, and for `wolt item`); an item's sheet with its choice groups
    ("Required • 0/1 selected"), picks and steppers. The sheet is closed again, nothing is added.
  - `wolt cart VENUE`, `wolt carts`, `wolt orders`: the venue's **View order**; "Your orders" (**Orders and carts**)
    with its Shopping carts and Order again tabs. Wolt's suggestions under a cart ("Unlock savings", "Recommended
    for you") are left out.
- Filling the cart, no approval (the owner's chat only): `wolt add VENUE ITEM [--count N] [-o GROUP=CHOICE ...]`
  opens the item's sheet, picks each choice (a row is only ever picked, a stepper raised N times; a full group or a
  choice that isn't there stops it and nothing is added), sets the quantity, presses **Add** (**Next** first when
  Wolt scrolls to a required group), and checks the venue's cart bar went up. `wolt remove VENUE ITEM [--count N]`
  presses a cart line's **Remove one**. Both then leave the venue with Back to the app's home: **Wolt saves a cart
  changed at a venue to the account only then**; opening another link straight away drops the change.
- `wolt checkout VENUE [picks]` (`wolt.checkout`): opens the venue, continues the cart saved there ("Continue
  order?", **View order**, **Continue**), makes the picks asked for, and reads checkout to its end: the order lines
  (from the cart), delivery or pickup, address, time, payment, each fee, the courier tip and the total. Never
  presses **Place order** / **Schedule order**. No approval: picks change only what this checkout would order with.
- Picks (each one checked on screen after it's made, and skipped when checkout already shows it):
  - `--delivery` / `--pickup`: the Delivery | Pickup tabs at the top.
  - `--address WORDS`: one of the owner's saved addresses (the address line at checkout opens a short "Location"
    sheet; **Choose another address** opens them all). A label (Work, Home) shows only at checkout ("Work • …"),
    not in the list, so when no saved address has those words each is tried in turn until checkout shows them.
  - `--at HH:MM` / `--at 'tomorrow HH:MM'`: **Schedule**, the day, then the time: Wolt's list of times moves when a
    time is tapped, so the last (or first) one shown is tapped until the time is there. Checkout then shows
    "Today, 13:00" and its button becomes **Schedule order**.
  - `--pay WORDS`: one of the saved payment methods (the line above "Will be charged for…" opens them). `corporate`
    (company, work, business, employer) picks the one under a company's name, e.g. a company's lunch budget.
  - `--tip 1.50` / `--tip 10%`: one of Wolt's tip buttons, which are fixed amounts at some venues (€0, €1, €1,50,
    €2,50) and percentages of the order at others (0%, 5%, 10%, 15%). Never a custom tip, never "Save for future
    orders".
- `wolt order VENUE [picks]` (`wolt.order`): the one Wolt action that asks (always, even with Wolt on *full*;
  `ALWAYS_CRITICAL`), showing the order as checkout just showed it: items, delivery address or pickup, time, each
  fee, the courier tip, payment and total. After approval it opens checkout again and makes the same picks (Wolt forgets a
  scheduled time whenever checkout is reopened), reads it, and presses **Place order** (**Schedule order**) once,
  only if the lines, delivery or pickup, address, time, payment, total and button are exactly what was approved;
  otherwise nothing is ordered and the new checkout is shown. Whatever Wolt shows next is reported, never answered.
- Changes (add, remove, checkout, order): the owner's own chat only (not watchers, groups or forwarded messages).
  Every Wolt command: one per request, and refused while the Wolt app is *off* or *read* in `[device]`.
- Screens are recognised by Wolt's element ids and English texts (Wolt 26.47 on Android 17, mapped 2-3 Dec 2026).
  An unknown screen (an upsell sheet, a new layout) stops the step and says what is there; after a Wolt update, map
  it again with `device screen` and adjust `kind()` and the texts in `ops_wolt_app.py` / `ops_wolt.py`.
- What the phone does that the code allows for:
  - Its screen turns off 30 s after the last touch, and Ampi Device's presses don't count as touches, so every read
    wakes it first; a press made just as it went off is refused by the phone and read again.
  - Wolt keeps the page's elements listed under its sheets (schedule, payment, Location) and dialogs ("Continue
    order?") in the same window, and lists its floating "Search Wolt" button before the page it floats over. So Ampi
    Device names what is drawn on top at a point: elements in drawing order (each one's children by Android's
    drawing order, `o` in `layout`), where a pressable or labelled one covers everything drawn before it except its
    own parents; of what is left, the smallest labelled (`ops_device.named_at` is the same rule; inside a web page,
    whose order isn't the drawing's, nothing covers). A press aims at a spot of its target that is named as it
    (`aim()`); a press that lands while a sheet or dialog is still sliding in is retried.
  - Wolt's in-app notifications ("The staff has seen your order") and the bubble it floats for an order on its way
    (`bubblesLayout`, "13:00") are left out of every reading: never taken for the venue, a time or a row. A
    notification's own **Got it!** is pressed to close it (a press under it would open the order's tracking).
- Not covered: adding a new address or card, a custom tip, the courier note, group orders, picking the address
  searches are near (the owner does it in the app), and the card check some payments ask for after Place order.

Ampi Device clears Android's node cache before each read and each check before acting (Android 14+): its service
subscribes to window changes only, so without it a bar that slid in (Wolt's **View order**) could stay unseen.

Don't run `uiautomator dump` on Ampi's phone: UiAutomation suspends the other accessibility services, and Ampi
Device's hands stop answering until its accessibility setting is turned off and on again.

## Instagram and Threads in their apps (ops_meta_app.py)

The owner's own accounts through the Instagram (`com.instagram.android`) and Threads (`com.instagram.barcelona`)
apps, signed in with `signin app instagram|threads` (docs/COMPANION.md). Commands: `instagram app …` and `threads
app …` (`igapp.*`, `thapp.*`), beside the web-session adapter (`igweb.*`/`thweb.*`), with the same gating
(ops_social_session.check_origin): reads only in social mode, `igapp.inbox`/`igapp.dm` only in a watcher's own
step, changes only from social mode, never for watchers.

- What asks: comments, direct messages, new threads and replies, always (even with auto_approve), with the exact
  text, and the post or conversation is opened again right before and compared (author and caption; for a post
  without text, its age). Likes and follows don't ask (the owner's choice), at most 60 a day per app, and only press
  when they change something; each is checked afterwards (the button's label or selected state).
- Posts are their link (Instagram `/p/` and `/reel/`, Threads `/@user/post/`) opened as an intent, or `@user#N`: the
  Nth post of the profile's grid (Instagram, top to bottom, left to right; only whole tiles) or the Nth of the
  profile's own posts (Threads).
- Each press goes through `at` first and must find the element's own label there (`Moving` otherwise). Text goes
  in with `set_text` and is read back from the field before Send/Post is pressed; a field that doesn't hold exactly
  the text is cleared and nothing is sent. "Sent" is the field no longer holding the text (composers show their
  hint again).
- Instagram: the comments sheet doesn't expose the comments' text to accessibility, only who commented. Opening a
  conversation (`igapp.dm`, a link `ig.me/m/USER`) marks it seen. A message to someone who doesn't follow the
  owner goes as a request (one message only).
- Threads: a post header's own node has no label; "X posted" is on its child. Header buttons are taller than their
  row, so rows are ordered by their middles. Its search is opened through `threads.com/search?q=` (results: top
  posts, sometimes profiles first).
- Text the apps show next to a name ends in a no-break space. Mapped on Instagram and Threads of 2 Dec 2026 (English),
  Pixel 6, Android 17.
- Modes: off and read refuse (moving through an app is acting there).
- Writes were mapped but not pressed on the real account during development (nothing was liked, followed, posted
  or sent): the label of a liked button and Threads' reply Post button are inferred; a mismatch stops the action
  with what is on screen.

## Firefox (ops_firefox.py)

The web through the Firefox app on Ampi's phone (from the Play Store, not signed in anywhere): `device firefox open
URL`, `search WORDS`, `read [--top]`, `follow READING N`, `back`, `decline` (`firefox.*`). The server's own
browser (`browse`, browser.py) stays the default for reading pages; this one is a real phone browser.

- Reading: Firefox exposes a page as a WebView with the page's elements under it, at screen positions, and only
  those near the screen. A reading takes the innermost elements with text (text runs, image descriptions, buttons),
  scrolls down with slow swipes (a fast one flings past) and gathers each piece once by its position on the page
  (screen position minus the page's top, which is the top of the WebView's first element). Pieces stay in the page's
  own order; a piece at the same point of the screen after a scroll is fixed (a header, a box) and kept once. A
  `Dialog` in the page (a cookie box) is read first as "A box over the page". Links (an element with a name and a
  click, around the text) are numbered; the reading is kept like a `device screen` snapshot, so `follow` scrolls the
  link back into view, presses it where the phone names it, and checks the new address.
- `firefox.read` goes on past the screen the last reading of the same page ended on; `--top` scrolls up first.
- Addresses: `open` takes public http(s) links only (browser.py's checks, but YouTube, Wolt and Google Maps are
  allowed: they are their own sites in a real browser; Telegram links never). After `open`, `follow` and `back`, the
  host in Firefox's address bar is checked the same way, and Firefox goes Back from a private or local one. That
  sees only the name: a public name resolving to a private address on the phone's network isn't caught.
- `follow` presses links, never buttons, and refuses names that read like actions (buy, pay, subscribe, sign in,
  send, accept, ...). `decline` presses only a cookie box's free choice, by its exact name (Reject all, Only
  necessary, and a few languages); "Reject all and subscribe" and every Accept are left.
- Each `open` is a new Firefox tab (the link arrives as an intent); Back on a tab's first page closes it.
- Modes: Firefox's mode in `[device]` (`org.mozilla.firefox`): off refuses all, read allows `firefox.read` only, ask
  and full allow browsing without an approval per page (pages are read, not changed). The owner's chat only; not for
  watchers.
- Firefox's tip bubbles ("Pop-Up Window", `cfr.dismiss`) are dismissed before a reading. The screen can sleep
  between two commands: every read wakes it, and right after waking the phone shows nothing for a moment, so it is
  read again.
- Ampi Device's check at a point (`at`, and the check before a press) goes on through elements that aren't visible
  themselves, as its screen reading does: a cookie box fixed over a page sits under such a wrapper, and before
  (until the 2 Dec 2026 build) its buttons were listed but couldn't be pressed.
- Mapped on Firefox 160.0.1 (Android 17, 2 Dec 2026) with Wikipedia, DuckDuckGo, the Guardian and Stack Overflow.

### Bot checks, solved by the owner (ops_captcha.py)

Ampi never solves a check (a slider to drag, pictures to pick, a box to press and hold) and never sends one to a
solving service. `device firefox captcha` (`firefox.captcha`) shows the screen with the check live on the owner's own
phone, and what they do there happens on Ampi's phone:

- ampi-tools opens a screen channel on the phone gateway (`{"cmd":"stream","site","source":"phone"}` on its control
  socket; docs/COMPANION.md, Checks to solve). The companion app (0.7 or later) shows a notification; tapping it opens
  the picture with Done and Give up.
- Pictures: Ampi Device's screenshots, 480 px wide at JPEG quality 50 (about 50-80 KB), about two a second while the
  owner's screen shows them, none while a finger moves.
- Touches: the owner's taps, drags and holds, in Ampi's phone's own pixels, become one held gesture (`touch`
  down/move/up: strokes that continue each other, so the finger stays down in between). The touch-down is checked like
  any press (Firefox at that point, not the system's panels); never within 3% of the sides, 4% of the top or 5% of the
  bottom (the system's own gestures). Each part is sent off without waiting for the one before, which ends first; a
  part on its way overlaps the finger's moving, so a drag goes on smoothly with about a second's delay. A finger that
  stays down stays pressed (checked for 4 s).
- It ends when the owner says Done or gives up, after 4 minutes, or when something else than Firefox shows (or a
  guarded screen, a system panel, an address Ampi doesn't open): checked every 2 s. Ten an hour, one at a time.
  Meanwhile every other action on the phone is refused.
- `firefox.captcha` waits up to 95 s (the Bash time limit), then says the stream is still on; `--wait` waits on,
  `--stop` ends it. After Done it reads the page again.
- A source is either Ampi's phone or (later) the server's headless browser; the stream says which, and the app shows
  it. Until then, flows, checkout and sign-in on the server's browser still stop at a check and tell the owner.

## Known limits

- adb gives full control of the phone. On the box only ampihub reaches it (Unix sockets, above). On a separate hub
  computer with the default TCP ports (the setup before the box), adb (5037) and the forward (127.0.0.1:7310) are open
  to every program running there: it should run nothing else.
- On the server, the hub's SSH key can make sockets in world-writable places (/tmp, /dev/shm, /var/tmp) besides
  /run/ampi-device; sticky directories keep it from replacing other users' files.
- A heads-up notification smaller than the status-bar limit can still show in a screenshot; screen reads leave the
  system's windows out entirely.