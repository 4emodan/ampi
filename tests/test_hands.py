"""The Ampi Hub test app's logic that has no Android in it, run with the JDK (skipped without one)."""

import subprocess
from pathlib import Path

import pytest

from tests.test_companion import JAVA, JAVAC

ROOT = Path(__file__).resolve().parent.parent / "hands"


@pytest.mark.skipif(not JAVA, reason="no JDK")
def test_seen(tmp_path):
    src = ROOT / "src/app/ampi/companion"
    subprocess.run([JAVAC, "-encoding", "UTF-8", "-d", str(tmp_path), str(src / "Seen.java"), str(src / "Recording.java"),
                    str(ROOT / "test/app/ampi/companion/SeenTest.java")], check=True)
    r = subprocess.run([JAVA, "-cp", str(tmp_path), "app.ampi.companion.SeenTest"], capture_output=True, text=True)
    assert r.returncode == 0 and "ok" in r.stdout, r.stderr


def test_it_can_only_look():
    code = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "src").rglob("*.java"))
    for word in ("performAction", "dispatchGesture", "performGlobalAction", "java.net", "isAccessibilityTool"):
        assert word not in code
    conf = (ROOT / "AndroidManifest.xml").read_text(encoding="utf-8") + (ROOT / "res/xml/hands.xml").read_text(encoding="utf-8")
    for word in ("uses-permission", "canPerformGestures", "isAccessibilityTool"):
        assert word not in conf
