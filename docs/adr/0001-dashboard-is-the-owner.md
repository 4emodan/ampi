# 0001. The dashboard counts as the owner

- Status: accepted
- Date: 2026-12-10
- Decided by: the owner; the exception for `confirm_on_phone` was added by an agent

## Context

The dashboard applied stricter settings at once, but anything looser became a request to approve in Telegram, and Ampi's
own requests could only be answered in Telegram. The owner saw a new watcher waiting on the dashboard and could neither
read it in full nor approve it there.

## Decision

Whoever is signed in to the dashboard is the owner and may change anything it offers.

- Their edits apply at once, looser ones too. Each is reported in Telegram, with what changed.
- Ampi's requests can be read in full and answered there, with the buttons they have in Telegram. High risk still asks
  twice. The answer goes through the same `decide` as a tap in Telegram, with all its checks.
- **Exception:** while `[device] confirm_on_phone` is on, looser edits ask in Telegram as before, and approving needs the
  fingerprint. That setting is for an owner whose Telegram is signed in on Ampi's phone. The sign-in link comes through
  Telegram, so Ampi could otherwise open the dashboard herself and approve her own requests. With the setting off, Ampi
  isn't allowed to use Telegram on her phone.

## Options not taken

- Approving on the dashboard only with the owner's fingerprint on their phone. Postponed: the owner wants to think it
  through. It may come back as an option.
- Keeping approvals in Telegram only: the dashboard shows what waits but is a dead end.

## Consequences

- An open dashboard session is now as powerful as the owner's Telegram: it can approve purchases, messages and watchers.
  What protects it: a link that works once and for 5 minutes, sessions of at most 12 hours (one hour without use), the
  report of every sign-in and change, and `/dashboard off`.
- Requests about personal info and from social mode are still only in Telegram: the pages never show their content.
  (Personal info: changed by [ADR 0002](0002-personal-info-in-the-dashboard.md).)
- A request answered in the dashboard keeps its buttons in Telegram; a tap there says it was already answered.
- The older pages (the hub over SSH, dash.py) apply edits at once too, but can't answer requests.
