"""ampi-adb's contract (design 8.4, R8): the service the hub runs next to adb, with the fake adb and the fake Ampi Device.

`phones` and `adopt` over its Unix socket, the adb commands adoption runs and their order, the refusals with today's
words, the line limit and framing, the caller's uid check, and the forward keeper (it puts the forward back every 15 s).
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
from dataclasses import dataclass
from pathlib import Path

import pytest

pwd = pytest.importorskip("pwd", reason="Linux only (the contract suite runs in WSL)")

from contract.harness import FAKE_BIN, wait_until  # noqa: E402

SERIAL, MODEL = "28A1XY0042", "Pixel 6"
APK = b"the ampi device build"
APK_SHA = hashlib.sha256(APK).hexdigest()
PACKAGE = "app.ampi.device"
ON_PHONE = "localabstract:ampi-device"
HANDS = "app.ampi.device/app.ampi.device.Hands"
BAD_REQUEST = {"ok": False, "error": "bad request"}


def me() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def exchange(path, payload: bytes, *, half_close: bool = False, timeout: float = 15.0) -> bytes:
    """Sends bytes, reads until the other side closes (b"" when it just hangs up)."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        s.connect(str(path))
        s.sendall(payload)
        if half_close:
            s.shutdown(socket.SHUT_WR)
        raw = b""
        try:
            while part := s.recv(65536):
                raw += part
        except (ConnectionResetError, BrokenPipeError):
            pass
        return raw


@dataclass
class Hub:
    ct: object
    proc: object
    sock: Path
    state: Path
    forward: Path
    apk: Path

    def ask(self, request: dict, timeout: float = 30.0) -> dict:
        raw = exchange(self.sock, json.dumps(request).encode() + b"\n", timeout=timeout)
        assert raw.endswith(b"\n") and raw.count(b"\n") == 1, f"not one line: {raw!r}"
        return json.loads(raw)

    def phones(self) -> dict:
        got = self.ask({"cmd": "phones"})
        assert got["ok"], got
        return got["data"]

    def adopt(self, serial: str = SERIAL, model: str = MODEL) -> dict:
        return self.ask({"cmd": "adopt", "serial": serial, "model": model})

    def finished(self, timeout: float = 60.0) -> dict:
        """The adoption's view once it is done (successfully or not)."""
        def done():
            view = self.phones().get("adoption")
            return view if view and view["done"] else None
        return wait_until(done, timeout, "the adoption to finish", interval=0.2)


def start_hub(ct, targets, *, caller: str | None = None, apk: bytes | None = APK, sha: str = APK_SHA, phone: dict | None = None,
              agent=None, adopted: dict | None = None, toml: str | None = None, extra_args: tuple = ()) -> Hub:
    root = ct.root
    apk_path, forward, state, sock = root / "ampi-device.apk", root / "fwd.sock", root / "phone.json", ct.sock("hub.sock")
    if apk is not None:
        apk_path.write_bytes(apk)
    ct.set_adb_state(**{**(phone or {}), **({"agent": str(agent.path)} if agent is not None else {})})
    if adopted is not None:
        state.write_text(json.dumps(adopted))
    config = root / "hub.toml"
    config.write_text(toml if toml is not None else (
        f"adb = {json.dumps(str(FAKE_BIN / 'adb'))}\napk = {json.dumps(str(apk_path))}\napk_sha256 = {json.dumps(sha)}\n"
        f"forward = {json.dumps('localfilesystem:' + str(forward))}\n"))
    argv = [*targets.adb_service, "--config", str(config), "--socket", str(sock), "--state", str(state),
            *(["--caller", caller or me()] if caller != "" else []), *extra_args]
    proc = ct.start(argv, "adb", env=ct.env(**ct.fake_tool_env))
    proc.wait_socket(sock)
    return Hub(ct, proc, sock, state, forward, apk_path)


@pytest.fixture
def hub(ct, targets):
    return start_hub(ct, targets)


