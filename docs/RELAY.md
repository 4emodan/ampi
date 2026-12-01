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
- **It learns:** which box id a phone asks for, when, and how many bytes; and, like any server, the addresses phones
  and boxes connect from (a box's is its home's, a phone's says roughly where it is). From sizes and timing one can
  tell an approval from a sign-in. It keeps the box ids with a SHA-256 of each box's key, nothing else. Its log is
  counts, once an hour, without addresses. Whoever runs the relay can see addresses while it runs.
- **An unknown box id and a box that is offline get the same answer**, so nobody learns which ids exist.
- **A box id is a secret** (like an address one doesn't publish, not like a password): it isn't needed to read
  anything, but someone who has it can occupy that box's slots at the relay (8 phones) and so keep its owner's phone
  out for a while. It is in the pairing offer and on the phone; nowhere else. A phone token per phone would close this:
  not done yet.
- **A box key** lets something be that box at the relay: it then gets the phone's connections, and the pinned TLS
  inside refuses it. A stolen key means: refusals and delays, never content. `ampi-relay remove ID` ends it at once.

## Limits

| | |
|---|---|
| per address (IPv6: per /56) | 8 connections in setup at once, 60 a minute (phones behind one carrier address share it) |
| all at once | 1024 connections, 128 of them only for addresses a box signed in from in the last day |
| addresses remembered | 20 000; beyond that the oldest are forgotten (nobody is refused for it) |
| per box | 8 phones joined or waiting together, at most 4 waiting; 256 KB/s both ways together (2 MB burst) |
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
| phone, pairing | `{"v": 1, "phone": ID, "pair": true}` | the same; the box joins it to `ampi-phone pair` instead of the gateway |

## Code

- `src/ampi_relay/relay.py`: the relay (standard library), and `ampi-relay add | remove | list` for its boxes.
- `src/ampi_relay/box.py`: the box's side: one control connection, and one more per phone, joined to the gateway's
  relay socket (`ampi-phone-relay.socket`). It holds the box key; the gateway itself stays without network.
- The gateway (`src/ampi_phone/gateway.py`): phones through that socket count as one sender in its limits, known
  from the start.
- The companion: `Relay.java` (the relay's TLS: its name checked by Android's hostname verifier too), then the
  gateway's TLS as an engine over its streams (`Tls.java`, `Conn.java`): an SSLSocket on top of another would, on
  Android, use the TCP socket's file descriptor underneath and skip the relay's TLS. Pairing (`ampi-phone offer`) passes the relay's address and the box id when the
  gateway's `config.json` has `"relay"` and `"box"`.

## On the current server (until it has its own)

The owner's decision of 1 Dec: the relay runs on the present server for now. `deploy/install-relay.sh`:
- `relay HOST [PORT]`: port **8443** (443 is the dashboard's), with **the dashboard's IP-address certificate** (a
  second one for the same address, renewed every few days too, would run into Let's Encrypt's limit of 5 a week). A
  deploy hook copies it to `/etc/ampi-relay/tls` for group `ampirelay-cert` after each renewal; the relay rereads it
  within an hour. The price: the relay's process holds the dashboard's TLS key, so a break-in there could pose as the
  dashboard to someone it can also intercept. No domain needed: Android and Python check an IP address in a
  certificate like a name. Port 8443 opened in ufw.
- `box [NAME]`: this server as a box of that relay too, until the home box exists: the box's key, `box.toml`, the
  gateway's relay socket and `"relay"`/`"box"` in its config.json. Needs install-phone.sh of the same checkout.
- `--uninstall` removes both (the certificate's folder stays).

Moving the relay later: a new address means pairing the phones again (the relay's address is in the pairing).
Pairing a phone (by QR code too) still opens the gateway's public port as before (`ampi-phone add`); once every phone
goes through the relay, that port can be closed by hand: not automated yet.

## Setting it up

**The relay** (a small VPS; the owner's):
1. A name pointing at it, and its certificate (certbot, already approved). certbot keeps `live/` and `archive/` for
   root only: a deploy hook (`/etc/letsencrypt/renewal-hooks/deploy/ampi-relay`) gives group `ampirelay-cert` read
   access to that name's two directories and files after every renewal (`chgrp -R ampirelay-cert …; chmod g+rx` on
   the directories, `g+r` on the files), and the relay picks the new files up within an hour.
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
- **The companion's own code** (`Relay.java` and `Tls.java`, run with the JDK) through the relay and the box link to a
  server with the gateway's TLS: frames up to 60 KB both ways, the words for a box that isn't there, and a relay
  reached under another name than its certificate's is refused.
- Not yet: on a phone (Android's TLS library, Conscrypt), on a VPS, under systemd.

## Not done

- Waking the phone by push (Firebase): the app keeps its connection, as now.
