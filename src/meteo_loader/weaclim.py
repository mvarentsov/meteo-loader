"""Download and read Pogoda i Klimat station observations.

Original PIK functions were adapted from UClim4HSE-2026/scripts under MIT.
"""

import pandas as pd
import requests
import re
from pathlib import Path
from bs4 import BeautifulSoup
from io import StringIO

from calendar import monthrange
from datetime import date, datetime, timedelta

from .errors import WeaclimError
from .processing import process_weaclim_data
from .errors import BatchError
from .http import create_session, get_with_scheme_fallback
from .storage import atomic_write, raw_files, sha256, snapshot_raw_files, write_json
from .processing import merge_observations, normalize
from contextlib import nullcontext

column_names = [
    "Время",
    "Дата",
    "Направление ветра",
    "Скорость ветра",
    "Видим.",
    "Явления",
    "Облачность",
    "Т(С)",
    "Тd(С)",
    "f(%)",
    "Тe(С)",
    "Тes(С)",
    "Комфортность",
    "P(гПа)",
    "Po(гПа)",
    "Тmin(С)",
    "Tmax(С)",
    "R(мм)",
    "R24(мм)",
    "S(см)",
]


def url_exists(url):
    """
    Checks if a URL exists and is reachable.
    """
    try:
        # Use a HEAD request to avoid downloading the full body
        response = requests.head(url, timeout=5)
        # Check if status code is in the 2xx range (success)
        return 200 <= response.status_code < 300
    except requests.exceptions.ConnectionError:
        # Handles DNS failures, refused connections, etc
        return False
    except requests.exceptions.Timeout:
        # Handles request timeouts
        return False
    except requests.exceptions.RequestException as e:
        # Handles other potential exceptions
        print(f"An error occurred: {e}")
        return False


def load_weaclim4month(
    station_id,
    year,
    month,
    url="https://pogodaiklimat.ru/weather.php?",
    *,
    timeout=60,
    session=None,
    return_html=False,
):
    """Read a monthly archive with one bounded GET and preserve all rows.

    Return native Russian fields and a timezone-naive UTC Datetime index,
    matching the site's UTC header. Clip the current month to today; reject
    entirely future months. A caller-owned Session remains open. With
    return_html=True return (DataFrame, original_response_bytes), allowing
    the caller to preserve raw HTML separately. No files are written here.
    Source observations on the preceding month's final day retain their
    actual dates; attrs['adjacent_date_rows'] reports their number.
    """
    station_id = str(station_id).strip()
    if not station_id or not station_id.isalnum():
        raise ValueError("A station identifier is required")
    first = date(year, month, 1)
    if first > date.today():
        raise ValueError("The requested month is entirely in the future")
    last = min(date(year, month, monthrange(year, month)[1]), date.today())
    client = session if session is not None else requests
    response = get_with_scheme_fallback(
        client,
        url,
        params={"id": station_id, "bday": 1, "fday": last.day, "amonth": month, "ayear": year, "bot": "2"},
        timeout=timeout,
        headers={"User-Agent": "meteo-loader/0.1"},
    )
    response.raise_for_status()
    frame = parse_weaclim_html(
        response.content, station_id, year, month, end_day=last.day, source=response.url
    )
    return (frame, response.content) if return_html else frame