def adopt_calls(forward: Path, apk: Path) -> list[list[str]]:
    """The adb commands of adopting a clean phone, in today's order (check, install, owner, hands, forward; test uses none)."""
    s = ["-s", SERIAL]
    props = "; ".join(f"getprop {p}" for p in ("ro.product.manufacturer", "ro.product.model", "ro.build.version.release",
                                               "ro.build.version.sdk", "ro.build.version.security_patch"))
    info = [[*s, "shell", props], [*s, "shell", "dumpsys account"], [*s, "shell", "dumpsys device_policy"],
            [*s, "shell", f"pm path {PACKAGE}"]]
    return [
        ["devices", "-l"], *info,                                        # check
        [*s, "shell", f"pm path {PACKAGE}"], [*s, "install", "-r", "-t", str(apk)],                   # install
        [*s, "shell", "dumpsys device_policy"], [*s, "shell", f"dpm set-device-owner {PACKAGE}/.Admin"],  # owner
        [*s, "shell", "settings get secure enabled_accessibility_services"],                          # hands
        [*s, "shell", f"settings put secure enabled_accessibility_services {HANDS}"],
        [*s, "shell", "settings put secure accessibility_enabled 1"],
        [*s, "shell", "settings get secure enabled_accessibility_services"],
        [*s, "forward", f"localfilesystem:{forward}", ON_PHONE],                                      # forward
    ]


# --- phones -----------------------------------------------------------------------------------------------------

def test_phones_lists_the_fake_phone_with_what_adoption_needs(hub):
    data = hub.phones()
    (row,) = data["phones"]
    age = row.pop("patch_age_days")
    assert isinstance(age, int) and age >= 0
    assert row == {"serial": SERIAL, "state": "device", "model": MODEL, "adopted": False, "maker": "Google", "android": "16",
                   "sdk": 36, "patch": "2026-10-05", "accounts": 0, "owner": "", "installed": False}
    assert data["adoption"] is None and data["adopted"] is None
    assert hub.ct.adb_calls()[0] == ["devices", "-l"]


@pytest.mark.parametrize("state", ["unauthorized", "offline"])
def test_phones_only_looks_inside_a_phone_that_answers(ct, targets, state):
    h = start_hub(ct, targets, phone={"state": state})
    assert h.phones()["phones"] == [{"serial": SERIAL, "state": state, "model": MODEL, "adopted": False}]
    assert ct.adb_calls() == [["devices", "-l"]]


def test_phones_shows_accounts_and_another_administrator(ct, targets):
    h = start_hub(ct, targets, phone={"accounts": 2, "owner": "com.other.mdm", "installed": False})
    (row,) = h.phones()["phones"]
    assert row["accounts"] == 2 and row["owner"] == "com.other.mdm"


def test_phones_when_adb_fails_says_so(ct, targets):  # (the fake adb exits 1 when its state file is unreadable)
    h = start_hub(ct, targets)
    ct.adb_state.write_text("not json")
    got = h.ask({"cmd": "phones"})
    assert got["ok"] is False and got["error"].startswith("adb doesn't answer: ")


# --- adopting -----------------------------------------------------------------------------------------------------

def test_adopt_a_clean_phone_runs_todays_steps_in_todays_order(ct, targets, device_agent):
    h = start_hub(ct, targets, agent=device_agent)
    assert h.adopt() == {"ok": True, "data": {"started": True}}
    wait_until(h.state.exists, 60, "the adopted phone to be remembered", interval=0.1)
    calls = ct.adb_calls()  # (nothing runs after the state is written; the self-test uses the forward, not adb)
    assert calls == adopt_calls(h.forward, h.apk)

    view = h.finished()
    assert view["error"] == "" and view["serial"] == SERIAL and view["model"] == MODEL
    assert [s["step"] for s in view["steps"]] == ["check", "install", "owner", "hands", "forward", "test"]
    assert all(s["ok"] for s in view["steps"])
    assert [s["note"] for s in view["steps"]] == [
        "checked: Google Pixel 6, Android 16, no accounts", "installed Ampi Device",
        "made Ampi Device the phone's administrator (only a factory reset undoes it)",
        "turned on Ampi Device's screen access", "connected the phone's app to Ampi",
        "tested: it answers as the administrator, reads the screen and takes screenshots"]
    remembered = json.loads(h.state.read_text())
    assert {k: remembered[k] for k in ("serial", "model")} == {"serial": SERIAL, "model": MODEL}
    assert isinstance(remembered["adopted"], float)

    phone = ct.adb_state_now()
    assert phone["owner"] == PACKAGE and phone["installed"] and phone["installed_sha"] == APK_SHA and phone["hands"] == HANDS
    assert phone["forwards"] == [[f"localfilesystem:{h.forward}", ON_PHONE]]
    # the self-test went through the forward to the agent: state, layout, screenshot, each with an `until`
    assert [c["cmd"] for c in device_agent.calls()] == ["state", "layout", "screenshot"]
    assert all(isinstance(c["until"], int) for c in device_agent.calls())
    data = h.phones()
    assert data["adopted"]["serial"] == SERIAL and data["phones"][0]["adopted"] is True


