# Rules for coding agents

Project context: [CLAUDE.md](CLAUDE.md). Run tests with `uv run pytest`.

## Branches and worktrees

- One branch: `main`. Nothing else stays around once its work is merged.
- Work on a side branch goes in a worktree **inside the project**: `git worktree add .worktrees/NAME -b NAME`
  (`.worktrees/` is gitignored). Never as a sibling folder next to the project.
- Once merged into `main`: `git worktree remove .worktrees/NAME` and `git branch -d NAME`.
