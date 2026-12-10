# 0003. The tools daemon splits into a front and an executor (stage 3)

- Status: accepted
- Date: 2026-12-10
- Decided by: the owner decided to go to stage 3 without a week's run of stage 2; D1, D2 and D3 below were decided by an
  agent, and the owner hasn't confirmed them

## Context

Stage 3 of the Rust rewrite moves the tools daemon's generic rules (who is asking, modes, caps, approvals, the keeper,
the hub's and the dashboard's commands) to Rust and leaves every integration in Python. The design is in
[docs/rust/stage3-tools-front.md](../rust/stage3-tools-front.md); this record keeps the three decisions in it that differ
from the plan, because they are hard to reverse once the Rust front exists. The plan had a private socket that accepts
only the front's MainPID, a data file of per-op facts that both halves read, and a cached MainPID of the bridge.

## Decision

- **D1. The front starts the Python executor as its child, over a socketpair.** The front is the unit's main process and
  hands the executor one end of the pair as its stdin. There is no private socket, nobody else can connect, and the two
  share their fate: if either dies the unit restarts and `Approvals.recover` marks what was running as unknown. A closed
  link is never turned into an error value for a request, because a "failed" row for something that may have happened is
  worse than none.
- **D2. The per-op facts come from the executor's first message (`hello`), not from a data file.** The tables are assembled
  while the modules load, so a file would be a second copy that can be forgotten. A snapshot test makes every change of the
  facts visible in review. The front refuses to start on an unknown protocol number or a malformed table, and refuses an
  op that isn't in the table.
- **D3. The bridge's MainPID is looked up for every admin command**, as today: one `systemctl show` each. A cache would
  still match a live process that is no longer the unit's main process.

## Options not taken

- A private socket that accepts only the front's MainPID, with a cache keyed by pid and start time (D1): more machinery
  to reach the same thing, and a window in which another process of the same user could be taken for the front.
- Running the executor as its own unit (D1): two restarts, two limits, and a state in which one half is up without the
  other.
- A shared data file of op facts (D2): see above.
- A cache of the MainPID (D3): it saves a few milliseconds and can accept a process that has stopped being the bridge.

## Consequences

- One unit, one restart and one memory limit; the switch to the Rust front is one drop-in, as for the bridge.
- A new integration is Python only: no row to add anywhere in Rust. An op that *watchers* may use as a write also needs a
  row in `watch-spec` (compiled into Rust) and a rebuild, as since stage 2.
- Every call that was a plain function call is now a call that can suspend, so the front checks again where it counts:
  the rules R1 to R5 of the design (section 3). In a few races this is stricter than today's code, never looser.
- What the owner's dashboard adds (ADR [0001](0001-dashboard-is-the-owner.md), [0002](0002-personal-info-in-the-dashboard.md))
  follows the same split: the vault, the Maps lookup and the secrets stay in the executor, so a card's number and CVC
  never cross the link towards the front.
- Still open: how long the front should wait for a hung executor. Only `device.quiet` has a limit so far (2.5 s from the
  request's arrival, because the bridge gives up after 3 s).
