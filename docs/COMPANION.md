# Ampi companion (Android app): design

Two jobs, two separate levels of trust, one connection:

1. **Phone actions** that Ampi asks for: notifications, alarms, timers; later geofences, sharing to Ampi, opening
   maps or the dialer. Ampi (the model) decides these, so they are limited to what can't hurt much.
2. **The owner's saved logins**: only the sign-in service asks, the owner confirms with a fingerprint. Ampi can't imitate
   that or see a login.

## Parts

```
phone (Ampi app) ==TLS 1.3, both sides pinned==> ampi-phone gateway (user ampiphone, one public port)
                                                    ^ /run/ampi-phone.sock (group ampiphone-use: only user
                                                    |   ampitools; the caller's uid is checked too)
                                                 ampi-tools: ops phone.* <- `phone` command (Ampi)
owner's PC: companion/build.ps1 = build; scripts/companion.ps1 = install over USB (adb), pair over USB + SSH
root on the server: `ampi-phone offer|code|add|devices|remove|status`
```

### Gateway (`src/ampi_phone/`, Python standard library only, installed root-owned in /usr/local/lib/ampi-phone)

- Socket-activated: systemd (root) owns the public port and the control socket and hands them over. The service has
  no network of its own (`PrivateNetwork`, only AF_UNIX) and may not call connect(), shutdown() or io_uring (the inherited
  listener belongs to the host's network and could otherwise be turned into an outgoing connection). Nobody else can take
  the port while it restarts: the socket stays. The sockets are enabled by the first pairing and disabled when the last
  phone is removed.
- `/etc/ampi-phone/` (root:ampiphone, 0750): server key and certificate (P-256), one file per paired phone. The gateway
  can read its trust list but not change it. `add`/`remove` restart the gateway, which drops every live connection; `remove`
  disconnects before anything else.
- TLS 1.3 only, client certificate required, no session tickets. The trust store holds exactly the paired phones'
  self-signed certificates (partial chain allowed; every phone has its own random subject), and the peer certificate
  must also equal a paired one byte for byte. An outsider reaches OpenSSL's handshake and no code of ours.
- Limits before TLS: 2 handshakes at once per address (/64 for IPv6, all of this machine's own as one) and 48 in all, 5 s
  each, 30 a minute per address. Addresses a paired phone connected from in the last day have wider limits and 16 more
  slots nobody else can take. A flood from many addresses can still delay a phone that comes from a new one
  (or after the gateway restarted: it remembers only while running), and someone behind the same router can use up that
  address's slots. That only delays; it opens nothing.
- Frames: 4-byte big-endian length + UTF-8 JSON object, at most 64 KB, at most 120 a minute from the phone. A malformed
  frame closes the connection; unknown types are ignored.
- The server pings every 170 s; nothing from the phone for 6.5 min, unacknowledged data for 150 s (`TCP_USER_TIMEOUT`), or
  a request without an answer closes the connection. A newer connection from the same phone replaces the older one.
- Own limits, so that a compromised ampi-tools can't flood the phone: known kinds only, 8 KB, 20 a minute, 120 an hour.
- Logs: kinds and outcomes, never titles, texts or labels. Nothing is stored on disk: no queue. An unreachable phone is
  an error ("phone not reachable"), and Ampi then says so in Telegram, which does deliver later.

### Messages

After the handshake the server sends `{"t":"welcome","proto":1,"now":EPOCH}`; the phone counts as connected only then
(TLS 1.3 tells a rejected client so only at its first read). The phone answers `{"t":"hello", ...}`: app version,
Android version, time zone, what is missing (permissions, battery exemption).

Request `{"t":"req","id":ID,"kind":K,"body":{...},"exp":EPOCH}`, answer `{"t":"res","id":ID,"ok":…}`; `ping`/`pong`.
`exp` is server time; the phone measures it with its monotonic clock from the last `now` it got, never with its own
wall clock. A request past `exp` is refused, never done late. Ids are random; a waiting request is sent again on a new
connection, and the phone does a given id only once, but always answers from its stored alarms, never from a cache.

| kind | body | notes |
|---|---|---|
| `notify` | title, text | plain text; the same id never shows twice |
| `alarm.set` | time, date or weekdays, label | answers with the exact moment and the phone's zone; the same kind + time + date/weekdays + label is the same alarm |
| `timer.set` | end (server time), label | |
| `alarm.list` / `alarm.cancel` | - / id | the list includes recent events (rang, stopped, missed, cancelled, undone) |
| `status` | - | |

No answer within 10 s = "unknown: it may or may not have happened; check `phone alarms`".

### ampi-tools: `phone.*`

`phone status | notify TITLE TEXT | alarm TIME [--date D | --days mon,tue] [--label L] | timer 10m [--label L] |
alarms | cancel ID`

- Allow-list in `Daemon.run`: the owner's private chat: yes. Group and forwarded messages: notifications, alarms and
  timers ask the owner, and nothing reaches the phone (or comes back from it) before the owner approves; reads and
  cancelling are refused, and they don't see phone requests in the approvals list. Everything else (watchers old and new, social mode,
  unknown processes) is refused. Watchers report in Telegram; urgent alerts from watchers can come later.
- Cancelling asks the owner too, unless the alarm was set less than an hour ago (a snooze never counts as newly set): a
  tricked Ampi must not be able to silently remove the morning alarm.
- Times become absolute before anyone approves ("timer 10m" = a moment, "07:00" = a date; a group's "07:00" is
  the next one after the request, dated in the phone's zone when the owner approves), and the request expires after 10 minutes.
- One phone change per request; title 80, text 1000, label 60 characters, control and bidi characters removed.
- The phone's warnings are passed on: alarm volume 0, total silence, notifications off, no full-screen permission. The
  phone sends codes for warnings, refusals and events; only words from the server's own list reach Ampi
  (and the alarms' labels, 60 characters each).

### The app (`companion/`, plain Java, no libraries, built with the SDK tools only, no Gradle)

Android 16+ (API 36). Permissions: internet, network state, notifications, exact alarms (`USE_EXACT_ALARM`),
full-screen alarm screen, foreground service (special use; system exempted for ringing), start at boot, vibrate, wake
lock, battery-saver exemption (asked for), fingerprint, hiding overlays. No storage, contacts, location, microphone,
accessibility or notification-reading permission.

- **LinkService**: foreground service (`specialUse`) holding the one connection, on a thread. Reconnects on network
  changes and with back-off (5 s to 15 min, reset only by `welcome`). A wake-up every 15 min
  (`setAndAllowWhileIdle`) closes a connection that has been silent for 4 min (`elapsedRealtime`) and sets every alarm
  again from the file; a due one is handed to Android's alarm clock, which alone may always start the ringing. Each message is handled under a short wake lock. Without the battery exemption this is unreliable: the app says so.
- **TLS**: the server certificate must equal the pinned one (no certificate authorities, no host names); the client key
  (P-256, random subject) is made in the phone's secure hardware and can't be exported. It isn't fingerprint-bound:
  the link must work while the phone is locked.
- **Alarms**: the app's own, `setAlarmClock`, stored in device-protected storage and direct-boot aware, so they ring
  after a reboot before the first unlock. Set again after a reboot, an update, and a time or zone change. More than
  10 min late = a "missed" notification instead of ringing. Rings from a foreground service (`systemExempted`,
  `USAGE_ALARM`) over the lock screen with Stop and Snooze (10 min, stored); stops itself after 10 min ("missed"). A wake lock
  covers the moment between the alarm and the sound. If the file can't be read or is broken, Android's alarm rings anyway.
  The label also shows on the alarm screen while the phone is locked.
  A time that doesn't exist (spring) rings after the jump; one that exists twice (autumn) rings the first time.
- **Every change by Ampi shows a notice** ("Ampi set an alarm: …", "Ampi cancelled …") with Undo (needs unlocking;
  messages can't push these notices out). The phone has its own limits: 50 alarms, 20 set a day, 30 notifications an hour, timers up to 24 h.
- **Notifications**: channels "Ampi", "Alarm changes", "Alarms", "Connection". Hidden on the lock screen by default
  (the owner's lock-screen setting). Tapping opens the app. No links, no system-made actions. At most 20 kept, and the
  answer says so if Android didn't show it.
- Screens: status and what to fix, alarms (delete, test), messages, unpair (needs the screen lock). No WebView,
  `allowBackup=false`, not debuggable; exported: the launcher, the screen a session from Firefox is shared to (it only takes text), and the pairing screen and receiver, which only adb may
  start (`android.permission.DUMP`; an app the owner gave that permission with adb could open the screen too, but can't
  press its buttons).

## Pairing: over the USB cable, nothing on the network

1. `scripts/companion.ps1 -Pair`: the installed app must be byte for byte the one built on this PC; `ampi-phone offer` (over SSH) gives the server's address, port and certificate
   (public data); adb starts the pairing screen with it. Only adb can start that screen; it refuses while paired
   (unpair first, with the screen lock).
2. The owner confirms on the phone; it makes its key and shows a code. The script fetches the phone's *public*
   certificate (the result of a broadcast only adb may send) and hands it to `ampi-phone code`, which computes the code
   on the server from three certificates (gateway, phone, sign-in service): SHA-256 over a versioned transcript; 26 base32
   characters. `add` accepts the phone for both services.
3. The owner compares the codes and confirms on both; `ampi-phone add NAME --code …` accepts the phone.

A lost phone: `ampi-phone remove NAME`.

## Pairing by QR code: through the relay, no cable

When the box has a relay (docs/RELAY.md: `"relay"` and `"box"` in config.json):

1. On the box, as root: `ampi-phone pair NAME`. It shows a QR code in the terminal (dark on light whatever its colours):
   `AMPI3|relay|box id|SHA-256 of the gateway's certificate|one-time ticket`, with the same text under it (the app
   takes it pasted too). It waits 10 minutes for one phone.
2. In the app: **Pair with a QR code** (on its main screen while unpaired). The camera reads the code (`QrDecode`, our
   own decoder: no library, no Google service). The app makes its key, goes through the relay saying `"pair"`, and the
   box's relay link joins it to `ampi-phone pair`'s socket (`/run/ampi-phone-pair`, only root and the relay link's
   group). TLS there is the gateway's own key, pinned by the hash in the QR. The app sends the ticket and its
   certificate; the box answers with the sign-in service's certificate.
3. The phone shows the first ten characters of the pairing code (the same three certificates as over USB). The owner
   **types that code on the box** (the box never shows it: a "yes" to a code the box printed could pair someone else's
   phone that was quicker) and presses **I typed it on the box** on the phone; only then is the phone added
   (`ampi-phone add`'s code). A second phone with the same QR is told the code was used, and the box says so too.

The ticket works for one phone, once; five wrong tickets end it. Someone who saw the QR could at most start a pairing
that then fails: the code the owner types from their own phone isn't the other phone's. Tested: the box's side and the
app's own Java code through the real relay on loopback, and the app's decoder on the box's own QR images. Not yet: the
camera on a phone.

## Saved logins and signing in (phases B and C1)

The owner's logins exist **only on the phone**: the server has neither a key to them nor an encrypted copy. Unlocking one needs
the owner's fingerprint there, every time. `signin test example.com` only tests (nothing of the login is sent); `signin fill`
signs in on the page open in the checkout browser.

```
Ampi -- `signin` --> ampi-tools (signin.test, private chat only) -- /run/ampi-signin.sock -->
  ampi-signin (user ampisignin, no network) -- /run/ampi-phone-vault/vault.sock -->
    ampi-phone gateway: passes bytes  ==a second TLS connection the phone opens==  phone
                  \_______________ TLS 1.3 inside, ampi-signin <-> phone, both pinned _______________/
```

- **On the phone** (`Logins`): one AES-256-GCM key in the secure hardware, a class-3 biometric for every single use, saving
  included: any fingerprint enrolled on the phone (Android can't tell fingers apart, and on phones that have it also strong face
  unlock). A newly added one, none left or no screen lock destroys the key (then the logins are entered again: they belong in
  a password manager too; the app says to look for fingerprints that aren't the owner's first). Bound into every login: its id, sites, label, and the sign-in service it was saved for,
  so re-pairing the phone with another server makes them useless there. Nothing can be shown again. Sites are exact https
  host names (ASCII; `www.` is the same site), up to 5 per login. Refused, on the phone and by ampi-signin: mail and sign-in
  providers, servers and code, password managers, Telegram and Anthropic, banks and payment services (`NOT`, the same list on both
  sides): one of those opens much more than one site, is how Ampi itself is controlled, or is about money.
- **Asking** (`Unlock`, `UnlockActivity`): a notification without the site -> tap -> the screen with the site, which login, and
  "Use fingerprint" / "Refuse". One at a time, 75 s at most (monotonic; 120 s where a code has to be looked up), 6 in 10 minutes, 30 a day for all sites together, saved
  or not; after a refusal none for a minute. What doesn't depend on the site is checked first, and asking for one that isn't saved
  shows a notice: nobody finds out unseen which sites there are. All words are the app's own. While it is open, Ampi's messages, alarms and cancellations are refused
  (`signin_open`); if something rings, the request ends ("interrupted"); while something rings, none starts. When the server or
  the channel goes away, so does the request. Only Refuse is a refusal: a closed or timed-out fingerprint prompt goes back to the
  screen.
- **The channel** (`VaultSession`, `Tls`): the gateway only tells the phone that a channel is wanted (`vault.open` with a
  random number). The phone opens a second connection to the same port, says that number, and inside it starts TLS 1.3 with
  ampi-signin: the phone's certificate is its connection key, the service's is the one fixed while pairing. Nothing is
  looked at before both are proved, so the gateway can neither ask, nor read, nor change anything: it can only not pass it on.
  One request per channel, which must come within 10 s of the handshake; the phone ends a channel after 110 s (155 s for a code)
  whatever arrives.
  One channel at a time, 6 a minute, 40 an hour (both sides count for themselves), 64 KB each way. Unpairing ends it.
- **ampi-signin** (`src/ampi_phone/signin.py`, standard library): socket-activated, only ampi-tools may call it (uid checked), one
  request at a time (others are told "busy" at once, never queued), ends when the command that asked is gone or after 100 s,
  exits when idle. Its own
  key proves who is asking; it opens nothing. Sandbox as the gateway's, plus: of /run it sees only the vault socket and the checkout controller's.
  Journal: outcomes, never sites.
- **ampi-tools** (`ops_signin.py`): the private chat only. Outcomes become words from its own list (and the controller's own
  sentences about a form).

Inside the channel (4-byte length + JSON, 8 KB): `{"v":1,"op":"get","purpose":"test"|"fill","host","wait"}` -> `{"asking":true}`
then `{"ok":true}` (fill: with `user`, `secret` and the login's `hosts`) or `{"ok":false,"error":CODE}`; with `"code":true` also `code`.
`{"v":1,"op":"code","host","wait"}` -> `{"ok":true,"code","hosts"}`. Anything else is answered `unsupported`.

### Checks to solve (app 0.7)

A page Ampi opened on its own phone stopped at a bot check: only the owner solves it, here (docs/DEVICE.md).

- The gateway's control socket takes `{"cmd":"stream","site","source"}` from ampi-tools (uid checked), tells the phone
  `{"t":"stream.open","ch","site","source"}` (only phones whose hello says `"stream": true`), and the phone opens a second
  connection with `{"t":"stream","ch"}`, as for a sign-in channel. Then the gateway passes bytes both ways: 60 MB to the
  phone, 1 MB back, 250 s, one at a time, 10 an hour. No end-to-end key here: what goes through is pictures of Ampi's
  own screen and the owner's touches, nothing of the owner's.
- Inside (4-byte length + JSON): to the phone `{"t":"hello","site","title","source":"phone"|"headless","until"}`,
  `{"t":"frame","w","h","jpg"}` (base64 JPEG, `w`×`h` the source's own pixels; at most 2 MB a frame), `{"t":"note","text"}`
  and `{"t":"end","why"}`; from the phone `{"t":"watching"}` / `{"t":"away"}`, `{"t":"down","x","y"}`,
  `{"t":"move","p":[[x,y,ms],...]}`, `{"t":"up"}`, `{"t":"done"}` and `{"t":"give_up"}`.
- The app (`StreamSession`, `StreamActivity`): a high-priority notification ("Checks to solve") without anything of the
  page; the screen shows the site, the page's title, the time left and the picture, fitted in; one finger only, moves in
  batches of 50 ms. No screenshots of it and no other app's windows over it; the screen stays on. Pictures come only while
  it is open. Its own limit of 10 an hour; unpairing ends it.

### Signing in on a page

Ampi finds the fields and says which is which (`signin fill --user f0:3 --password f0:4 --press f0:5`); everything else happens
without it:

1. ampi-signin asks the checkout controller (`bind_login`; the controller lets this user ask for nothing else): which site is it?
   The answer comes from the page itself: https, the main frame's real host, and the form must be one that signs in there: a real
   password field (exactly one, not `new-password`) with a user name field that looks like one, in the same form, visible, and
   no other fields to fill in (that would be a registration, or a change of the account). A lone password field ("is it really
   you?") counts only as the second page of a sign-in. Never GET (a form that names no method is made POST). Nothing typed into
   that page by Ampi, no captcha, and one sign-in per session.
   The button is pressed only if it is the submit button of that form, says that it signs in and nothing else (a list of whole
   captions), and there is no price, total or payment frame on the page. Any other button is for `checkout submit`, which asks.
2. ampi-signin asks the phone for exactly that host. The caller can't name one. Then it compares what the login is for with where
   the form sends it, and with every site this browser session was on (a page of some other site could still have a hand in it).
3. The login goes ampi-signin -> controller (`fill_login`) only. The controller checks everything again (same document, same
   elements, nothing done in between) and fills in one go; the page's own scripts get no chance in between.
4. From then on user name and password are cut out of everything of the page that the controller answers (as they are, URL- or
   HTML-written; a field the password was put into stays secret even when the page shows it as text). In the owner's account
   almost every button, switch and link that could do something asks them (`checkout submit`); only a list of captions that look
   around doesn't, and other addresses can't be opened. With sign-ins installed, an engine is never used for a second session.

ampi-signin keeps a login only until it was filled in, or 3 minutes from the fingerprint for the second page of the same browser
session, on a host of the same login; then its process ends (Python can't wipe a string, the end of a process does). What the engine and the site's
scripts see can't be limited: it is the site's own page. The site is as honest as the engine that reports it.

Who could do what: the gateway (reached from the internet): delay. ampi-tools, or a tricked Ampi: make the phone ask (limited,
it shows the site), learn whether a login was unlocked, and, when the owner approves, use the signed-in page: a tricked Ampi within
the rules above; ampi-tools itself applies the rules, so a compromised one could do in that account what the session can. ampi-signin or root: get the one login the owner approves, at that moment. Someone with the unlocked phone but not the finger: see sites and labels, delete.

### One-time codes (two-factor)

`signin code --code f0:7 [--press f0:8]`, right after `signin fill`. The owner types the code on the phone (message, email, another
app, backup code), or the phone works it out from an authenticator key saved with the login (`Totp`: optional, in the same encrypted
record, with a fingerprint of its own; the key stays on the phone). Ampi and ampi-tools never see it.

Such codes also confirm payments, new phone numbers and the like, and Ampi may be tricked by a page. So a code goes in only where the
sign-in itself led, without anyone judging what a page says:

- **The controller's chain** (`Session.chain`): `gen` counts everything that is done in a session. A session that begins at a site's start
  page or an address that is plainly its sign-in page (`plain_entry`) has `chain = gen`, and only what belongs to signing in carries it on:
  a link to such a page or a button that opens the sign-in form, a cookie banner, filling the login in, the owner-approved press of that
  form's own button, or of a button or link whose whole caption is a known step ("Send code", "Try another way", …) and that stays on the
  same site with nothing new in its address (5 at most, nothing to pay on the page). After a code was filled in: only its own button, or
  "send a new one". Anything else that was done ends it for that session, also before the sign-in: a site remembers where one wanted to
  go, and may lead there (to a transfer, a settings page) right after it. Nor where the sign-in page's own address leads to such a page.
  What was refused was not done. Codes: 10 minutes, three tries, all in one place.
- Never on a page with a total, a payment frame or a captcha, nor where title, headings, the form, its buttons or its address speak of paying,
  transferring, deleting, a new number or email, a password (`CODE_DANGER`): more of a net than a wall.
- The field must look like one for a code (or 4 to 10 boxes of one character), in the main frame, with nothing else to fill in; the
  form goes where the login's sites are, never with GET.
- **The phone** gives a code only for the login it sent within the last 10 minutes, only for a site of that login, three times at most, not
  after a refusal; the screen says to read the message the code came in. It returns the login's sites, and ampi-signin compares them
  again with where this session was and where the form sends it.
- **Ampi never types into a code's field** (`code_field`, also in `checkout type`, `fill` and `submit --option`; where the page around it
  asks for a code, only into fields that plainly are for something else): it reads the owner's email, where some codes arrive. And a session whose
  page offers to sign out is an account, however that came about (a link from an email, say).
- "Approve it on your other device": Ampi says to open the app, never which number to pick there: a hostile page could make the owner
  approve somebody else's sign-in.

ampi-tools applies the approvals, so a compromised one could press those known steps without asking; it can't get a code anywhere else.

### Your own session from Firefox (Google sign-in, passkeys, anything else)

Google refuses sign-ins in automated and embedded browsers, and passkeys need the owner's device; pretending to be another browser is out.
Instead the owner signs in on the phone, in real Firefox, in whatever way the site wants, and gives Ampi's browser *that one site's*
session for one task:

1. Once: `companion/firefox/build.ps1` packs the extension (a few KB, no background script, no content script, no network: CSP
   `default-src 'none'`); the owner has it signed at addons.mozilla.org ("on your own", not listed) and installs the file. The app makes a
   key pair and a 256-bit secret (Sessions from Firefox); the public key and the secret are shown once and pasted into the extension. With them a
   session can be sealed, none can be opened: that takes the private key, in the phone's secure hardware, with a class-3 biometric every time.
   (Both show a check code of what was pasted: another app may have changed the clipboard on the way.)
2. The owner taps the extension on the site, "Give": Firefox asks for that one site's permission, which is given up again at once. It takes
   the cookies Firefox would send to the page they are on and to `/` there (the host's own and its parents'; no partitioned ones, none from a
   private tab, 80 at most; trackers are left out), **never those that vouch for a person in that browser** (`CLEARANCE`: the known bot-check
   cookies; the controller drops them again). RSA-OAEP wraps a random value, which with the secret makes the AES-256-GCM key; host, time, a random
   id, number and scope are readable but authenticated with it.
3. "Send to the Ampi app" (share sheet) or copy and paste. The app keeps it, still encrypted, in memory, 10 minutes at most, each id once. Any
   app may share a text there: only one sealed with the secret can be opened, so nobody slips in the session of someone else's account. (Whoever
   got the pasted text could: make a new key then. They could still open nothing.)
4. `signin session example.com`: the app shows the host, the number of cookies and the widest name they are for; the fingerprint opens it
   and it goes the way logins go (`{"v":1,"op":"session","host","wait"}` -> `{"ok":true,"host","path","cookies"}`, 60 KB).
5. ampi-signin checks that every cookie is one for that host or its parents; the controller (`fill_session`) opens a new session in a fresh
   engine, sets them (host-only ones without a domain, all only over https, none for pages inside other sites' pages, which a few sites need), looks whether the engine took
   them, opens the page the owner was on, and it is an account from the first moment: the same rules as after a sign-in. Long random HttpOnly values
   are cut out of every answer, and a button or link something was cut out of always asks. No code goes into such a session. It ends with the
   browser session; nobody signs out on the site (that would end it in Firefox, too).

What it costs: for that task the server's browser is signed in without password and second factor. Narrower than a password, but it lives
until the site ends it: only "sign out everywhere" there ends it for sure. The same sites are refused as for logins. Some sites don't accept a
session in another browser or from another address: then that is it. And some, which hand out new tokens all the time, then sign the owner out
in Firefox, too.

### Signing in to an app on Ampi's phone (Instagram, Threads)

Some accounts are used through their own app on Ampi's phone (docs/DEVICE.md). The owner saves that login in the app for **instagram.com**,
alone (a login for that site and others is refused): such a login goes into the apps in `hands.APPS` (Instagram and Threads, both signed
in with an Instagram account) and **never into a browser**; instagram.com stays refused for `signin fill`.

`signin app instagram [--press]` / `signin app-code instagram [--press]`:

1. ampi-tools asks ampi-signin (`{"cmd":"app","app","press"}`); the site comes from the app's name, never from the caller. The owner's phone
   shows "Instagram app on Ampi's phone" and unlocks it with a fingerprint (`{"v":1,"op":"get","purpose":"app","host","app","wait"}`).
2. ampi-signin opens a channel of its own to Ampi Device (`src/ampi_phone/hands.py`, `Vault.java`): TLS 1.3, Ampi Device the client with
   its key in the phone's keystore, ampi-signin the server, **each pinning the other**. Its records travel inside ordinary device requests
   (`{"cmd":"vault","ch","new"?,"tls"}` -> `{"tls"}`) through the hub, adb and the SSH forward, which can only delay or drop them. Inside,
   one frame per channel: `{"op":"fill","app","user","secret","press"}` or `{"op":"code","app","code","press"}`.
3. Ampi Device checks for itself, and refuses with a code (`hands_*` in ops_signin.WORDS) otherwise:
   - the app's package is in front and its **signing certificate** is the maker's (`hasSigningCertificate`); nothing else is drawn over it
     (only the keyboard and thin system bars), and the window doesn't change between steps;
   - no autofill service and a system keyboard (`listeners`); the device-owner policy also sets `DISALLOW_AUTOFILL`, allows only system
     keyboards and an empty Credential Manager allowlist;
   - the form: no WebView or web content, exactly one password field, one other field and one "Log in" button, none of the danger words
     (new password, email, phone number, payment, delete); a login is always pressed at once, so it never waits in a field;
   - a code: within 10 minutes after a login was typed into the same app, no password field, one short single-line or numeric field, and
     the screen speaks of a code.
4. For 30 seconds after a login is typed in, that app is **guarded**: no screenshots, its text fields read as "(hidden)", no taps or
   gestures in it (`guarded`), and then its password field is cleared if it is still there.

Pairing: `sudo ampi-phone hands-pair` on the server. Ampi Device shows a code on Ampi's phone's own screen (`VaultActivity`, FLAG_SECURE;
Ampi can't act in its own app); the owner compares it with the one printed, taps "It matches" there and says yes on the server. Only then
is `/etc/ampi-signin/hands.json` written. The code is over both certificates, so a hub that swapped one would show another.

What remains: Ampi Device is installed by the hub (adb), with its debug key; whoever controls the hub computer could install another one
(it would then need pairing again, which the owner would see). adb over Wi-Fi is plain text: the login never crosses it readable, but
screen contents and gestures do. Ampi's phone must not have the owner's Google account's passwords on it (Google Password Manager offers
them to any app).

### Not yet

Sign-in forms and codes inside frames, several boxes for a code next to a password, links by email as a sign-in (Ampi reads that mail:
never); of a session: what a site keeps in localStorage, sites over several domains. Never a CAPTCHA.

## Order

A. Gateway, `phone` command, app with notifications, alarms, timers, pairing (live). B. Saving and unlocking logins.
C1. Signing in on a page, one-time codes, sessions from Firefox. C2. Lightpanda engine, prepaid bookings. D. Card payments on Lightpanda, confirmed in the app.
Each phase: skeptic review of the plan, build, security and correctness reviews, fixes, then the owner deploys.

## App updates

New versions reach the phone through the server, without a cable:

1. At the PC: raise `versionCode` (and `versionName`) in `companion/AndroidManifest.xml`, then
   `companion\publish.ps1 -Server root@your-server`. It builds a signed release, copies it to the server and runs
   `ampi-phone update APK --code N --name X` there, which keeps it in `/etc/ampi-phone/update/` (`app.apk`, `app.json`
   with size and SHA-256; root-owned, readable by the gateway) and tells the gateway.
2. The gateway offers `{"t":"update",code,name,size,sha256}` to each connected phone whose hello says it can update and
   is older; phones that connect later are offered it on their hello.
3. The app fetches it on a connection of its own (`{"t":"update.get","code"}`; the answer is a frame with the same
   facts, then the file; at most 6 fetches an hour per phone), and keeps it only if the SHA-256 and size match, and
   Android reads it as this app, exactly the offered version, newer than the one running, and signed with the same key.
4. Then a notification: "Ampi app X is ready". Install hands it to Android, which asks once more (and the first time,
   to allow the Ampi app to install apps). The server can offer a file; it can't make the phone take one, and it can't
   make one the phone would take: the signing key never leaves the PC.

The first version with the updater (0.7) is installed by hand, like any reinstall over a cable or from the file.

## Release key

`companion/build.ps1 -Release` signs with a key in `%USERPROFILE%\.ampi-companion` (made on first use, password typed by
the owner). Lose it and the app can only be reinstalled (pair again; saved logins are gone). Someone with that key *and* the unlocked phone on
a cable could install a changed app: keep a copy offline, and switch USB debugging off when not installing.
`build.ps1 -Release -SavePassword` asks for the password once and keeps it next to the key, encrypted for your Windows
account (DPAPI), so `publish.ps1` signs without asking. Anything running as you on that PC can then sign an update
(the owner still taps Install); delete `password.dpapi` to go back to typing it.

## Known limits

- Someone controlling the server can send the phone notifications and alarms, cancel alarms, list them, and read what Ampi
  sends to it (each change still shows its notice).
- Force-stopping the app, or a maker's battery killer, stops the link; `phone status` shows the last contact. Alarms
  already set still ring (unless force-stopped).
- The phone's address is visible to the server; the port answers a TLS handshake to anyone.
