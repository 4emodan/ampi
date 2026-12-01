"""Starts ampi-adb (src/ampi_hub) from the root-owned copy of the code (python3 -I)."""
import sys

sys.path.insert(0, "/usr/local/lib/ampi-hub")
from ampi_hub.service import main  # noqa: E402

sys.exit(main(sys.argv[1:]))
