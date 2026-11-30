# Ampi's phone (Ampi Device)

A separate Android phone that Ampi operates: it reads the screen, opens apps, presses, types and swipes. The phone
decides nothing. The **Ampi Device** app (`device/`) offers a fixed set of abilities; ampi-tools (`ops_device.py`)
decides who may use them, under the same rights, approvals and watchers as every other adapter.

Plan and decisions: the owner's device plan. Version 1: one Android user, Ampi Device as device owner, stock Android,
locked bootloader, no root.

## How it is connected

```
ampi-tools ──(address in [device])──► adb forward ──USB──► Ampi Device app (abstract socket "ampi-device")
```

- The app listens only on an abstract local socket and answers only the shell user (adbd), so only adb over the USB
  cable reaches it. It has no INTERNET permission.
- The home computer runs `adb forward tcp:7310 localabstract:ampi-device` and makes it reachable to ampi-tools (step 2
  of the plan: the hub). For tests on one computer: `address = "tcp:127.0.0.1:7310"`.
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