def test_adopting_a_phone_that_is_already_ampis_changes_nothing_it_does_not_need_to(ct, targets, device_agent):
    phone = {"owner": PACKAGE, "installed": True, "installed_sha": APK_SHA, "hands": HANDS}
    h = start_hub(ct, targets, agent=device_agent, phone=phone)
    h.adopt()
    view = h.finished()
    assert view["error"] == ""
    assert [s["note"] for s in view["steps"]][:4] == [
        "checked: Google Pixel 6, Android 16, already Ampi's phone", "Ampi Device was installed already (the build in hub.toml)",
        "Ampi Device was the phone's administrator already", "turned on Ampi Device's screen access"]
    flat = [" ".join(c) for c in ct.adb_calls()]
    assert not any("install -r" in c or "set-device-owner" in c or "enabled_accessibility_services app" in c for c in flat)


REFUSALS = {
    "accounts": (dict(phone={"accounts": 1}), {},
                 "the phone has accounts on it (or they couldn't be counted). Ampi only adopts a freshly reset phone: reset "
                 "it and skip every account during setup. Nothing was changed"),
    "another_admin": (dict(phone={"owner": "com.other.mdm"}), {},
                      "another app (com.other.mdm) already administers this phone; it needs a factory reset"),
    "too_old": (dict(phone={"release": "10", "sdk": 29}), {},
                "Android 10 is too old (Ampi Device needs Android 11 or newer)"),
    "unauthorized": (dict(phone={"state": "unauthorized"}), {},
                     "the phone hasn't allowed this computer yet: on the phone, tick \"Always allow\" and tap Allow"),
    "offline": (dict(phone={"state": "offline"}), {}, "the phone is offline; unplug it and plug it in again"),
    "other_model": (dict(), {"model": "Pixel 7"}, "that serial is a Pixel 6 now, not the Pixel 7 that was approved"),
    "not_plugged_in": (dict(), {"serial": "OTHER123"}, "that phone isn't plugged in any more"),
    "wrong_apk_hash": (dict(sha="0" * 64), {},
                       "the Ampi Device build on this computer isn't the one in hub.toml (apk_sha256); nothing installed"),
    "apk_missing": (dict(apk=None), {}, "the Ampi Device build isn't on this computer (hub.toml apk)"),
    "android_refuses_owner": (dict(phone={"refuse_owner": "java.lang.IllegalStateException: Not allowed to set the device owner "
                                                           "because there are already some accounts on the device\n"}), {},
                              "Android refused to make Ampi Device the administrator: Not allowed to set the device owner "
                              "because there are already some accounts on the device. Android says there are accounts or "
                              "users on it: reset it and skip every account during setup."),
}


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_adopting_is_refused_with_todays_words(ct, targets, case):
    start, request, error = REFUSALS[case]
    h = start_hub(ct, targets, **start)
    assert h.adopt(**request) == {"ok": True, "data": {"started": True}}  # (the refusal is the adoption's, read with `phones`)
    view = h.finished()
    assert view["error"] == error
    assert not h.state.exists()  # nothing remembered
    flat = [" ".join(c) for c in ct.adb_calls()]
    if case in ("accounts", "another_admin", "too_old", "unauthorized", "offline", "other_model", "not_plugged_in"):
        assert not any(w in c for c in flat for w in ("install", "set-device-owner", "settings put", "localabstract"))
    if case in ("wrong_apk_hash", "apk_missing"):
        assert not any("install -r" in c or "set-device-owner" in c or "sha256sum" in c for c in flat)
    done = {"wrong_apk_hash": ["check"], "apk_missing": ["check"], "android_refuses_owner": ["check", "install"]}
    assert [s["step"] for s in view["steps"]] == done.get(case, [])


@pytest.mark.parametrize("request_", [{"cmd": "adopt"}, {"cmd": "adopt", "serial": "a b", "model": MODEL},
                                      {"cmd": "adopt", "serial": SERIAL}, {"cmd": "adopt", "serial": SERIAL, "model": "x" * 61},
                                      {"cmd": "adopt", "serial": "-bad", "model": MODEL}, {"cmd": "adopt", "serial": 5}])
