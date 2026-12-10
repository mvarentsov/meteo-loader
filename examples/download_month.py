"""Download one month when explicitly executed; no download on import."""

import argparse
from pathlib import Path
from meteo_loader import build_l0, download_stations
from meteo_loader.http import create_session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=["rp5", "weaclim"])
    parser.add_argument("--station", default="23078")
    parser.add_argument("--start", default="2026-01-01")
    parser.add_argument("--end", default="2026-01-31")
    parser.add_argument("--out-dir", type=Path, default=Path("work/data/example"))
    args = parser.parse_args()
    raw = args.out_dir / "raw"
    with create_session(delay=3) as session:
        catalog = download_stations(
            args.source, [args.station], args.start, args.end, raw, session=session, request_delay=0
        )
    print(catalog.to_string(index=False))
    print(build_l0(args.source, raw).to_string(index=False))


if __name__ == "__main__":
    main()
