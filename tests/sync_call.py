"""Access to the Daemon's calls that are awaits now (they reach the executor), for tests written as plain functions."""
import asyncio


def run(coro):
    """What a test that calls an async Daemon method outside any loop does."""
    return asyncio.run(coro)


def _executor(d):
    return getattr(d.x, "local", d.x)  # (in link mode the executor is the one at the other end)


def places_for(d, origin):
    return _executor(d)._places_for(origin)


def add_places(d, ops, origin):
    _executor(d)._add_places(ops, origin)


def override_mask_obj(d, fn):
    _executor(d)._mask_obj = fn
