"""Starts the Ampi relay, or its box side, from the root-owned copy of the code (python3 -I): docs/RELAY.md."""
import sys

sys.path.insert(0, "/usr/local/lib/ampi-relay")
from ampi_relay.relay import main  # noqa: E402

sys.exit(main(sys.argv[1:]))
