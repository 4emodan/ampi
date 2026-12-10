# Rules for coding agents

Project context: [CLAUDE.md](CLAUDE.md). Run tests with `uv run pytest`.

## Decisions (ADRs)

Write down each important decision as an ADR (architecture decision record) in [docs/adr/](docs/adr/README.md), in the same
commit as the change it is about. Important: it changes security or who may do what, it is hard to reverse, it picks one
of several real options (a library, a protocol, a data format), or the owner decided it. Look there before changing
something an ADR covers. A decision that no longer holds gets a new ADR that replaces the old one; the old one stays.

## Branches and worktrees

- One branch: `main`. Nothing else stays around once its work is merged.
- Work on a side branch goes in a worktree **inside the project**: `git worktree add .worktrees/NAME -b NAME`
  (`.worktrees/` is gitignored). Never as a sibling folder next to the project.
- Once merged into `main`: `git worktree remove .worktrees/NAME` and `git branch -d NAME`.