def parse_weaclim_html(content, station_id, year, month, *, end_day=None, source="saved HTML"):
    """Parse original HTML locally into native fields and naive UTC times."""
    station_id = str(station_id).strip()
    first = date(year, month, 1)
    last = min(date(year, month, monthrange(year, month)[1]), date.today())
    if end_day is not None:
        last = min(last, date(year, month, end_day))
    text = content if isinstance(content, str) else content.decode("utf-8-sig", errors="replace")
    soup = BeautifulSoup(text, "html.parser")
    identities = {field.get("value") for field in soup.find_all("input", attrs={"name": "id"})}
    if identities != {station_id}:
        raise WeaclimError(f"The page does not identify station {station_id}: {source}")
    html_tables = soup.find_all("table")
    if not html_tables or "UTC" not in html_tables[0].get_text(" ", strip=True):
        raise WeaclimError(f"No UTC observation table at {source}")
    try:
        # The first row is the header. skiprows=5 used to discard the first
        # four actual observations on the current two-table page layout.
        tables = pd.read_html(StringIO(text), header=0, converters={0: str, 1: str})
        if (
            len(tables) != 2
            or tables[0].shape[1] != 2
            or tables[1].shape[1] != 18
            or len(tables[0]) != len(tables[1])
        ):
            raise ValueError("Expected aligned time/date and 18-field weather tables")
        frame = pd.concat(tables, axis=1)
        frame.columns = column_names
        clocks = frame["Время"].astype("string").str.strip()
        clocks = clocks.where(clocks.str.contains(":"), clocks + ":00")
        frame.index = pd.DatetimeIndex(
            pd.to_datetime(
                str(year) + "." + frame["Дата"].astype("string").str.strip() + "." + clocks,
                format="%Y.%d.%m.%H:%M",
                errors="raise",
            ),
            name="Datetime",
        )
        frame = frame.drop(columns=["Время", "Дата"]).sort_index()
        # Some historical pages include observations from the last day of
        # the previous month. Preserve these source rows instead of rejecting
        # an otherwise valid page or silently assigning them another date.
        if (
            frame.index.hasnans
            or (frame.index < pd.Timestamp(first) - pd.Timedelta(days=1)).any()
            or (frame.index >= pd.Timestamp(last) + pd.Timedelta(days=1)).any()
        ):
            raise ValueError(
                "Observation dates fall outside the requested period and its preceding boundary day"
            )
        adjacent = (
            (frame.index < pd.Timestamp(first)) | (frame.index >= pd.Timestamp(last) + pd.Timedelta(days=1))
        ).sum()
    except (ValueError, IndexError, pd.errors.ParserError) as error:
        raise WeaclimError(f"Cannot parse the weather archive at {source}: {error}") from error
    frame.attrs.update(
        source=source, station_id=station_id, time_basis="UTC", adjacent_date_rows=int(adjacent)
    )
    return frame


def load_weaclim4period(
    station_id, start, end, out_dir, url=None, *, timeout=60, session=None, overwrite=False
):
    """Save native CSV for every calendar month intersecting start..end.

    Complete months are retained in full; use the reader's date selection
    when only part of a month is needed. Incomplete/current months refresh.
    """
    station_id = str(station_id).strip()
    first, last = pd.Timestamp(start).date(), min(pd.Timestamp(end).date(), date.today())
    if first > last:
        raise ValueError("start must not follow end or lie entirely in the future")
    if url is None:
        endpoint = "weather.php" if station_id.isdigit() else "usaweather.php"
        url = f"https://pogodaiklimat.ru/{endpoint}?"
    folder = Path(out_dir) / station_id
    folder.mkdir(parents=True, exist_ok=True)
    current = first.replace(day=1)
    while current <= last:
        target = folder / f"{station_id}_{current:%Y%m}.csv"
        month_end = date(current.year, current.month, monthrange(current.year, current.month)[1])
        reuse = target.exists() and not overwrite and month_end < date.today()
        if reuse:
            reuse = datetime.fromtimestamp(target.stat().st_mtime).date() > month_end
        if not reuse:
            frame = load_weaclim4month(
                station_id, current.year, current.month, url=url, timeout=timeout, session=session
            )
            atomic_write(target, frame.to_csv().encode("utf-8"))
        current = (current.replace(day=28) + timedelta(days=4)).replace(day=1)


def read_weaclim_dir(path, return_raw=False, *, start=None, end=None):
    """Read native monthly CSV files; latest source wins at repeated times."""
    from .storage import raw_files

    files = raw_files(path)
    if not files:
        raise FileNotFoundError(f"No PIK CSV/HTML files in {path}")
    frames = [read_weaclim_file(filename) for filename in files]
    from .processing import merge_observations

    frame = merge_observations(frames)
    if start is not None:
        frame = frame.loc[frame.index >= pd.Timestamp(start)]
    if end is not None:
        frame = frame.loc[frame.index < pd.Timestamp(end).normalize() + pd.Timedelta(days=1)]
    frame.attrs.update(time_basis="UTC")
    result = process_weaclim_data(frame)
    return (result, frame) if return_raw else result


LEGACY_COLUMNS = [
    "windd_str",
    "winds_str",
    "vis_str",
    "w_str",
    "cl_str",
    "t_str",
    "td_str",
    "f_str",
    "te_str",
    "tes_str",
    "comfort_str",
    "p0_str",
    "p_str",
    "t_min_str",
    "t_max_str",
    "prec_str",
    "prec24_str",
    "S_str",
]


