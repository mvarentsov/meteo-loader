"""Download and prepare WMO observations from RP5 and Pogoda i Klimat.

Use the common API for archive operations and the provider modules for
individual readers. Native tables retain provider fields and time bases;
normalize() produces the common nine-field schema with an aware UTC index.
"""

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
    """Download original station files and return a station report.

    Parameters
    ----------
    source : {"rp5", "weaclim", "pik"}
        Data provider. Use "weaclim" for Pogoda i Klimat; "pik" is an accepted
        alias.
    station_ids : iterable of str or int
        WMO station IDs. Pass strings to retain leading zeros. A single string
        is not a station list.
    start, end : str or datetime.date
        Inclusive source-calendar dates, as ISO strings or date objects. RP5
        uses station-local dates; PIK uses UTC dates and retrieves whole
        intersecting calendar months. Future end dates are clipped to today.
    out_dir : str or pathlib.Path
        Raw archive root. Original files are placed in station subdirectories
        and stations.csv is maintained at the root.
    **kwargs
        Provider options such as timeout, request_delay, session and
        overwrite. RP5 also accepts step and refresh_metadata; see the
        provider downloader for defaults.

    Returns
    -------
    pandas.DataFrame
        Per-station report. Both providers include station_id, status and
        error; additional catalog and file information is provider-specific.
        This is not an observation table.

    Raises
    ------
    RP5BatchError, BatchError
        At least one station failed. The exception.stations DataFrame includes
        available successful and failed station results.
    ValueError, TypeError
        The provider, station list, dates or options are invalid.

    Notes
    -----
    Original response bytes are saved without observation conversion. Supplied
    sessions remain open. Historical cache reuse and current-period refresh
    follow the provider rules.

    See Also
    --------
    rp5.download_stations, weaclim.download_stations
    build_l0, update_archive
    """
    return _provider(source).download_stations(station_ids, start, end, out_dir, **kwargs)


def build_l0(source, raw_dir, out_dir=None, station_ids=None, **kwargs):
    """Build flat per-station L0 files from a local raw archive.

    Parameters
    ----------
    source : {"rp5", "weaclim", "pik"}
        Data provider. Use "weaclim" for Pogoda i Klimat; "pik" is an accepted
        alias.
    raw_dir : str or pathlib.Path
        Raw root containing station subdirectories and source files.
    out_dir : str or pathlib.Path, optional
        Destination outside raw_dir. Defaults to raw_dir.parent / "L0".
    station_ids : iterable of str or int, optional
        Stations to process. None discovers station subdirectories.
    **kwargs
        Provider processing options. Both accept overwrite=True. RP5 accepts
        utc_offsets and preserve_history=False. PIK accepts normalized=False;
        True chooses the common schema and None preserves each existing
        station schema.

    Returns
    -------
    pandas.DataFrame
        Station statuses, row counts and processing details. Successful rows
        include first_utc, last_utc and output_file. Additional columns depend
        on the provider and outcome.

    Raises
    ------
    RP5BatchError, BatchError
        A station could not be processed. Partial results are available in
        exception.stations.
    ValueError
        The provider or output location is invalid.

    Notes
    -----
    This operation is offline. It writes station CSV files, provenance JSON
    and processing_summary.csv. RP5 L0 uses the common schema and an aware UTC
    index; PIK defaults to its legacy field names and a naive UTC time column.
    Empty or invalid inputs preserve an existing station output. RP5 rebuilds
    from available raw unless preserve_history=True; PIK retains existing
    history.

    See Also
    --------
    normalize, update_archive
    rp5.build_l0, weaclim.build_l0
    """
    return _provider(source).build_l0(raw_dir, out_dir, station_ids, **kwargs)


def audit_raw(source, raw_dir):
    """Inspect local observation files without modifying them.

    Parameters
    ----------
    source : {"rp5", "weaclim", "pik"}
        Data provider. Use "weaclim" for Pogoda i Klimat; "pik" is an accepted
        alias.
    raw_dir : str or pathlib.Path
        Station directory or archive root. The directory and its immediate
        subdirectories are inspected.

    Returns
    -------
    pandas.DataFrame
        One row per file with file, status, rows, first, last, sha256 and
        error columns. File status is ok, empty or failed. Times retain the
        native source time basis; unavailable details may be missing.

    Raises
    ------
    ValueError
        The provider is unknown.
    OSError
        The directory cannot be inspected.

    Notes
    -----
    No network requests are made. stations.csv and processing_summary.csv are
    excluded. Individual file-reading failures are recorded in the report
    rather than aborting the audit.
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
    """Refresh an archive and rebuild L0 while retaining its history.

    Parameters
    ----------
    source : {"rp5", "weaclim", "pik"}
        Data provider. Use "weaclim" for Pogoda i Klimat; "pik" is an accepted
        alias.
    station_ids : iterable of str or int
        WMO station IDs. Pass strings to retain leading zeros. A single string
        is not a station list.
    raw_dir : str or pathlib.Path
        Raw archive root with one subdirectory per station.
    out_dir : str or pathlib.Path, optional
        L0 destination. Defaults to raw_dir.parent / "L0".
    end : str or datetime.date, optional
        Inclusive final source-calendar date. Defaults to today; future dates
        are clipped to today.
    start : str or datetime.date, optional
        Explicit first date. Otherwise start from the latest L0 month, with a
        one-day RP5 boundary overlap before selecting that month. A new
        station starts on January 1 of the end year.
    normalized : bool or None, optional
        PIK schema selection. None preserves each existing schema and uses
        legacy PIK fields for new stations. True chooses the common schema.
        False chooses legacy fields and cannot reconstruct them from an
        existing common-schema L0. Omit for RP5.
    **kwargs
        Download options passed to download_stations, including session,
        timeout, request_delay, overwrite and the RP5 step.

    Returns
    -------
    pandas.DataFrame
        Per-station report with overall status, download_status,
        processing_status and error. Other fields depend on the provider and
        completed stages.

    Raises
    ------
    BatchError
        A station failed during preparation, download or processing.
        exception.stations contains the combined report.
    ValueError, TypeError
        The source, station list or schema option is invalid.

    Notes
    -----
    Successful stations are rebuilt with existing L0 history retained. Raw
    files can contain only the refreshed period. If raw changes during
    processing, the station returns source_changed and keeps the previous
    output; this deferred state does not itself raise BatchError. Sessions
    supplied by the caller remain open.

    See Also
    --------
    download_stations, build_l0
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
