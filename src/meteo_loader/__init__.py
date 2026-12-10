"""Download, read and normalize observations from RP5 and Pogoda i Klimat."""

from . import rp5, weaclim
from .errors import BatchError, MeteoLoaderError, RP5BatchError, RP5Error, WeaclimError
from .processing import normalize
from .storage import read_station_list

__version__ = "0.1.1"
__all__ = [
    "rp5",
    "weaclim",
    "normalize",
    "read_station_list",
    "MeteoLoaderError",
    "RP5Error",
    "RP5BatchError",
    "WeaclimError",
    "BatchError",
    "__version__",
    "download_stations",
    "build_l0",
    "update_archive",
    "audit_raw",
]


def _provider(source):
    if source == "rp5":
        return rp5
    if source in {"weaclim", "pik"}:
        return weaclim
    raise ValueError("source must be rp5 or weaclim")


def download_stations(source, station_ids, start, end, out_dir, **kwargs):
    """Download original station archives and return a per-station report.

    Args:
        source: "rp5" or "weaclim" (also accepts "pik").
        station_ids: Iterable of station IDs, as strings or integers.
        start: First inclusive source-calendar date, ISO string or date object.
        end: Last inclusive date, clipped to today. RP5 uses station-local
            dates; PIK uses UTC and downloads entire intersecting months.
        out_dir: Raw archive root; each station gets its own subdirectory.
        **kwargs: Provider options, including session, timeout, request_delay
            and overwrite. RP5 also accepts step and refresh_metadata; see
            rp5.download_stations or weaclim.download_stations for defaults.

    Returns:
        pandas.DataFrame of station results. Original bytes and stations.csv
        are written below out_dir; observations are not normalized here.

    Raises:
        RP5BatchError or BatchError: A station failed; .stations holds the
            complete report, including successful stations.
    """
    return _provider(source).download_stations(station_ids, start, end, out_dir, **kwargs)


def build_l0(source, raw_dir, out_dir=None, station_ids=None, **kwargs):
    """Merge a raw archive into flat, per-station UTC CSV files, offline.

    Args:
        source: "rp5" or "weaclim" (also accepts "pik").
        raw_dir: Root containing station subdirectories and source files.
        out_dir: Destination; defaults to raw_dir.parent / "L0".
        station_ids: IDs to process, or None to discover station folders.
        **kwargs: Provider options. Both accept overwrite (default True).
            RP5 accepts utc_offsets={ID: hours} and preserve_history=False.
            PIK accepts normalized=False; True selects the common UTC schema.

    Returns:
        pandas.DataFrame with statuses, row counts and output paths. Writes
        CSV files, provenance JSON and processing_summary.csv. Invalid or
        empty inputs do not replace an existing station output.
    """
    return _provider(source).build_l0(raw_dir, out_dir, station_ids, **kwargs)


def audit_raw(source, raw_dir):
    """Check local source files without changing them.

    Args:
        source: "rp5" or "weaclim" (also accepts "pik").
        raw_dir: A station folder or a root containing station folders.

    Returns:
        pandas.DataFrame with file, status, rows, first/last time, sha256 and
        error columns. Individual file errors are recorded in the report.
    """
    from pathlib import Path
    from .storage import audit_files, raw_files

    provider = _provider(source)
    folder = Path(raw_dir)
    paths = raw_files(folder)
    if not paths:
        paths = [
            item for station in sorted(folder.iterdir()) if station.is_dir() for item in raw_files(station)
        ]
    reader = provider.read_rp5_file if source == "rp5" else provider.read_weaclim_file
    return audit_files(paths, reader)


def update_archive(source, station_ids, raw_dir, out_dir=None, *, end=None, start=None, **kwargs):
    """Refresh from the last stored UTC month, then rebuild successful stations.

    A new station starts at January 1 of the end year unless start is given.
    Current files are refreshed to capture corrections; historical raw stays.

    Args:
        source: "rp5" or "weaclim" (also accepts "pik").
        station_ids: Iterable of station IDs, as strings or integers.
        raw_dir: Raw archive root containing one folder per station.
        out_dir: L0 destination; defaults to raw_dir.parent / "L0".
        end: Last inclusive source date; defaults to today and is clipped
            to today when a future date is passed.
        start: Optional first date. Otherwise use the last L0 month, with
            a one-day RP5 boundary overlap before selecting that month.
        **kwargs: Options passed to download_stations, including session,
            timeout, request_delay, overwrite and RP5 step.

    Returns:
        pandas.DataFrame of download results. Successful stations have their
        L0 rebuilt while retaining previously stored history.

    Raises:
        BatchError: Some stations failed; .stations contains the report.
    """
    from pathlib import Path
    from datetime import date
    import pandas as pd
    from .http import create_session

    if isinstance(station_ids, (str, bytes)):
        raise TypeError("station_ids must be a list")
    station_ids = list(dict.fromkeys(str(value) for value in station_ids))
    if not station_ids:
        raise ValueError("At least one station is required")
    if kwargs.get("session") is None:
        options = dict(kwargs)
        with create_session(
            timeout=options.get("timeout", 60), delay=options.get("request_delay", 3)
        ) as session:
            options.update(session=session, request_delay=0)
            return update_archive(source, station_ids, raw_dir, out_dir, end=end, start=start, **options)

    raw_dir = Path(raw_dir)
    destination = Path(out_dir) if out_dir is not None else raw_dir.parent / "L0"
    end = min(pd.Timestamp(end if end is not None else date.today()).date(), date.today())
    reports, ready = [], []
    for value in station_ids:
        station = str(value)
        first = pd.Timestamp(start).date() if start is not None else end.replace(month=1, day=1)
        target = destination / f"{station}.csv"
        if start is None and target.exists():
            columns = pd.read_csv(target, sep=";", nrows=0).columns
            time_column = "DatetimeUTC" if "DatetimeUTC" in columns else "time"
            times = pd.to_datetime(pd.read_csv(target, sep=";", usecols=[time_column])[time_column], utc=True)
            if len(times):
                latest = times.max()
                if source == "rp5":
                    # Keep a boundary overlap even for negative local offsets.
                    latest -= pd.Timedelta(days=1)
                first = latest.date().replace(day=1)
        try:
            result = download_stations(source, [station], first, end, raw_dir, **kwargs)
        except (BatchError, RP5BatchError) as error:
            result = error.stations
        reports.extend(result.to_dict("records"))
        if result.iloc[0]["status"] == "complete":
            ready.append(station)
    if ready:
        options = {"preserve_history": True} if source == "rp5" else {}
        build_l0(source, raw_dir, destination, ready, **options)
    result = pd.DataFrame(reports)
    if not result.empty and (result.status == "failed").any():
        raise BatchError("Some stations could not be updated", result)
    return result