def read_weaclim_file(path, station_id=None, *, year=None, month=None):
    """Read saved HTML, native monthly CSV, or legacy PIK L0; never download."""
    path = Path(path)
    match = re.match(r"([A-Za-z0-9]+)_(\d{4})(\d{2})", path.name)
    station_id = str(station_id) if station_id is not None else (match[1] if match else path.stem)
    if path.suffix.lower() == ".html":
        if year is None:
            year = int(match[2]) if match else None
        if month is None:
            month = int(match[3]) if match else None
        if year is None or month is None:
            raise ValueError("HTML requires year/month or an ID_YYYYMM.html filename")
        return parse_weaclim_html(path.read_bytes(), station_id, year, month, source=path.resolve().as_uri())
    text = path.read_text(encoding="utf-8-sig")
    delimiter = ";" if ";" in text.splitlines()[0] else ","
    frame = pd.read_csv(StringIO(text), sep=delimiter)
    time_column = "Datetime" if "Datetime" in frame.columns else "time"
    if time_column not in frame:
        raise WeaclimError(f"No native observation time in {path}")
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame.pop(time_column), errors="raise"), name="Datetime")
    frame = frame.rename(columns=dict(zip(LEGACY_COLUMNS, column_names[2:])))
    if not set(column_names[2:]).issubset(frame.columns):
        raise WeaclimError(f"Missing native PIK fields in {path}")
    if frame.index.hasnans:
        raise WeaclimError(f"Missing timestamps in {path}")
    frame.attrs.update(source=path.resolve().as_uri(), station_id=station_id, time_basis="UTC")
    return frame.sort_index(kind="stable")


def read_raw(path, *, start=None, end=None):
    """Merge a station's original HTML/native CSV files, offline.

    Args:
        path: Station folder containing saved HTML or native monthly CSV.
        start: Optional first inclusive UTC calendar date.
        end: Optional last inclusive UTC calendar date.

    Returns:
        pandas.DataFrame with native fields and a naive UTC Datetime index.
        File priority is modification time, then name; the latest whole row
        wins at repeated times. Source files are not modified.
    """
    files = raw_files(path)
    if not files:
        raise FileNotFoundError(f"No PIK inputs in {path}")
    result = merge_observations(read_weaclim_file(p) for p in files)
    if start is not None:
        result = result.loc[result.index >= pd.Timestamp(start)]
    if end is not None:
        result = result.loc[result.index < pd.Timestamp(end).normalize() + pd.Timedelta(days=1)]
    return result


def repair_html_files(paths, backup_dir, *, timeout=60, request_delay=3, session=None):
    """Re-fetch named ID_YYYYMM.html pages; verify before atomic replacement.

    Backups are keyed by the old checksum and never overwritten. A failed
    download leaves the original file in place. L0 is not rebuilt here.

    Args:
        paths: Iterable of saved files named ID_YYYYMM.html.
        backup_dir: Destination for checksum-named original backups.
        timeout: Request timeout in seconds (default 60).
        request_delay: Pause in seconds for an owned session (default 3).
        session: Optional caller-owned requests.Session.

    Returns:
        pandas.DataFrame with repair statuses, backup paths and errors.
    """
    import shutil

    rows = []
    backup_dir = Path(backup_dir).resolve()
    own = create_session(timeout=timeout, delay=request_delay) if session is None else nullcontext(session)
    with own as client:
        for value in paths:
            path = Path(value).resolve()
            row = {"file": str(path), "status": "failed", "error": ""}
            published = False
            backup = None
            try:
                match = re.fullmatch(r"([A-Za-z0-9]+)_(\d{4})(\d{2})\.html", path.name)
                if not match:
                    raise ValueError("Expected ID_YYYYMM.html")
                station, year, month = match[1], int(match[2]), int(match[3])
                old_sha = sha256(path)
                frame, content = load_weaclim4month(
                    station, year, month, session=client, timeout=timeout, return_html=True
                )
                if frame.empty:
                    raise WeaclimError("No observations returned; original kept")
                check = parse_weaclim_html(content, station, year, month)
                pd.testing.assert_frame_equal(frame, check, check_freq=False)
                backup = backup_dir / station / f"{path.stem}.{old_sha[:16]}.html"
                if backup == path:
                    raise ValueError("Backup must differ from the source")
                backup.parent.mkdir(parents=True, exist_ok=True)
                if not backup.exists():
                    shutil.copy2(path, backup)
                if sha256(backup) != old_sha or sha256(path) != old_sha:
                    raise ValueError("Original or backup changed; replacement cancelled")
                atomic_write(path, content)
                published = True
                verified = read_weaclim_file(path, station)
                pd.testing.assert_frame_equal(frame, verified, check_freq=False)
                row.update(
                    status="repaired",
                    rows=len(frame),
                    backup=str(backup),
                    sha256=sha256(path),
                    first_utc=str(frame.index.min()),
                    last_utc=str(frame.index.max()),
                )
            except (requests.RequestException, OSError, ValueError, WeaclimError, AssertionError) as error:
                if published and backup is not None:
                    atomic_write(path, backup.read_bytes())
                    row["rolled_back"] = True
                row["error"] = str(error)
            rows.append(row)
    return pd.DataFrame(rows)


