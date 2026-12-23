"""Download, read and normalize observations from RP5 and Pogoda i Klimat."""

from . import rp5, weaclim
from .errors import BatchError, MeteoLoaderError, RP5BatchError, RP5Error, WeaclimError
from .processing import normalize
from .storage import read_station_list

__version__ = "0.1.2"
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
            PIK accepts normalized=False; True selects the common UTC schema,
            None preserves each existing station's schema.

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
            The folder and its immediate subdirectories are inspected.

    Returns:
        pandas.DataFrame with file, status, rows, first/last time, sha256 and
        error columns. Individual file errors are recorded in the report.
        Station catalogs and processing summaries are excluded.
    """
    from pathlib import Path
    from .storage import audit_files, raw_files

    provider = _provider(source)
    folder = Path(raw_dir)
    folders = [folder, *(station for station in sorted(folder.iterdir()) if station.is_dir())]
    paths = [
        item
        for directory in folders
        for item in raw_files(directory)
        if item.name not in {"stations.csv", "processing_summary.csv"}
    ]
    reader = provider.read_rp5_file if source == "rp5" else provider.read_weaclim_file
    return audit_files(paths, reader)


def update_archive(
    source, station_ids, raw_dir, out_dir=None, *, end=None, start=None, normalized=None, **kwargs
):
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
        normalized: PIK L0 schema. None preserves each existing station's
            schema and uses native fields for new stations; True selects
            common UTC fields. False selects native fields and cannot restore
            native columns from an existing normalized L0. Omit for RP5.
        **kwargs: Options passed to download_stations, including session,
            timeout, request_delay, overwrite and RP5 step.

    Returns:
        pandas.DataFrame with overall status, download_status and
        processing_status for each station. Successful stations have their
        L0 rebuilt while retaining previously stored history. Deferred
        processing is reported as source_changed, not complete.

    Raises:
        BatchError: Some stations failed; .stations contains the report.
    """
    from pathlib import Path
    from datetime import date
    import pandas as pd
    from .http import create_session

    _provider(source)
    if normalized is not None and not isinstance(normalized, bool):
        raise ValueError("normalized must be True, False or None")
    if source == "rp5" and normalized is not None:
        raise ValueError("normalized selects the PIK schema; RP5 L0 is always normalized")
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
            return update_archive(
                source,
                station_ids,
                raw_dir,
                out_dir,
                end=end,
                start=start,
                normalized=normalized,
                **options,
            )

    raw_dir = Path(raw_dir)
    destination = Path(out_dir) if out_dir is not None else raw_dir.parent / "L0"
    end = min(pd.Timestamp(end if end is not None else date.today()).date(), date.today())
    reports, ready = [], []
    for value in station_ids:
        station = str(value)
        first = pd.Timestamp(start).date() if start is not None else end.replace(month=1, day=1)
        target = destination / f"{station}.csv"
        try:
            if start is None and target.exists():
                columns = pd.read_csv(target, sep=";", nrows=0).columns
                time_column = "DatetimeUTC" if "DatetimeUTC" in columns else "time"
                times = pd.to_datetime(
                    pd.read_csv(target, sep=";", usecols=[time_column])[time_column], utc=True
                )
                if len(times):
                    latest = times.max()
                    if source == "rp5":
                        # Keep a boundary overlap even for negative local offsets.
                        latest -= pd.Timedelta(days=1)
                    first = latest.date().replace(day=1)
        except (OSError, ValueError, TypeError) as error:
            reports.append(
                {
                    "station_id": station,
                    "status": "failed",
                    "download_status": "not_run",
                    "processing_status": "not_run",
                    "error": f"Cannot read existing L0: {error}",
                }
            )
            continue
        try:
            result = download_stations(source, [station], first, end, raw_dir, **kwargs)
        except (BatchError, RP5BatchError) as error:
            result = error.stations
        for row in result.to_dict("records"):
            row.update(download_status=row["status"], processing_status="not_run")
            reports.append(row)
        if result.iloc[0]["status"] == "complete":
            ready.append(station)
    if ready:
        options = {"preserve_history": True} if source == "rp5" else {"normalized": normalized}
        try:
            processing = build_l0(source, raw_dir, destination, ready, **options)
        except (BatchError, RP5BatchError) as error:
            processing = error.stations
        by_station = {str(row["station_id"]): row for row in reports}
        for row in processing.to_dict("records"):
            report = by_station[str(row["station_id"])]
            report["processing_status"] = row["status"]
            if row["status"] not in {"complete", "exists"}:
                report["status"] = row["status"]
                report["error"] = row.get("error", "")
    result = pd.DataFrame(reports)
    if not result.empty and (result.status == "failed").any():
        raise BatchError("Some stations could not be updated", result)
    return result
