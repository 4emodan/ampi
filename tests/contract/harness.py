"""Helpers of the contract tests (see conftest.py for the fixtures): wait_until, Proc, ContractEnv, Targets."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
REPO = TESTS.parent
FAKES = HERE / "fakes"
FAKE_BIN = FAKES / "bin"
SD_ACTIVATE = FAKES / "sd_activate.py"
FAKE_CLAUDE = [sys.executable, str(TESTS / "fake_claude.py")]

DEFAULT_TIMEOUT = 60  # seconds, per contract test (pytest-timeout); `slow` tests get SLOW_TIMEOUT
SLOW_TIMEOUT = 180


# --- waiting ----------------------------------------------------------------------------------------------------

def wait_until(predicate: Callable[[], object], timeout: float = 10.0, what: str = "the condition", interval: float = 0.02):
    """Polls until predicate() is truthy and returns its value; AssertionError on the deadline. Never a fixed sleep."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout:g} s waiting for {what}")
        time.sleep(interval)


# --- processes --------------------------------------------------------------------------------------------------

class Proc:
    """A process under test: its output goes to files (so a full pipe never blocks it), it leads its own process group."""

    def __init__(self, name: str, argv: list[str], env: dict[str, str], cwd: Path, log_dir: Path, stdin: bool = False,
                 pass_fds: tuple[int, ...] = ()):
        self.name, self.argv = name, argv
        self.stdout_path, self.stderr_path = log_dir / f"{name}.out", log_dir / f"{name}.err"
        self._out, self._err = open(self.stdout_path, "wb"), open(self.stderr_path, "wb")
        self.popen = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                                      stdout=self._out, stderr=self._err, start_new_session=True, pass_fds=pass_fds)
        self.pid = self.popen.pid

    # reading
    def stdout_text(self) -> str:
        return self.stdout_path.read_text("utf-8", "replace")

    def stderr_text(self) -> str:
        return self.stderr_path.read_text("utf-8", "replace")

    def stderr_tail(self, lines: int = 60) -> str:
        return f"$ {shlex.join(self.argv)}\n" + "\n".join(self.stderr_text().splitlines()[-lines:])

    def alive(self) -> bool:
        return self.popen.poll() is None

    # waiting
    def wait_for(self, predicate: Callable[[], object], timeout: float = 10.0, what: str = "the condition"):
        """Like wait_until, but fails at once (with the exit code and stderr) if the process has exited meanwhile."""
        def check():
            value = predicate()
            if not value and self.popen.poll() is not None:
                raise AssertionError(f"{self.name} exited with {self.popen.returncode} while waiting for {what}\n"
                                     + self.stderr_tail())
            return value
        try:
            return wait_until(check, timeout, what)
        except AssertionError as e:
            raise AssertionError(f"{e}\n--- {self.name} stderr (tail) ---\n{self.stderr_tail()}") from None

    def wait_socket(self, path: Path | str, timeout: float = 10.0) -> None:
        """Until a Unix socket answers connect() at `path`."""
        def up() -> bool:
            if not os.path.exists(path):
                return False
            with socket.socket(socket.AF_UNIX) as s:
                try:
                    s.connect(str(path))
                except OSError:
                    return False
            return True
        self.wait_for(up, timeout, f"{path} to accept connections")

    def wait_stderr(self, pattern: str, timeout: float = 10.0) -> re.Match:
        """Until a line of stderr matches the regular expression (searched in the whole text)."""
        return self.wait_for(lambda: re.search(pattern, self.stderr_text(), re.MULTILINE), timeout, f"stderr /{pattern}/")

    def wait_exit(self, timeout: float = 10.0) -> int:
        try:
            return self.popen.wait(timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"{self.name} did not exit within {timeout:g} s\n{self.stderr_tail()}") from None

    # stopping
    def stop(self, timeout: float = 5.0) -> int:
        """SIGTERM, then SIGKILL after `timeout`; returns the exit code (negative: killed by that signal)."""
        if self.alive():
            self.popen.send_signal(signal.SIGTERM)
            try:
                self.popen.wait(timeout)
            except subprocess.TimeoutExpired:
                self.popen.kill()
                self.popen.wait()
        return self.popen.returncode

    def cleanup(self) -> None:
        self.stop()
        try:
            os.killpg(self.pid, signal.SIGKILL)  # whatever it started and left behind
        except (ProcessLookupError, PermissionError):
            pass
        self._out.close()
        self._err.close()
        if self.popen.stdin:
            self.popen.stdin.close()


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ContractEnv:
    """One test's world: a temporary root on the Linux filesystem and the minimal environment processes get."""

    def __init__(self, root: Path, python_dir: str):
        self.root = root
        self.root.mkdir()
        self.home = root / "home"
        self.runtime_dir = root / "run"
        self.logs = root / "logs"
        for d in (self.home, self.runtime_dir, self.logs):
            d.mkdir()
        self.procs: list[Proc] = []
        self.systemctl_map = root / "systemctl.json"
        self.adb_state = root / "adb-state.json"
        self.adb_log = root / "adb.log"
        self.claude_log = root / "claude_calls.jsonl"
        self.set_systemctl({})
        proxy = f"http://127.0.0.1:{_closed_port()}"  # nothing listens there: a stray request fails at once
        self.base_env: dict[str, str] = {
            "PATH": os.pathsep.join([str(FAKE_BIN), python_dir, "/usr/local/bin", "/usr/bin", "/bin"]),
            "HOME": str(self.home),
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "RUNTIME_DIRECTORY": str(self.runtime_dir),
            "HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "ALL_PROXY": proxy,
            "http_proxy": proxy, "https_proxy": proxy, "all_proxy": proxy,
            "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
            "FAKE_CLAUDE_LOG": str(self.claude_log),
        }
        # Only for processes that run the fake systemctl or adb: kept out of base_env, so claude runs' env_names stay clean.
        self.fake_tool_env: dict[str, str] = {
            "AMPI_CT_SYSTEMCTL_MAP": str(self.systemctl_map),
            "AMPI_CT_ADB_STATE": str(self.adb_state),
            "AMPI_CT_ADB_LOG": str(self.adb_log),
        }

    def sock(self, name: str) -> Path:
        """A socket path under the root (a Unix socket path must stay under about 107 bytes)."""
        path = self.root / name
        assert len(str(path)) < 100, f"socket path too long for AF_UNIX: {path}"
        return path

    def env(self, **extra: str | None) -> dict[str, str]:
        """The minimal environment plus `extra` (a value of None removes a name)."""
        env = dict(self.base_env)
        for name, value in extra.items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = str(value)
        return env

    def start(self, argv: list[str], name: str, env: dict[str, str] | None = None, cwd: Path | None = None,
              stdin: bool = False, pass_fds: tuple[int, ...] = ()) -> Proc:
        """Starts a process (cwd: the root by default; env: self.env() by default). It is stopped when the test ends."""
        proc = Proc(f"{len(self.procs):02d}-{name}", list(argv), self.env() if env is None else env, cwd or self.root, self.logs,
                    stdin, pass_fds)
        self.procs.append(proc)
        return proc

    def set_systemctl(self, pids: dict[str, int]) -> None:
        """The fake systemctl's answers {unit: MainPID}; may be called while processes run."""
        tmp = self.systemctl_map.with_suffix(".tmp")
        tmp.write_text(json.dumps(pids))
        tmp.replace(self.systemctl_map)

    def set_adb_state(self, **state) -> None:
        """Writes the fake adb's phone (keys in fakes/bin/adb's docstring); unnamed keys keep their defaults."""
        self.adb_state.write_text(json.dumps(state))

    def adb_state_now(self) -> dict:
        return json.loads(self.adb_state.read_text())

    def adb_calls(self) -> list[list[str]]:
        """Every adb call so far, as argv lists (without the program name), in order."""
        if not self.adb_log.exists():
            return []
        return [json.loads(line)["argv"] for line in self.adb_log.read_text().splitlines()]

    def claude_calls(self) -> list[dict]:
        """The fake claude's log lines (args, prompt, cwd, origin, env_names, script ...), in order."""
        if not self.claude_log.exists():
            return []
        return [json.loads(line) for line in self.claude_log.read_text().splitlines()]

    def claude_started(self) -> list[int]:
        """The pids of fake claude runs that have started (logged before they read their prompt), in order."""
        path = self.claude_log.with_name(self.claude_log.name + ".started")
        if not path.exists():
            return []
        return [json.loads(line)["started"] for line in path.read_text().splitlines()]

    @property
    def fake_claude(self) -> list[str]:
        return list(FAKE_CLAUDE)

    def activated(self, socket_path: Path | str, argv: list[str]) -> list[str]:
        """argv wrapped so the process gets a listening socket on fd 3 (LISTEN_FDS/LISTEN_PID), as systemd would."""
        return [sys.executable, str(SD_ACTIVATE), "--socket", str(socket_path), "--", *argv]

    def cleanup(self) -> None:
        for proc in reversed(self.procs):
            proc.cleanup()


# --- targets ----------------------------------------------------------------------------------------------------

def install_dash(dest: Path) -> Path:
    """The installed layout (deploy/install-dash.sh): dash.py with static/ beside it. Returns dash.py's path."""
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "src" / "ampi_dash" / "dash.py", dest / "dash.py")
    shutil.copytree(REPO / "src" / "ampi_tools" / "hub_static", dest / "static", dirs_exist_ok=True)
    return dest / "dash.py"


@dataclass(frozen=True)
class Targets:
    bridge: list[str]
    tools: list[str]  # (serve is part of the command)
    dash: list[str]
    adb_service: list[str]


