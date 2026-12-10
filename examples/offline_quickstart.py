"""Run with: python examples/offline_quickstart.py (no Internet needed)."""

from pathlib import Path
from meteo_loader import normalize, weaclim

INPUT_FILE = Path(__file__).parent / "data" / "23078_201101.html"


def main():
    native = weaclim.read_weaclim_file(INPUT_FILE)
    observations = normalize(native, "weaclim")
    print(observations.to_string())
    print("Units:", observations.attrs["units"])


if __name__ == "__main__":
    main()
