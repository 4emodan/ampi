# 0002. Personal info is shown and changed in the dashboard

- Status: accepted
- Date: 2026-12-10
- Decided by: the owner; that a card's number and CVC never come out, and the `confirm_on_phone` exception, by an agent

## Context

Personal info (the owner, places, cards, notes) could be changed only on the server, or for places in the address book over SSH.
The web dashboard left it out on purpose, and left out Ampi's requests about it. [ADR 0001](0001-dashboard-is-the-owner.md)
made the dashboard count as the owner, and the owner asked for personal info there too.

## Decision

- Setup › Info shows every entry in full and can add, change, rename and delete it. It applies at once.
- A card's number and CVC can be replaced but never come out of the tools service: the page gets the last four digits.
- The notice in Telegram names the entry and the fields, never their values: the chat keeps its history.
- Ampi's requests about personal info are shown and answered in the dashboard like the others.
- A new address gets its location from Google Maps, unless the owner typed one.
- **Exception:** while `[device] confirm_on_phone` is on, the page is closed and those requests stay in Telegram, for the
  reason in ADR 0001: Ampi might be the one who opened the dashboard.

## Options not taken

- Masked values with a "show" button: the owner edits what they see, and one more press protects nothing.
- Leaving cards to the server: it's the entry that changes most often (virtual cards), and what goes in is sent over HTTPS to
  the same server that stores it.

## Consequences

- An open dashboard session now reads the owner's address, phone and notes. What protects it is listed in ADR 0001.
- These values pass through nginx and `ampi-dash`, which keep and log neither bodies nor replies. Pages are `no-store`.
- Social-mode requests are still only in Telegram.
- The address book over SSH stays for now; it does less than this page.
