"""The contract tests' fixtures (docs/rust/stage0-contract-harness.md); the helpers are in harness.py.

Black-box tests: each process under test is started as a subprocess from a command chosen by an environment variable
(Python today, Rust later) and talks to fakes only through sockets, HTTP, argv, environment and files. Linux only.

What a test uses:
    ct              the per-test environment: ct.root, ct.env(), ct.start(), ct.set_systemctl(), ct.fake_claude ...
                    (ct.env(**ct.fake_tool_env) for a process that runs the fake systemctl or adb)
    targets         the commands of the four processes (AMPI_CT_BRIDGE, _TOOLS, _DASH, _ADB_SERVICE)
    tg              the fake Telegram Bot API (https, trusted through SSL_CERT_FILE, already in ct's environment)
    tools_sock      the fake tools daemon socket at ct.root/"tools.sock"
    device_agent    the fake Ampi Device socket at ct.root/"device.sock"
and, from contract/harness.py, wait_until() and Proc; the fakes' classes are in fakes/ (import contract.fakes.telegram_api ...).
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from contract.harness import DEFAULT_TIMEOUT, HERE, SLOW_TIMEOUT, ContractEnv, Targets, install_dash


# --- collection: Linux only, a timeout on everything --------------------------------------------------------

def _ours(item: pytest.Item) -> bool:
    return HERE in item.path.resolve().parents


def pytest_collection_modifyitems(config, items):
    skip = pytest.mark.skip(reason="contract tests start Linux processes and Unix sockets (run them in WSL or on Linux)")
    for item in items:
        if not _ours(item):
            continue
        if sys.platform != "linux":
            item.add_marker(skip)
        elif item.get_closest_marker("timeout") is None:
            item.add_marker(pytest.mark.timeout(SLOW_TIMEOUT if item.get_closest_marker("slow") else DEFAULT_TIMEOUT))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """A failed test shows the stderr tail of every process it started."""
    report = yield
    ct = item.funcargs.get("ct") if hasattr(item, "funcargs") else None
    if ct is not None and report.when == "call" and report.failed:
        for proc in ct.procs:
            if proc.stderr_text() or proc.popen.returncode not in (None, 0):  # (a quiet, clean process has nothing to say)
                report.sections.append((f"stderr of {proc.name} (tail)", proc.stderr_tail()))
    return report


@pytest.fixture
def ct(tmp_path):
    env = ContractEnv(tmp_path / "ct", str(Path(sys.executable).parent))
    yield env
    env.cleanup()



@pytest.fixture(scope="session")
def targets(tmp_path_factory) -> Targets:
    """The commands to start each process, from AMPI_CT_BRIDGE / _TOOLS / _DASH / _ADB_SERVICE (shlex-split) or the
    Python ones. The dash default runs a copy of dash.py with static/ beside it, as installed."""
    def pick(var: str, default) -> list[str]:
        value = os.environ.get(var)
        return shlex.split(value) if value else default()

    return Targets(
        bridge=pick("AMPI_CT_BRIDGE", lambda: [sys.executable, "-m", "assistant_bridge.main"]),
        tools=pick("AMPI_CT_TOOLS", lambda: [sys.executable, "-m", "ampi_tools.server", "serve"]),
        dash=pick("AMPI_CT_DASH", lambda: [sys.executable, "-I", str(install_dash(tmp_path_factory.mktemp("dash") / "lib"))]),
        adb_service=pick("AMPI_CT_ADB_SERVICE", lambda: [sys.executable, "-m", "ampi_hub.service"]),
    )


# --- fakes ------------------------------------------------------------------------------------------------------

@pytest.fixture(scope="session")
def tg_cert(tmp_path_factory):  # -> contract.fakes.telegram_api.Tls: the CA (trusted), the leaf and its key (presented)
    from contract.fakes.telegram_api import make_cert
    try:
        return make_cert(tmp_path_factory.mktemp("tls"))
    except (RuntimeError, subprocess.CalledProcessError) as e:
        pytest.skip(f"no certificate for the fake Telegram API: {e}")


@pytest.fixture
def tg(ct, tg_cert):
    """The fake Telegram Bot API. tg.url is the bridge's `telegram_api`; SSL_CERT_FILE is set in ct's environment."""
    from contract.fakes.telegram_api import TelegramFake
    fake = TelegramFake(tg_cert.cert, tg_cert.key, tg_cert.ca).start()
    ct.base_env["SSL_CERT_FILE"] = str(fake.ca_file)  # (the CA, not the leaf: the trust anchor is never the end entity)
    yield fake
    fake.stop()


@pytest.fixture
def tools_sock(ct):
    """The fake tools daemon socket at ct.root/"tools.sock"."""
    from contract.fakes.tools_socket import ToolsSocket
    fake = ToolsSocket(ct.sock("tools.sock")).start()
    yield fake
    fake.stop()


@pytest.fixture
def device_agent(ct):
    """The fake Ampi Device at ct.root/"device.sock" (address "unix:" + path in [device])."""
    from contract.fakes.device_agent import DeviceAgent
    fake = DeviceAgent(ct.sock("device.sock")).start()
    yield fake
    fake.stop()