def download_stations(
    station_ids,
    start,
    end,
    out_dir,
    *,
    overwrite=False,
    timeout=60,
    request_delay=1,
    session=None,
    url="https://pogodaiklimat.ru/weather.php?",
):
    """Save original HTML for all calendar months touched by the date range.

    Empty valid pages are saved and reported as empty. Other stations keep
    downloading after a failure; BatchError.stations contains all results.

    Args:
        station_ids: Iterable of station IDs, strings or integers.
        start: First inclusive UTC date, ISO string or date object.
        end: Last inclusive UTC date, clipped to today.
        out_dir: Raw root containing station folders and stations.csv.
        overwrite: Re-fetch cached historical months (default False).
        timeout: Request timeout in seconds (default 60).
        request_delay: Pause in seconds for an owned session (default 1).
        session: Optional caller-owned requests.Session.
        url: Override the provider's base archive URL.

    Returns:
        pandas.DataFrame of station results. Files are original HTML bytes;
        observations are not normalized here.
    """
    if isinstance(station_ids, (str, bytes)):
        raise TypeError("station_ids must be a list")
    stations = list(dict.fromkeys(str(value).strip() for value in station_ids))
    first, last = pd.Timestamp(start).date(), min(pd.Timestamp(end).date(), date.today())
    if not stations or first > last:
        raise ValueError("A nonempty station list and valid date range are required")
    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    catalog_path = root / "stations.csv"
    previous = (
        pd.read_csv(catalog_path, sep=";", dtype=str, keep_default_na=False).to_dict("records")
        if catalog_path.exists()
        else []
    )
    catalog = {row["station_id"]: row for row in previous}
    reports = []
    own = create_session(timeout=timeout, delay=request_delay) if session is None else nullcontext(session)
    with own as client:
        for station in stations:
            if not station.isalnum():
                raise ValueError("Invalid station identifier")
            row = {
                "station_id": station,
                "status": "complete",
                "time_basis": "UTC",
                "rows": 0,
                "files": 0,
                "error": "",
            }
            current = first.replace(day=1)
            folder = root / station
            folder.mkdir(exist_ok=True)
            try:
                while current <= last:
                    target = folder / f"{station}_{current:%Y%m}.html"
                    month_end = date(current.year, current.month, monthrange(current.year, current.month)[1])
                    cached = target.exists() and not overwrite and month_end < date.today()
                    cached = cached and datetime.fromtimestamp(target.stat().st_mtime).date() > month_end
                    if cached:
                        try:
                            frame = read_weaclim_file(target, station)
                        except (ValueError, WeaclimError):
                            cached = False
                    if not cached:
                        frame, original = load_weaclim4month(
                            station,
                            current.year,
                            current.month,
                            url=url,
                            timeout=timeout,
                            session=client,
                            return_html=True,
                        )
                        atomic_write(target, original)
                    row["rows"] += len(frame)
                    row["files"] += 1
                    current = (current.replace(day=28) + timedelta(days=4)).replace(day=1)
                if row["rows"] == 0:
                    row["status"] = "empty"
            except (requests.RequestException, WeaclimError, OSError, ValueError) as error:
                row.update(status="failed", error=str(error))
            catalog[station] = row
            reports.append(row)
            atomic_write(
                catalog_path, pd.DataFrame(catalog.values()).to_csv(sep=";", index=False).encode("utf-8")
            )
    result = pd.DataFrame(reports)
    if (result.status == "failed").any():
        raise BatchError("Some PIK stations failed", result)
    return result


