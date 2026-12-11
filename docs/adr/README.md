# Architecture decision records

One file per important decision: `NNNN-short-name.md`, numbered in order. When to write one: [AGENTS.md](../../AGENTS.md).
The repository is public: no addresses, names, ids or other details of the owner.

```markdown
# NNNN. The decision, in a few words

- Status: accepted | replaced by NNNN
- Date: YYYY-MM-DD
- Decided by: the owner | an agent (say if the owner hasn't confirmed it)

## Context
What made a decision necessary.

## Decision
What was decided.

## Options not taken
Each with the reason.

## Consequences
What follows, the bad included, and what is still open.
```

| | |
|---|---|
| [0001](0001-dashboard-is-the-owner.md) | The dashboard counts as the owner |
| [0002](0002-personal-info-in-the-dashboard.md) | Personal info is shown and changed in the dashboard |
| [0003](0003-tools-daemon-front-and-executor.md) | The tools daemon splits into a front and an executor (stage 3) |
| [0004](0004-notes-under-the-owners-posts.md) | A watcher may add a note under the owner's own posts |
