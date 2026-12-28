"""Download a WMO station archive and build its UTC L0 files.

Run python examples/download_month.py --help for provider and date options.
Network requests are made only when the script is executed.
"""

import argparse
from pathlib import Path
from meteo_loader import build_l0, download_stations
from meteo_loader.http import create_session

DEFAULT_STATION_ID = "23078"
DEFAULT_START = "2026-01-01"
DEFAULT_END = "2026-01-31"
DEFAULT_DATA_ROOT = Path("meteo-data")


def main():
    """Download the configured station and print download/build reports."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=["rp5", "weaclim"])
    parser.add_argument("--station", default=DEFAULT_STATION_ID)
    parser.add_argument("--start", default=DEFAULT_START)
    parser.add_argument("--end", default=DEFAULT_END)
    parser.add_argument("--out-dir", type=Path, help="Output root; default: meteo-data/<source>")
    args = parser.parse_args()
    out_dir = args.out_dir if args.out_dir is not None else DEFAULT_DATA_ROOT / args.source
    raw = out_dir / "raw"
    with create_session(delay=3) as session:
        catalog = download_stations(
            args.source, [args.station], args.start, args.end, raw, session=session, request_delay=0
        )
    print(catalog.to_string(index=False))
    print(build_l0(args.source, raw).to_string(index=False))


if __name__ == "__main__":
    main()
