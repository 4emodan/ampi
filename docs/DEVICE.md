# Ampi's phone (Ampi Device)

A separate Android phone that Ampi operates: it reads the screen, opens apps, presses, types and swipes. The phone
decides nothing. The **Ampi Device** app (`device/`) offers a fixed set of abilities; ampi-tools (`ops_device.py`)
decides who may use them, under the same rights, approvals and watchers as every other adapter.

Plan and decisions: the owner's device plan. Version 1: one Android user, Ampi Device as device owner, stock Android,
locked bootloader, no root.

## How it is connected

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
- One JSON line per request, one back: `state`, `apps`, `stop`, `layout`, `at`, `screenshot`, `tap`, `swipe`, `act`,
  `key`, `open`, `remove`. Refusals are codes, which ampi-tools turns into fixed words.

## The app's own rules (whatever it is asked)

- Stopped: its notification's **Stop Ampi** (or `device stop` from the owner's chat) stops everything but `state`.
  Only a tap on the phone, **Let Ampi control again**, starts it again.
- Every action names its app. The window at that point must belong to it, and the label there must be the one shown
  (`expect`), or nothing happens.
- It never acts in Ampi Device itself, never removes system apps, and doesn't declare itself an accessibility tool:
  what apps mark as sensitive stays hidden from it.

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
- Back and Home always work (leaving is never a way in). Removing an app always asks.
- **guard**: Telegram on the phone is signed in as the owner, so a press on an Approve button in Ampi's own chat would
  count as theirs. Whenever a Telegram app shows a title (top fifth of the screen) equal to one of these names, or
  containing the @username, nothing is read or touched and Back is pressed. Without names, Telegram can't be used.
  Still to come: approvals that matter confirmed with a fingerprint on the owner's own phone (device plan, part 6).

## Setting up a phone (or the emulator)

1. Factory reset; skip every account during setup (device owner needs a phone without accounts).
2. Developer options → USB debugging on; connect it to the home computer.
3. Build and install: `device\build.ps1`, then `adb install -t -r device\out\ampi-device-debug.apk`.
4. `adb shell dpm set-device-owner app.ampi.device/.Admin`. (On Google APIs emulator images this can claim there are
   accounts when there are none; there `adb root`, `dpm remove-active-admin app.ampi.device/.Admin`, run it again, then
   `adb unroot`.)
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

## Known limits

- The hub computer: adb's forward (127.0.0.1:7310) and adb itself (5037) give full control of the phone to anything
  running there. It should be a single-user machine that runs nothing else.
- On the server, the hub's SSH key can make sockets in world-writable places (/tmp, /dev/shm, /var/tmp) besides
  /run/ampi-device; sticky directories keep it from replacing other users' files.
- A heads-up notification smaller than the status-bar limit can still show in a screenshot; screen reads leave the
  system's windows out entirely.