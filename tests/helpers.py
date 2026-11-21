"""Shared helpers for the test-suite (runs with pytest or unittest)."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Committed fixture first; a live dump is only a fallback so tests keep
# working even when the repository is cloned without runtime files.
FIXTURE = ROOT / "tests" / "fixtures" / "schedule_api.json"
LIVE_FIXTURE = ROOT / "latest_raw_packets.json"


def load_fixture_payload():
    path = FIXTURE if FIXTURE.exists() else LIVE_FIXTURE
    packets = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(packets, dict):
        return packets
    return packets[0]["data"]
