# The Ampi relay

A box at home has no public address. The relay is one small public service that joins a phone's connection to its
box's, for every Ampi box. Plan: the owner's device plan, part 9.5.

```
companion app ──TLS──►  Ampi relay  ◄──TLS── ampi-relay-box on the box (connects out, stays connected)
      \_____________ mutual TLS inside: the phone and the box's phone gateway, both pinned at pairing ____________/
```

## What it can and can't do

- **The relay only passes bytes.** Inside runs the same TLS 1.3 as without a relay: the phone's certificate and the
  gateway's, both fixed while pairing (docs/COMPANION.md). The relay can't read, change or fake anything. It can refuse
  or delay. Sign-ins are sealed once more inside that (the sign-in channel).
- **It learns:** which box id a phone asks for, when, and how many bytes. It keeps the box ids with a SHA-256 of each
  box's key, nothing else. Its log is counts, once an hour; never addresses.
- **An unknown box id and a box that is offline get the same answer**, so nobody learns which ids exist.
- **A box key** lets something be that box at the relay: it then gets the phone's connections, and the pinned TLS
  inside refuses it. A stolen key means: refusals and delays, never content. `ampi-relay remove ID` ends it at once.

## Limits

| | |
|---|---|
| per address (IPv6: per /64) | 8 connections in setup at once, 60 a minute |
| all at once | 1024 connections |
| per box | 8 joined phones, 4 waiting; 256 KB/s both ways together (2 MB burst) |
| a phone waits for its box | 10 s |
| a joined pair with nothing either way | ends after 15 minutes (the app pings every 170 s) |
| a box that says nothing | dropped after 200 s (the relay pings every 60 s, the box answers) |

## Protocol

TLS (the relay's public certificate, checked by name like any website), then one JSON line from the client and one back:

| who | says | gets |
|---|---|---|
| box | `{"v": 1, "box": ID, "key": KEY}` | `{"ok": true}`, then `{"open": TICKET}` and `{"ping": T}` lines (it answers each ping) |
| box, per phone | `{"v": 1, "box": ID, "key": KEY, "ticket": T}` | `{"ok": true}`, then the phone's bytes |
| phone | `{"v": 1, "phone": ID}` | `{"ok": true}`, then the box's bytes; or `{"ok": false, "code": "offline" \| "busy"}` |

## Code

- `src/ampi_relay/relay.py`: the relay (standard library), and `ampi-relay add | remove | list` for its boxes.
- `src/ampi_relay/box.py`: the box's side: one control connection, and one more per phone, joined to the gateway's
  relay socket (`ampi-phone-relay.socket`). It holds the box key; the gateway itself stays without network.
- The gateway (`src/ampi_phone/gateway.py`): phones through that socket count as one sender in its limits, known
  from the start.
- The companion: `Relay.java`. Pairing (`ampi-phone offer`) passes the relay's address and the box id when the
  gateway's `config.json` has `"relay"` and `"box"`.

## Setting it up

**The relay** (a small VPS; the owner's):
1. A name pointing at it, and its certificate (certbot, already approved). Group `ampirelay-cert` may read the
   certificate's files.
2. `/usr/local/lib/ampi-relay/`: `src/ampi_relay` and `deploy/ampi-relay-run.py` as `run.py`, root-owned.
   `deploy/ampi-relay.service` with the name filled in. Port 443 open.
3. For each box: `python3 -I /usr/local/lib/ampi-relay/run.py add home`. It prints the id and the key once.

**The box:**
1. The same code in `/usr/local/lib/ampi-relay/`; user `ampirelay`; `/etc/ampi-relay/box.toml` from
   `deploy/relay-box.toml.example`, the key in `box.key` (root:ampirelay 0640).
2. `deploy/ampi-phone-relay.socket` and `deploy/ampi-relay-box.service`, and a drop-in for `ampi-phone.service` that
   hands the gateway that socket too (`[Service]` `Sockets=ampi-phone-relay.socket`: the list adds up). In
   `/etc/ampi-phone/config.json`:
   `"relay": "relay.example.net:443", "box": "ID"`.
3. Pair the phone again (`ampi-phone offer`): it then connects through the relay. The public port in
   `ampi-phone.socket` can go.

## Tested

- `tests/test_relay.py`: the relay, the box's link and the real gateway on loopback with real TLS: a paired phone
  connects and answers; a stranger's certificate gets through the relay but not the gateway; unknown boxes look
  offline; a wrong box key is refused; tickets can't be guessed into; quiet pairs end; the limits.
- **The companion's own `Relay.java`** (run with the JDK) through the relay and the box link to a server with the
  gateway's TLS: frames up to 60 KB both ways, and the words for a box that isn't there.
- Not yet: on a phone (Android's TLS library, Conscrypt, under the same code), on a VPS, under systemd.

## Not done

- Pairing by QR code (plan 9.5): pairing still goes through adb from a computer.
- Waking the phone by push (Firebase): the app keeps its connection, as now.
