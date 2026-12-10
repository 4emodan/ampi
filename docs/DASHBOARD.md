# The dashboard on the web

The hub's pages (overview, abilities, watchers, activity, personal info) at `https://HOST/ampi/`.

- **Signing in:** send `/dashboard` to Ampi in the private chat. The link (`https://HOST/ampi/login?k=...`) works once, for 5 minutes: `/login` answers 303 to `/ampi/#k=...` (the key moves into the fragment, which no server sees, and the page trades it for a session; a wrong or missing key just goes to `/ampi/`). nginx keeps no access log and logs refusals without the request line, so the key stays out of its logs. A session lasts 12 hours at most
  and ends after an hour without use. `/dashboard off` signs out everywhere. Every sign-in is reported in Telegram.
- **Changing:** the dashboard counts as you ([ADR 0001](adr/0001-dashboard-is-the-owner.md)): what you save applies at once and is
  reported in Telegram. Only while `confirm_on_phone` is on do looser settings wait for your approval in Telegram.
- **Answering:** open a request on Pulse to read all of it and answer it. What takes longer than 10 seconds goes on, and its
  result comes in Telegram. Requests from social mode are only in Telegram.
- **Personal info:** Setup › Info shows your entries and changes them ([ADR 0002](adr/0002-personal-info-in-the-dashboard.md)). A
  card's number and CVC can be replaced but are never shown. Closed while `confirm_on_phone` is on.
- **Parts:** nginx (HTTPS) → `ampi-dash` (user `ampidash`, no data, no network) → `ampi-tools`, which checks the session on every
  request and lets that user ask for nothing else.
- **HTTPS:** a Let's Encrypt certificate for the IP address (about 6 days, renewed by `ampi-cert.timer`; Telegram tells you if not).
- **Install:** `CERTBOT_VERSION=5.10.0 bash deploy/install-dash.sh HOST`, remove with `--uninstall`.
