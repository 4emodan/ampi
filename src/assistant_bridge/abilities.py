"""A conversation that goes on for days keeps the instructions (skills) it loaded at first, and what it said it can't do.
When they changed since it last heard of it, it is told."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

SKILLS = Path(".claude/skills")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
PROMPT = ("Your abilities are the skills in .claude/skills, and they change: before you say that you can't do something, read "
          "the skill it belongs to. What earlier messages or logs say you can't do may be out of date.")


def current(workspace: Path) -> dict[str, str]:
    """Skill name -> what its instructions are now."""
    out = {}
    try:
        folders = sorted((workspace / SKILLS).iterdir())
    except OSError:
        return out
    for d in folders:
        if NAME_RE.fullmatch(d.name):
            try:
                out[d.name] = hashlib.sha256((d / "SKILL.md").read_bytes()).hexdigest()[:16]
            except OSError:
                continue
    return out


def note(told: dict[str, str] | None, now: dict[str, str]) -> str:
    """For a conversation that goes on. told: what it was last told of (None: from before this was kept)."""
    if told == now or not (told or now):
        return ""
    if told is None:
        what = "Your skills may have changed since this conversation began"
    else:
        parts = [(w, [n for n in names if cond(n)]) for w, names, cond in (
            ("changed", now, lambda n: n in told and told[n] != now[n]), ("new", now, lambda n: n not in told),
            ("removed", told, lambda n: n not in now))]
        what = "Your skills changed since your last turn here: " + "; ".join(f"{w}: {', '.join(x)}" for w, x in parts if x)
    return (f"[From the bridge, not the owner: {what}. Skill text already in this conversation, and anything you said here you "
            "can't do, may be out of date. Before using one of them or saying something can't be done, read its file again "
            "(Read .claude/skills/NAME/SKILL.md).]")
