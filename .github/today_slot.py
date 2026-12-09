"""Decide whether this scheduled run is today's session; prints go=true or go=false.

The workflow is scheduled six times a day. The date picks one slot (always the same one for the
same day), so the session runs at a different hour each day and never twice. Manual runs always go.
"""
import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path

SLOTS = ["23 2 * * *", "41 6 * * *", "7 11 * * *", "52 14 * * *", "16 18 * * *", "34 22 * * *"]


def todays_slot(day: str) -> str:
    return SLOTS[int(hashlib.sha256(f"aldea-{day}".encode()).hexdigest(), 16) % len(SLOTS)]


def main() -> None:
    if os.environ.get("EVENT") != "schedule":
        print("go=true")
        return
    today = datetime.now(timezone.utc).date().isoformat()
    sessions = Path("data/metrocuadrado/sessions.csv")
    already = sessions.exists() and any(line.startswith(today + ",") for line in sessions.read_text().splitlines())
    go = os.environ.get("SCHEDULE") == todays_slot(today) and not already
    print(f"go={'true' if go else 'false'}")
    print(f"Today's slot {todays_slot(today)!r}, this run {os.environ.get('SCHEDULE')!r}, "
          f"session already today: {already}", file=__import__("sys").stderr)


if __name__ == "__main__":
    main()