def test_adopt_needs_a_serial_and_model_as_phones_shows_them(hub, request_):
    assert hub.ask(request_) == {"ok": False, "error": "a phone is named by its serial and model, as `device phones` shows them"}
    assert hub.ct.adb_calls() == []


# --- framing and the line limit ---------------------------------------------------------------------------------------

def padded(n: int, cmd: str = "phones") -> bytes:
    """A JSON object of exactly n bytes (without the newline)."""
    head = json.dumps({"cmd": cmd, "pad": ""})[:-2]
    return (head + "x" * (n - len(head) - 2) + '"}').encode()


def test_a_reply_is_one_json_line_then_the_service_closes(hub):
    raw = exchange(hub.sock, b'{"cmd": "phones"}\n')
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1 and json.loads(raw)["ok"] is True


def test_one_request_per_connection(hub):
    raw = exchange(hub.sock, b'{"cmd": "nope"}\n{"cmd": "phones"}\n')
    assert raw == json.dumps(BAD_REQUEST).encode() + b"\n"


@pytest.mark.parametrize("payload", [b"not json\n", b"[1]\n", b'"phones"\n', b"null\n", b"{}\n", b'{"cmd": "shell"}\n',
                                     b'{"cmd": ["phones"]}\n', b"\n", b"\xff\xfe\n"])
def test_a_request_that_is_not_one_of_the_two_commands_is_a_bad_request(hub, payload):
    assert json.loads(exchange(hub.sock, payload)) == BAD_REQUEST
    assert hub.ct.adb_calls() == []  # (and no adb command of its own)


def test_a_line_without_a_newline_ends_at_the_end_of_the_connection(hub):
    assert json.loads(exchange(hub.sock, b'{"cmd": "phones"}', half_close=True))["ok"] is True
    assert json.loads(exchange(hub.sock, b"", half_close=True)) == BAD_REQUEST


def served(raw: bytes) -> bool:
    """Whether the reply is a real answer (a request that was understood), not a refusal or a hang-up."""
    return bool(raw) and json.loads(raw).get("ok") is True


def test_the_line_limit_is_4096_bytes_with_the_newline(hub):
    assert served(exchange(hub.sock, padded(4095) + b"\n"))  # 4096 bytes in all
    assert served(exchange(hub.sock, padded(100) + b"\n"))
    for n in (4096, 4097, 4098, 4099, 4100, 5000, 200_000):  # longer: never served (how it is refused is the quirk below)
        assert not served(exchange(hub.sock, padded(n) + b"\n")), n
    assert served(exchange(hub.sock, b'{"cmd": "phones"}\n'))  # and the service goes on


def test_quirk_a_line_just_over_the_limit_is_a_bad_request_and_a_longer_one_a_hang_up(hub):
    """Accidental (asyncio's StreamReader buffer, twice the limit): 4097-4099 bytes in all are answered "bad request",
    4100 and more are hung up on without an answer. A port may refuse all of them the same way."""
    for n in (4096, 4097, 4098):
        assert json.loads(exchange(hub.sock, padded(n) + b"\n")) == BAD_REQUEST, n
    assert exchange(hub.sock, padded(4099) + b"\n") == b""
    assert exchange(hub.sock, padded(200_000) + b"\n") == b""
    assert served(exchange(hub.sock, b'{"cmd": "phones"}\n'))


@pytest.mark.slow
def test_a_silent_client_is_hung_up_on_after_about_ten_seconds(hub):
    import time
    started = time.monotonic()
    assert exchange(hub.sock, b"", timeout=20) == b""
    assert 8 <= time.monotonic() - started <= 14
    assert hub.proc.alive()


def test_the_socket_is_for_its_owner_and_group_only(hub):
    assert oct(hub.sock.stat().st_mode & 0o777) == "0o660"


# --- who may ask (R8) ---------------------------------------------------------------------------------------------------

@pytest.mark.skipif(getattr(os, "getuid", lambda: 1)() == 0, reason="the test needs to be a user other than root")
def test_a_caller_with_another_uid_is_hung_up_on(ct, targets):
    h = start_hub(ct, targets, caller="root")
    assert exchange(h.sock, b'{"cmd": "phones"}\n') == b""
    assert exchange(h.sock, b'{"cmd": "adopt", "serial": "28A1XY0042", "model": "Pixel 6"}\n') == b""
    assert ct.adb_calls() == []
    assert h.proc.alive()


