"""Files from Ampi's workspace attached to Todoist tasks (`todoist attach`): only from the owner's own chat, always approved.

The file is taken in when it is asked for and kept here until the owner answers, so what is uploaded is what was asked for,
whatever happens to the workspace file meanwhile. Nothing of it goes to Todoist before that."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

from . import ops
from .ops import FIELDS, OPS, PRE_RESOLVE, Op, Services, _q, clean, need
from .todoist import ToolError

log = logging.getLogger(__name__)

OP = "todoist.attach"
MAX_FILE = 10 * 1024 * 1024
MAX_REQUEST_BYTES = 12 * 1024 * 1024  # all files of a request (each needs several times its size in memory)
MAX_FILES = 5
MAX_STAGED = 100 * 1024 * 1024
GRACE = 600  # seconds between taking a file in and its request being recorded
TOKEN_RE = re.compile(r"[0-9a-f]{32}")


def _data(v: Any) -> str:
    if not isinstance(v, str) or not v or len(v) > MAX_FILE * 4 // 3 + 4:
        raise ToolError(f"a file of at most {MAX_FILE // 1024 // 1024} MB (and not an empty one)")
    return v


FIELDS["data"] = _data
FIELDS["path"] = ops._text(400, True)


def check(all_ops: list[dict], origin: str) -> None:
    if any("data" in o["args"] and o["op"] != OP for o in all_ops):
        raise ToolError("unknown argument 'data'")
    mine = [o for o in all_ops if o["op"] == OP]
    if not mine:
        return
    if origin != "private":
        raise ToolError("attaching files is only for the owner's own chat")
    if len(mine) != len(all_ops):
        raise ToolError("attaching files is a request of its own")
    if len(mine) > MAX_FILES:
        raise ToolError(f"at most {MAX_FILES} files per request")
    if sum(len(o["args"].get("data") or "") for o in mine) > MAX_REQUEST_BYTES * 4 // 3 + 4 * MAX_FILES:
        raise ToolError(f"at most {MAX_REQUEST_BYTES // 1024 // 1024} MB per request")


def _folder(s: Services) -> Path:
    d = getattr(s, "attach_dir", None)
    if d is None:
        raise ToolError("attaching files isn't set up")
    d.mkdir(mode=0o700, exist_ok=True)
    return d


def _tokens(all_ops: list[dict]) -> list[str]:
    out = []
    for o in all_ops:
        r = o["args"].get("resolved") if o.get("op") == OP else None
        if isinstance(r, dict) and isinstance(r.get("token"), str) and TOKEN_RE.fullmatch(r["token"]):
            out.append(r["token"])
    return out


def drop(s: Services, all_ops: list[dict]) -> None:
    for token in _tokens(all_ops):
        try:
            (_folder(s) / token).unlink(missing_ok=True)
        except OSError:
            log.exception("a kept file couldn't be removed")


def kept_tokens(rows: list[str]) -> set[str]:
    """The files the stored requests (their ops, as JSON text) still wait for."""
    kept: set[str] = set()
    for text in rows:
        kept.update(_tokens(json.loads(text)))
    return kept


def sweep(s: Services, approvals: Any) -> None:
    """Files of requests that were never recorded, expired or were answered."""
    if getattr(s, "attach_dir", None) is None or not s.attach_dir.is_dir():
        return
    approvals.expire()
    sweep_kept(s, kept_tokens([text for (text,) in approvals.db.execute(
        f"SELECT ops FROM approvals WHERE status IN ('pending', 'approved') AND ops LIKE '%\"{OP}\"%'")]))


def sweep_kept(s: Services, kept: set[str]) -> None:
    """The same, with the tokens that are still waited for given (the executor doesn't see the approvals)."""
    if getattr(s, "attach_dir", None) is None or not s.attach_dir.is_dir():
        return
    for f in _folder(s).iterdir():
        try:
            if f.name not in kept and f.lstat().st_mtime < time.time() - GRACE:
                f.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        except OSError:
            log.exception("a kept file couldn't be removed")


def _save(folder: Path, text: str) -> tuple[str, int, str]:
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ToolError("that file came in broken") from None
    if not 0 < len(data) <= MAX_FILE:
        raise ToolError(f"a file of at most {MAX_FILE // 1024 // 1024} MB (and not an empty one)")
    total = len(data)
    for f in folder.iterdir():
        try:
            total += f.lstat().st_size
        except OSError:
            pass  # (removed meanwhile)
    if total > MAX_STAGED:
        raise ToolError("too many files are already waiting for the owner; wait for their answer")
    token = secrets.token_hex(16)
    fd = os.open(folder / token, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return token, len(data), hashlib.sha256(data).hexdigest()


async def _place(s: Services, tid: str) -> dict:
    task = await s.todoist.task(tid)
    s.todoist.forget()  # (is it shared now?)
    p = next((p for p in await s.todoist.projects() if p["id"] == task.get("project_id")), None)
    return {"task": str(task.get("content") or ""), "project_id": task.get("project_id"),
            "project": p["name"] if p else "?", "workspace": bool(p and p.get("workspace_id")),
            "shared": p is None or bool(p.get("is_shared") or p.get("workspace_id"))}


async def _prepare(s: Services, a: dict) -> dict:
    tid, name, path, data = need(a, "id", "name", "path", "data")
    try:
        (name + path).encode()
    except UnicodeEncodeError:
        raise ToolError("the file's name isn't text; rename it") from None
    name = re.sub(r"[/\\]", "_", clean(name))
    if not name.strip(". "):
        raise ToolError("the file needs a name")
    place = await _place(s, tid)
    token, size, sha = await asyncio.to_thread(_save, _folder(s), data)
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return {"resolved": {"id": tid, "name": name, "path": clean(path), "token": token, "size": size, "sha256": sha, "mime": mime,
                         **place}}


def _size(n: int) -> str:
    return f"{n / 1024 / 1024:.1f} MB" if n >= 1024 * 1024 else f"{max(1, n // 1024)} KB"


async def _describe(s: Services, a: dict) -> str:
    r = a["resolved"]
    lines = [f"Attach to “{_q(r['task'], 150)}” (project “{_q(r['project'], 150)}”):",
             f"  “{_q(r['name'], 150)}”, {r['mime']}, {_size(r['size'])}", f"  from “{_q(r['path'], 400)}”"]
    if r["shared"]:
        lines.append("  ⚠ SHARED project: its members will see the file and may be notified")
    return "\n".join(lines)


async def _run(s: Services, a: dict) -> str:
    r = a.get("resolved")
    if not isinstance(r, dict) or not a.get("approval_id"):  # (never without the owner's answer)
        raise ToolError("attaching files needs the owner's approval")
    path = _folder(s) / r["token"]
    try:
        data = await asyncio.to_thread(path.read_bytes)
    except OSError:
        raise ToolError("the file isn't here any more; ask again") from None
    if hashlib.sha256(data).hexdigest() != r["sha256"]:
        raise ToolError("the kept file was changed; nothing was uploaded")
    now = await _place(s, r["id"])
    if now["project_id"] != r["project_id"] or now["shared"] and not r["shared"]:
        raise ToolError("the task was moved, or its project was shared, since you were asked; nothing was uploaded")
    await s.todoist.attach(r["id"], r["name"], r["mime"], data, r["project_id"] if r["workspace"] else None)
    return f"Attached “{_q(r['name'], 150)}” to “{_q(now['task'], 150)}”."


OPS[OP] = Op(OP, True, _run, _describe, "ATTACH FILE")
PRE_RESOLVE[OP] = _prepare