def build_l0(raw_dir, out_dir=None, station_ids=None, *, normalized=False, overwrite=True):
    """Build flat UTC files; legacy PIK fields remain the default disk format.

    normalized=True writes the common nine-field DatetimeUTC schema.
    Existing history is retained when only recent raw files are available.

    Args:
        raw_dir: Raw archive root containing station subdirectories.
        out_dir: Destination outside raw; defaults to raw_dir.parent/'L0'.
        station_ids: Selected IDs, or None to discover station folders.
        normalized: True writes nine common fields and a timezone-aware
            DatetimeUTC index. False (default) retains PIK fields and UTC time.
            None preserves each existing station's schema and uses native
            fields for new stations. An existing normalized L0 cannot be
            converted back to native fields.
        overwrite: Process existing outputs (default True).

    Returns:
        pandas.DataFrame with processing statuses, row counts and output paths.
    """
    raw_dir = Path(raw_dir).resolve()
    out_dir = (Path(out_dir) if out_dir is not None else raw_dir.parent / "L0").resolve()
    if out_dir == raw_dir or raw_dir in out_dir.parents:
        raise ValueError("L0 output must be outside raw")
    stations = (
        list(station_ids)
        if station_ids is not None
        else sorted(p.name for p in raw_dir.iterdir() if p.is_dir() and p.name.isalnum())
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for value in stations:
        station = str(value)
        target = out_dir / f"{station}.csv"
        row = {"station_id": station, "status": "no_data", "rows": 0, "error": ""}
        try:
            files = raw_files(raw_dir / station)
            before = snapshot_raw_files(raw_dir / station)
            if not files:
                rows.append(row)
                continue
            if target.exists() and not overwrite:
                row["status"] = "exists"
                rows.append(row)
                continue
            native = read_raw(raw_dir / station)
            if native.empty:
                row["status"] = "empty"
                rows.append(row)
                continue
            existing_normalized = (
                target.exists() and "DatetimeUTC" in pd.read_csv(target, sep=";", nrows=0).columns
            )
            use_normalized = existing_normalized if normalized is None else normalized
            if target.exists():
                if existing_normalized:
                    if not use_normalized:
                        raise ValueError("Existing normalized L0 cannot be converted back to native fields")
                    old = pd.read_csv(target, sep=";", index_col="DatetimeUTC")
                    old.index = pd.DatetimeIndex(pd.to_datetime(old.index, utc=True))
                    prepared = merge_observations([old, normalize(native, "weaclim")])
                else:
                    native = merge_observations([read_weaclim_file(target, station), native])
                    prepared = normalize(native, "weaclim") if use_normalized else native
            else:
                prepared = normalize(native, "weaclim") if use_normalized else native
            if not use_normalized:
                prepared = prepared.rename(columns=dict(zip(column_names[2:], LEGACY_COLUMNS)))
                prepared.index.name = "time"
            content = prepared.to_csv(sep=";", index_label=prepared.index.name).encode("utf-8")
            if before != snapshot_raw_files(raw_dir / station):
                row.update(status="source_changed", error="Raw changed during processing")
                rows.append(row)
                continue
            atomic_write(target, content)
            write_json(
                target.with_suffix(".metadata.json"),
                {
                    "station_id": station,
                    "source": "Pogoda i Klimat",
                    "time_basis": "UTC",
                    "schema": "normalized-v1" if use_normalized else "PIK-legacy",
                    "observations": len(prepared),
                    "sha256": sha256(target),
                    "source_files": [p.name for p in files],
                },
            )
            row.update(
                status="complete",
                rows=len(prepared),
                first_utc=str(prepared.index.min()),
                last_utc=str(prepared.index.max()),
                output_file=str(target),
            )
        except (OSError, ValueError, WeaclimError) as error:
            row.update(status="failed", error=str(error))
        rows.append(row)
    result = pd.DataFrame(rows)
    atomic_write(out_dir / "processing_summary.csv", result.to_csv(sep=";", index=False).encode("utf-8"))
    if not result.empty and (result.status == "failed").any():
        raise BatchError("PIK L0 processing failed", result)
    return result
