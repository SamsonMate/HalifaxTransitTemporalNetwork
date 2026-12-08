"""Convert the flat recon capture into the collector's daily archive layout.

    python scripts/recon_to_daily.py SRC_RECON_DIR STATIC_ZIP OUT_ARCHIVE

SRC_RECON_DIR holds ``{vehicles,tripupdates,alerts}/<feed>_<epoch>.pb.gz`` (8 Oct 2026,
18:52-19:28 ADT). Files go to ``OUT_ARCHIVE/YYYY-MM-DD/<feed>/`` by the local
(America/Halifax) date of the fetch epoch, and the static zip is copied as
``OUT_ARCHIVE/static/<first date>_google_transit.zip``.
"""

from __future__ import annotations

import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Halifax")
FEEDS = ("vehicles", "tripupdates", "alerts")
NAME_RE = re.compile(r"^(vehicles|tripupdates|alerts)_(\d+)\.pb\.gz$")


def convert(src: Path, static_zip: Path, out: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    dates: set[str] = set()
    for feed in FEEDS:
        d = src / feed
        if not d.is_dir():
            continue
        for p in sorted(d.iterdir()):
            m = NAME_RE.match(p.name)
            if not m or m[1] != feed:
                continue
            day = datetime.fromtimestamp(int(m[2]), TZ).date().isoformat()
            dates.add(day)
            dest = out / day / feed / p.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)
            counts[feed] = counts.get(feed, 0) + 1
    if not dates:
        raise SystemExit(f"no snapshots found under {src}")
    static_dir = out / "static"
    static_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(static_zip, static_dir / f"{min(dates)}_google_transit.zip")
    return counts


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    src, static_zip, out = (Path(a) for a in argv)
    counts = convert(src, static_zip, out)
    print(f"copied {counts} into {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