def test_any_of_several_callers_may_ask(ct, targets):
    h = start_hub(ct, targets, caller="root", extra_args=("--caller", me()))
    assert json.loads(exchange(h.sock, b'{"cmd": "phones"}\n'))["ok"]


def test_it_needs_a_caller_and_a_known_one(ct, targets):
    for extra, name in (((), "none"), (("--caller", "no-such-user-ampi"), "unknown")):
        h = ct.root / f"hub-{name}.toml"
        h.write_text(f'adb = "adb"\napk_sha256 = "{"0" * 64}"\n')
        proc = ct.start([*targets.adb_service, "--config", str(h), "--socket", str(ct.sock(f"c-{name}.sock")),
                         "--state", str(ct.root / "s.json"), *extra], f"adb-{name}", env=ct.env(**ct.fake_tool_env))
        assert proc.wait_exit() != 0


@pytest.mark.parametrize("toml", ['adb = "adb"\n', f'apk_sha256 = "{"0" * 64}"\nforward = "tcp:7310 "\n',
                                  f'apk_sha256 = "{"0" * 64}"\nsurprise = 1\n', "not toml ["])
def test_a_bad_hub_toml_stops_it_at_start(ct, targets, toml):
    config = ct.root / "bad.toml"
    config.write_text(toml)
    proc = ct.start([*targets.adb_service, "--config", str(config), "--socket", str(ct.sock("bad.sock")),
                     "--state", str(ct.root / "s.json"), "--caller", me()], "adb-bad", env=ct.env(**ct.fake_tool_env))
    assert proc.wait_exit() != 0


# --- the forward keeper ---------------------------------------------------------------------------------------------------

def adopted_state():
    return {"serial": SERIAL, "model": MODEL, "adopted": 1.0}


def forwards(ct):
    return ct.adb_state_now().get("forwards", [])


def test_the_adopted_phones_forward_is_put_back_at_start(ct, targets, device_agent):
    phone = {"owner": PACKAGE, "installed": True, "installed_sha": APK_SHA, "hands": HANDS}
    h = start_hub(ct, targets, agent=device_agent, phone=phone, adopted=adopted_state())
    spec = f"localfilesystem:{h.forward}"
    wait_until(lambda: forwards(ct), 20, "the keeper to forward", interval=0.1)
    assert forwards(ct) == [[spec, ON_PHONE]]
    calls = ct.adb_calls()
    assert calls[0] == ["forward", "--list"] and calls[1] == ["devices", "-l"]
    assert calls[-1] == ["-s", SERIAL, "forward", spec, ON_PHONE]
    assert h.forward.is_symlink()  # (the fake adb bridges it to the agent)


@pytest.mark.parametrize("phone", [{"owner": ""}, {"owner": PACKAGE, "model": "Pixel 7"}], ids=["not_its_admin", "other_model"])
def test_a_device_that_only_shares_the_serial_is_not_forwarded(ct, targets, device_agent, phone):
    h = start_hub(ct, targets, agent=device_agent, phone={"installed": True, **phone}, adopted=adopted_state())
    wait_until(lambda: any("pm path" in " ".join(x) for x in ct.adb_calls()), 20, "the keeper to look at the phone", interval=0.1)
    h.phones()  # (it waits for the keeper's turn on adb to end)
    assert not any(ON_PHONE in x for x in ct.adb_calls())
    assert not h.forward.exists() and not h.forward.is_symlink()


def test_nothing_is_forwarded_before_a_phone_is_adopted(ct, targets):
    h = start_hub(ct, targets)
    assert h.phones()["phones"]  # (the keeper's first turn has come and gone)
    assert not any(x[:1] == ["forward"] or "forward" in x for x in ct.adb_calls())


@pytest.mark.slow
def test_the_forward_is_re_applied_every_15_seconds_when_adb_dropped_it(ct, targets, device_agent):
    phone = {"owner": PACKAGE, "installed": True, "installed_sha": APK_SHA, "hands": HANDS}
    h = start_hub(ct, targets, agent=device_agent, phone=phone, adopted=adopted_state())
    wait_until(lambda: forwards(ct), 20, "the first forward", interval=0.1)
    state = ct.adb_state_now()
    state["forwards"] = []  # (the phone was unplugged and plugged in again: adb forgot)
    ct.adb_state.write_text(json.dumps(state))
    wait_until(lambda: forwards(ct), 30, "the forward to be put back", interval=0.5)
    assert forwards(ct) == [[f"localfilesystem:{h.forward}", ON_PHONE]]
    assert h.proc.alive()
