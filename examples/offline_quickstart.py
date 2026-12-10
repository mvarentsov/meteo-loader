"""Run with: python examples/offline_quickstart.py (no Internet needed)."""

from pathlib import Path
from meteo_loader import normalize, weaclim


def main():
    source = Path(__file__).parent / "data" / "23078_201101.html"
    native = weaclim.read_weaclim_file(source)
    observations = normalize(native, "weaclim")
    print(observations.to_string())
    print("Units:", observations.attrs["units"])


if __name__ == "__main__":
    main()
