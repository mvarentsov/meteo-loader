"""Download RP5 WMO/SYNOP archives and prepare UTC observations.

Original CSV.GZ responses and saved HTML remain unchanged on disk.
Readers return native fields with naive station-local timestamps; parsed
numeric fields use metric units. Common-schema L0 files use an aware UTC
index. WMO station numbers, rather than RP5 location IDs, identify stations.
METAR archives identified by ICAO codes are not supported.
"""

import gzip
import hashlib
import json
import re
import time
import zlib
from calendar import monthrange
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from io import StringIO
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import numpy as np
import pandas as pd
import requests
from .http import get_with_scheme_fallback
from bs4 import BeautifulSoup
from dateutil.relativedelta import relativedelta
from tqdm import tqdm


from .errors import RP5Error, RP5BatchError
from .http import create_session as _new_session
from .storage import (
    atomic_write as _atomic_write,
    snapshot_raw_files as _rp5_source_snapshot,
    read_station_list as read_station_list,
)
from .processing import process_rp5_data, _cloud_amount as _cloud_amount, _L0_COLUMNS

RP5_URL = "https://rp5.ru/"
_COOKIES = {
    "format": "csv",
    "f_enc": "utf",
    "value_t": "0",
    "value_p": "2",
    "value_wv": "0",
    "value_cc": "0",
    "value_pr": "0",
    "value_vv": "0",
    "value_h": "0",
    "value_sss": "0",
}
_REQUIRED_COLUMNS = {"T", "Po", "P", "U", "DD", "Ff", "ff10", "ff3", "N", "Cl", "Nh"}
_HTML_UNIT_CLASSES = {
    **dict.fromkeys(("T", "Tn", "Tx", "Td", "Tg"), "t_0"),
    **dict.fromkeys(("Po", "P", "Pa"), "p_2"),
    **dict.fromkeys(("Ff", "ff10", "ff3"), "wv_0"),
    "N": "cc_0",
    "Nh": "cc_0",
    "H": "h_0",
    "VV": "vv_0",
    "RRR": "pr_0",
    "sss": "sss_0",
}
_HTML_NUMERIC_COLUMNS = {
    "T",
    "Po",
    "P",
    "Pa",
    "U",
    "Ff",
    "ff10",
    "ff3",
    "Tn",
    "Tx",
    "Td",
    "tR",
    "Tg",
}
_RUSSIAN_MONTHS = dict(
    zip(
        (
            "января",
            "февраля",
            "марта",
            "апреля",
            "мая",
            "июня",
            "июля",
            "августа",
            "сентября",
            "октября",
            "ноября",
            "декабря",
        ),
        range(1, 13),
    )
)


class _StationPageParser(HTMLParser):
    """Read station identity and offset inputs, including unquoted attributes."""

    def __init__(self):
        super().__init__()
        self.values = {}
        self.coordinates = []
        self.map_content = ""
        self.page_title = ""
        self._in_heading = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "h1":
            self._in_heading = True
        if tag == "input":
            name = attrs.get("name")
            if name in {"wmo_id", "time_zone_add", "f_time_zone_add", "s_time_zone_add"}:
                self.values.setdefault(name, []).append(attrs.get("value"))
        if attrs.get("id") == "mapa":
            self.map_content = attrs.get("data-content", "")
        match = re.search(
            r"\bshow_map\(\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*,",
            attrs.get("onclick", ""),
        )
        if match:
            self.coordinates.append((float(match[1]), float(match[2])))

    def handle_endtag(self, tag):
        if tag == "h1":
            self._in_heading = False

    def handle_data(self, data):
        if self._in_heading:
            self.page_title += data


def _station_number(station_id):
    station_id = str(station_id).strip()
    if not re.fullmatch(r"[0-9]{5}", station_id):
        raise ValueError("station_id must be a five-digit WMO number, e.g. 23078")
    return station_id


def _as_date(value):
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp):
        raise ValueError("A valid calendar date is required")
    return timestamp.date()


def _date_range(start, end):
    start, end = _as_date(start), _as_date(end)
    if start > end:
        raise ValueError("start must not be later than end")
    end = min(end, date.today())
    if start > end:
        raise ValueError("The requested period is entirely in the future")
    return start, end


def _next_month(day):
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def _get_archive_page(client, target, timeout):
    for _ in range(6):
        response = client.get(
            target,
            headers={"User-Agent": "Mozilla/5.0"},
            allow_redirects=False,
            timeout=timeout,
        )
        response.raise_for_status()
        if not response.is_redirect:
            response.encoding = "utf-8"
            return response
        location = response.headers["Location"]
        # rp5 sends raw UTF-8 Cyrillic in Location. HTTP headers expose
        # those bytes as Latin-1; normalize before requests encodes the URL.
        try:
            location = location.encode("latin-1").decode("utf-8")
        except UnicodeError:
            pass
        target = urljoin(response.url, location)
        if urlsplit(target).scheme not in {"http", "https"}:
            raise RP5Error("rp5 returned a non-HTTP archive redirect")
    raise RP5Error("Too many redirects while reading the rp5 station page")


def _station_page(station_id, url, timeout, session):
    station_id = _station_number(station_id)
    base_url = url.rstrip("/") + "/"
    target = urljoin(base_url, f"archive.php?wmo_id={station_id}&lang=ru")
    with nullcontext(session) if session is not None else _new_session() as client:
        response = _get_archive_page(client, target, timeout)
        parser = _StationPageParser()
        parser.feed(response.text)

    station_values = parser.values.get("wmo_id", [])
    if not station_values or any(value != station_id for value in station_values):
        raise RP5Error(f"The rp5 page does not identify WMO station {station_id}")
    return parser, response.url


def _page_utc_offset(parser, station_id):
    values = [value for name, items in parser.values.items() if name != "wmo_id" for value in items]
    if not values:
        raise RP5Error(f"No UTC offset found on the rp5 page for station {station_id}")
    try:
        offsets = [float(value) for value in values]
    except (TypeError, ValueError) as error:
        raise RP5Error("Invalid UTC offset on the rp5 station page") from error
    if any(not np.isfinite(offset) or abs(offset) >= 24 for offset in offsets):
        raise RP5Error("Invalid UTC offset on the rp5 station page")
    if len(set(offsets)) != 1:
        raise RP5Error("Conflicting UTC offsets on the rp5 station page")
    return offsets[0]


def get_rp5_utc_offset(station_id, url=RP5_URL, *, timeout=60, session=None):
    """Read the station page's current local-minus-UTC offset.

    Parameters
    ----------
    station_id : str or int
        Five-digit WMO station number. Pass a string to preserve a leading
        zero; an RP5 location ID or ICAO code is not supported.
    url : str, default RP5_URL
        RP5 base URL used to resolve provider pages and endpoints.
    timeout : float, default 60
        Timeout in seconds for each HTTP request.
    session : requests.Session, optional
        Caller-owned session. It remains open after the operation.

    Returns
    -------
    float
        Current offset in hours, such that UTC = local time - offset.

    Raises
    ------
    RP5Error
        The page does not identify the station or a usable offset.
    requests.RequestException
        A network request or HTTP status check fails.

    Notes
    -----
    No files are written. The current offset is not a historical timezone or
    DST rule and must be checked before applying it to older observations.

    See Also
    --------
    get_rp5_station_info
    """
    station_id = _station_number(station_id)
    parser, _ = _station_page(station_id, url, timeout, session)
    return _page_utc_offset(parser, station_id)


def get_rp5_station_info(station_id, url=RP5_URL, *, timeout=60, session=None):
    """Read RP5 page metadata and its current UTC offset.

    Parameters
    ----------
    station_id : str or int
        Five-digit WMO station number. Pass a string to preserve a leading
        zero; an RP5 location ID or ICAO code is not supported.
    url : str, default RP5_URL
        RP5 base URL used to resolve provider pages and endpoints.
    timeout : float, default 60
        Timeout in seconds for each HTTP request.
    session : requests.Session, optional
        Caller-owned session. It remains open after the operation.

    Returns
    -------
    dict
        Keys station_id, name, latitude, longitude, elevation_m,
        utc_offset_hours, geography_source and source_url. Missing geographic
        values are None; coordinates use degrees and elevation uses metres
        above sea level.

    Raises
    ------
    RP5Error
        Station identity, coordinates or UTC offset cannot be validated.
    requests.RequestException
        A network request or HTTP status check fails.

    Notes
    -----
    Coordinates and elevation describe RP5's forecast/map point, not a
    verified instrument-site passport. The name initially comes from the page
    title; the batch downloader can replace it with the native CSV station
    name. The current offset does not encode historical timezone rules. No
    files are written.

    See Also
    --------
    get_rp5_utc_offset
    download_stations
    """
    station_id = _station_number(station_id)
    parser, source_url = _station_page(station_id, url, timeout, session)
    latitude, longitude = parser.coordinates[0] if parser.coordinates else (None, None)
    if latitude is not None and not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise RP5Error(f"Invalid map coordinates for station {station_id}")
    height = re.search(r";\s*([+-]?\d+(?:[.,]\d+)?)\s*м\b", parser.map_content)
    return {
        "station_id": station_id,
        "name": parser.page_title.strip() or station_id,
        "latitude": latitude,
        "longitude": longitude,
        "elevation_m": float(height[1].replace(",", ".")) if height else None,
        "utc_offset_hours": _page_utc_offset(parser, station_id),
        "geography_source": "rp5 forecast/map point",
        "source_url": source_url,
    }


def _html_station(soup, expected=None):
    values = {field.get("value") for field in soup.find_all("input", attrs={"name": "wmo_id"})}
    if len(values) != 1:
        raise RP5Error("The rp5 HTML page does not identify a unique WMO station")
    station_id = values.pop()
    if not station_id or not re.fullmatch(r"[0-9]{5}", station_id):
        raise RP5Error("Invalid WMO station number on the rp5 HTML page")
    if expected is not None and station_id != expected:
        raise RP5Error(f"The rp5 HTML page does not identify WMO station {expected}")
    return station_id


def _html_value(cell, column):
    unit_class = _HTML_UNIT_CLASSES.get(column)
    selected = cell.find(class_=unit_class) if unit_class else None
    if unit_class and selected is None:
        prefix = unit_class.rsplit("_", 1)[0] + "_"
        if cell.find(class_=re.compile(r"^" + prefix + r"\d+$")) is not None:
            raise RP5Error(f"Missing metric unit {unit_class} in the HTML field {column}")
    text = " ".join((selected if selected is not None else cell).get_text(" ", strip=True).split())
    text = text.replace("−", "-")
    if not text:
        return np.nan
    if column == "Ff" and text.casefold() == "штиль":
        return 0.0
    if column in {"Ff", "ff10", "ff3"}:
        text = re.sub(r"\s*м/с\s*", "", text).strip(" ()")
    if column in _HTML_NUMERIC_COLUMNS:
        try:
            return float(text.replace(",", "."))
        except ValueError as error:
            raise RP5Error(f"Invalid numeric value in the HTML field {column}: {text!r}") from error
    if column in {"H", "VV", "RRR", "sss"} and re.fullmatch(r"[+-]?\d+(?:[.,]\d+)?", text):
        return float(text.replace(",", "."))
    # Cloud amounts include descriptive categories; do not replace traces or
    # bounded visibility/cloud heights with an arbitrary numeric estimate.
    return text


def _html_day(cell, previous, end):
    text = cell.get_text(" ", strip=True).casefold()
    match = re.search(r"(\d{1,2})\s*(" + "|".join(_RUSSIAN_MONTHS) + r")\b", text)
    year_match = re.search(r"\b(\d{4})\s*г", text)
    if match is None:
        raise RP5Error(f"Invalid date in the rp5 HTML table: {text!r}")
    day, month = int(match[1]), _RUSSIAN_MONTHS[match[2]]
    year = int(year_match[1]) if year_match else (previous or end).year
    if not year_match and month > (previous or end).month:
        year -= 1  # The HTML table runs backwards across New Year.
    try:
        return date(year, month, day)
    except ValueError as error:
        raise RP5Error(f"Invalid date in the rp5 HTML table: {text!r}") from error


def _parse_html_archive(soup, end):
    table = soup.find(id="archiveTable")
    rows = table.find_all("tr") if table is not None else []
    if not rows:
        raise RP5Error("No archiveTable found in the rp5 HTML response")
    header = rows[0].find_all(["td", "th"], recursive=False)
    columns = [cell.get_text(" ", strip=True) for cell in header[1:]]
    if (
        not header
        or header[0].get("colspan") != "2"
        or not _REQUIRED_COLUMNS.issubset(columns)
        or len(set(columns)) != len(columns)
    ):
        raise RP5Error("Unexpected header in the rp5 HTML archive table")
    records, times, current_day = [], [], None
    for row in rows[1:]:
        cells = row.find_all("td", recursive=False)
        if cells and "cl_dt" in cells[0].get("class", []):
            current_day = _html_day(cells.pop(0), current_day, end)
        if (
            current_day is None
            or len(cells) != len(columns) + 1
            or not any(name.startswith("cl_hr") for name in cells[0].get("class", []))
        ):
            raise RP5Error("Unexpected row in the rp5 HTML archive table")
        hour = cells[0].get_text(" ", strip=True)
        if not re.fullmatch(r"\d{1,2}(?::\d{2})?", hour):
            raise RP5Error(f"Invalid observation hour in the rp5 HTML table: {hour!r}")
        try:
            parts = [int(part) for part in hour.split(":")]
            times.append(
                datetime.combine(current_day, datetime.min.time()).replace(
                    hour=parts[0],
                    minute=parts[1] if len(parts) == 2 else 0,
                )
            )
        except ValueError as error:
            raise RP5Error(f"Invalid observation hour in the rp5 HTML table: {hour!r}") from error
        if current_day > end:
            raise RP5Error("The rp5 HTML page ignored the requested end date")
        records.append([_html_value(cell, column) for column, cell in zip(columns, cells[1:])])
    return pd.DataFrame(records, columns=columns, index=pd.DatetimeIndex(times, name="Datetime")).sort_index()


def load_rp5_html(station, pe=7, end=None, *, url=RP5_URL, timeout=60, session=None):
    """Read a public HTML archive window into a native DataFrame.

    Parameters
    ----------
    station : str or int
        Five-digit WMO ID or full RP5 archive-page URL. RP5 location IDs and
        ICAO/METAR archives are not supported.
    pe : {1, 7, 30}, default 7
        Archive-page period selector, in days. The server determines the exact
        first and last observation.
    end : str or datetime.date, optional
        Last local calendar date, default today. Future dates are clipped to
        today.
    url : str, default RP5_URL
        RP5 base URL used to resolve provider pages and endpoints.
    timeout : float, default 60
        Timeout in seconds for each HTTP request.
    session : requests.Session, optional
        Caller-owned session. It remains open after the operation.

    Returns
    -------
    pandas.DataFrame
        Native fields with a sorted, naive station-local Datetime index. attrs
        contains source, station_id, time_basis, utc_offset_hours, pe,
        end_date and units. Empty values are NaN; descriptions, ranges and
        precipitation traces remain text.

    Raises
    ------
    ValueError
        The period, station identifier or end date is invalid.
    RP5Error
        The page structure, station identity, requested period or requested
        date cannot be validated.
    requests.RequestException
        A network request or HTTP status check fails.

    Notes
    -----
    A page GET followed by the archive-form POST is used; CSV export endpoints
    are not used. Parsing selects Celsius, hPa, m/s, percent cloud cover,
    metres for cloud height, kilometres for visibility, millimetres for
    precipitation and centimetres for snow, independently of page display
    settings. This function writes no files and does not normalize fields or
    convert to UTC.

    See Also
    --------
    parse_rp5_html
    read_raw
    normalize
    """
    if isinstance(pe, bool) or not isinstance(pe, (int, np.integer)) or pe not in {1, 7, 30}:
        raise ValueError("pe must be 1, 7 or 30 days")
    end = min(_as_date(end) if end is not None else date.today(), date.today())
    station = str(station).strip()
    if urlsplit(station).scheme in {"http", "https"} and urlsplit(station).netloc:
        target, station_id = station, None
    else:
        station_id = _station_number(station)
        target = urljoin(url.rstrip("/") + "/", f"archive.php?wmo_id={station_id}&lang=ru")
    with nullcontext(session) if session is not None else _new_session() as client:
        page = _get_archive_page(client, target, timeout)
        soup = BeautifulSoup(page.text, "html.parser")
        station_id = _html_station(soup, station_id)
        form = soup.find("form", attrs={"name": "farchive"})
        if form is None or form.get("method", "").lower() != "post":
            raise RP5Error("No archive-period form found on the rp5 HTML page")
        payload = {
            field["name"]: field.get("value", "")
            for field in form.find_all(
                "input",
                attrs={"type": "hidden", "name": True},
            )
        }
        payload.update(lang="ru", ArchDate=end.strftime("%d.%m.%Y"), pe=str(pe))
        target = urljoin(page.url, form.get("action") or page.url)
        if urlsplit(target).scheme not in {"http", "https"}:
            raise RP5Error("rp5 returned a non-HTTP archive form action")
        response = client.post(
            target,
            data=payload,
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0", "Referer": requests.utils.requote_uri(page.url)},
        )
        response.raise_for_status()
        response.encoding = "utf-8"
        soup = BeautifulSoup(response.text, "html.parser")
        _html_station(soup, station_id)
        selected = [
            field.get("value")
            for field in soup.find_all(
                "input",
                attrs={"name": "pe", "checked": True},
            )
        ]
        if selected != [str(pe)]:
            raise RP5Error("The rp5 HTML page did not select the requested pe period")
        parser = _StationPageParser()
        parser.feed(response.text)
        offset = _page_utc_offset(parser, station_id)
        frame = _parse_html_archive(soup, end)
    frame.attrs.update(
        source=response.url,
        station_id=station_id,
        time_basis="station-local",
        utc_offset_hours=offset,
        pe=int(pe),
        end_date=end.isoformat(),
        units={
            "T": "degC",
            "Tn": "degC",
            "Tx": "degC",
            "Td": "degC",
            "Tg": "degC",
            "Po": "hPa",
            "P": "hPa",
            "Pa": "hPa",
            "U": "%",
            "N": "%",
            "Nh": "%",
            "Ff": "m/s",
            "ff10": "m/s",
            "ff3": "m/s",
            "H": "m",
            "VV": "km",
            "RRR": "mm",
            "tR": "h",
            "sss": "cm",
        },
    )
    return frame


def _archive_text(content):
    try:
        if content.startswith(b"\x1f\x8b"):
            content = gzip.decompress(content)
        return content.decode("utf-8-sig")
    except (OSError, EOFError, UnicodeError, zlib.error) as error:
        raise RP5Error("rp5 returned an invalid GZ/UTF-8 archive") from error


def _archive_identity(content, station_id=None):
    """Validate identity without parsing or rewriting observation values."""
    text = _archive_text(content)
    match = re.search(r"WMO_ID\s*=\s*([0-9]{5})\b", text)
    if not match or (station_id is not None and match[1] != station_id):
        raise RP5Error(f"The archive does not identify WMO station {station_id or '(unknown)'}")
    name = re.search(r"^#\s*Метеостанция\s+(.+?),\s*[^,\r\n]+,\s*WMO_ID", text, re.MULTILINE)
    return {"station_id": match[1], "name": name[1].strip() if name else None}


def _parse_archive(content, station_id):
    _archive_identity(content, station_id)
    text = _archive_text(content)
    try:
        # Data rows have a trailing ';' that is absent from the header.
        # index_col=False prevents pandas from treating local time as an index
        # implicitly and shifting all meteorological columns by one position.
        frame = pd.read_csv(StringIO(text), sep=";", comment="#", index_col=False)
        if not _REQUIRED_COLUMNS.issubset(frame.columns):
            raise ValueError("Required SYNOP columns are missing")
        time_column = frame.columns[0]
        if not time_column.startswith("Местное время"):
            raise ValueError("Expected the Russian local-time CSV header")
        frame.index = pd.DatetimeIndex(
            pd.to_datetime(frame.pop(time_column), format="%d.%m.%Y %H:%M", errors="raise"),
            name="Datetime",
        )
        if frame.index.hasnans:
            raise ValueError("An observation has no timestamp")
    except (ValueError, IndexError, pd.errors.ParserError) as error:
        raise RP5Error("Cannot parse the rp5 SYNOP CSV archive") from error
    frame = frame.sort_index()
    frame.attrs.update(source=RP5_URL, station_id=station_id, time_basis="station-local")
    return frame


def _select_dates(frame, start=None, end=None):
    if start is not None:
        frame = frame.loc[frame.index >= pd.Timestamp(_as_date(start))]
    if end is not None:
        # Include the whole end date, regardless of the observation hour.
        frame = frame.loc[frame.index < pd.Timestamp(_as_date(end)) + pd.Timedelta(days=1)]
    return frame


def load_rp5(station_id, start, end, url=RP5_URL, *, timeout=60, session=None):
    """Download the original CSV.GZ response for a local-date interval.

    Parameters
    ----------
    station_id : str or int
        Five-digit WMO station number. Pass a string to preserve a leading
        zero; an RP5 location ID or ICAO code is not supported.
    start, end : str or datetime.date
        Inclusive station-local calendar dates. ISO strings and date objects
        are accepted; future end dates are clipped to today.
    url : str, default RP5_URL
        RP5 base URL used to resolve provider pages and endpoints.
    timeout : float, default 60
        Timeout in seconds for each HTTP request.
    session : requests.Session, optional
        Caller-owned session. It remains open after the operation.

    Returns
    -------
    bytes
        Validated GZ response body, including its native preamble, Russian
        column names, local timestamps, row order and descriptive values.

    Raises
    ------
    ValueError
        The station or date range is invalid.
    RP5Error
        No export link, valid GZ archive or matching station identity is
        returned.
    requests.RequestException
        A network request or HTTP status check fails.

    Notes
    -----
    The export is requested in Russian UTF-8 with hPa pressures. No
    observation DataFrame is built and no files are written. An internally
    created session is closed on exit. Use parse_rp5_csv or read_rp5_file to
    read observations separately.

    See Also
    --------
    parse_rp5_csv
    load_rp54period
    download_stations
    """
    station_id = _station_number(station_id)
    start, end = _date_range(start, end)
    base_url = url.rstrip("/") + "/"
    payload = {
        "wmo_id": station_id,
        "a_date1": start.strftime("%d.%m.%Y"),
        "a_date2": end.strftime("%d.%m.%Y"),
        "f_ed3": start.month,
        "f_ed4": start.month,
        "f_ed5": start.day,
        "f_pe": "1",
        "f_pe1": "2",
        "lng_id": "2",
    }
    headers = {
        "User-Agent": "meteo-loader/0.1",
        "Referer": urljoin(base_url, f"archive.php?wmo_id={station_id}&lang=ru"),
    }
    with nullcontext(session) if session is not None else _new_session() as client:
        response = client.post(
            urljoin(base_url, "responses/reFileSynop.php"),
            data=payload,
            cookies=_COOKIES,
            headers=headers,
            timeout=timeout,
        )
        response.raise_for_status()
        response.encoding = "utf-8"
        # The response embeds the <a> element inside a JavaScript string.
        # Extract its URL without executing the script or guessing a filename.
        link = re.search(
            r"href\s*=\s*['\"]?([^'\"\s<>]+\.csv\.gz(?:\?[^'\"\s<>]*)?)",
            unescape(response.text),
            re.IGNORECASE,
        )
        if link is None:
            raise RP5Error(
                f"rp5 returned no CSV/GZ link for station {station_id}, "
                f"{start}..{end}. Check data availability or the export form."
            )
        archive = get_with_scheme_fallback(
            client,
            urljoin(base_url, link[1]),
            headers={**headers, "Accept-Encoding": "identity"},
            timeout=timeout,
        )
        archive.raise_for_status()
        content = archive.content
        if not content.startswith(b"\x1f\x8b"):
            raise RP5Error("rp5 returned no GZ archive at the export link")
        _archive_identity(content, station_id)
    return content


def parse_rp5_html(content, station_id=None, *, end=None, source=RP5_URL):
    """Parse a saved RP5 HTML page without network access.

    Parameters
    ----------
    content : bytes or str
        Original UTF-8 HTML content.
    station_id : str or int, optional
        Expected five-digit WMO ID. None reads the identity from the page.
    end : str or datetime.date, optional
        Reference end date for inferring omitted years and checking
        observation dates. Defaults to today; supply the known end date for
        historical pages when needed.
    source : str, default RP5_URL
        Source label stored in DataFrame.attrs; no request is made to it.

    Returns
    -------
    pandas.DataFrame
        Sorted native RP5 fields indexed by naive station-local Datetime.
        Descriptive values and missing observations are retained; no UTC
        conversion is performed.

    Raises
    ------
    RP5Error
        The page, station identity, timestamps or UTC-offset metadata are
        invalid.
    ValueError
        The supplied station number or reference date is invalid.

    Notes
    -----
    attrs records source, station_id, time_basis and the page's current
    utc_offset_hours. Input bytes are not modified and no files are written.

    See Also
    --------
    load_rp5_html
    normalize
    """
    text = content if isinstance(content, str) else _archive_text(content)
    soup = BeautifulSoup(text, "html.parser")
    station_id = _html_station(soup, _station_number(station_id) if station_id is not None else None)
    frame = _parse_html_archive(soup, _as_date(end) if end is not None else date.today())
    parser = _StationPageParser()
    parser.feed(text)
    frame.attrs.update(
        source=source,
        station_id=station_id,
        time_basis="station-local",
        utc_offset_hours=_page_utc_offset(parser, station_id),
    )
    return frame


def parse_rp5_csv(content, station_id=None):
    """Parse original RP5 CSV or CSV.GZ content into native fields.

    Parameters
    ----------
    content : bytes or str
        Original GZ bytes, UTF-8 CSV bytes or decoded CSV text.
    station_id : str or int, optional
        Expected WMO ID. None uses the station identity in the CSV preamble.

    Returns
    -------
    pandas.DataFrame
        Sorted native RP5 fields indexed by naive station-local Datetime.
        Descriptive values and missing observations are retained; no UTC
        conversion is performed.

    Raises
    ------
    RP5Error
        The archive, station identity, required fields or timestamps are
        invalid.
    ValueError
        The expected WMO ID is invalid.

    Notes
    -----
    The input is not modified. attrs records source, station_id and
    time_basis. No requests or file writes are performed.

    See Also
    --------
    load_rp5
    read_rp5_file
    """
    if isinstance(content, str):
        content = content.encode("utf-8")
    identity = _archive_identity(content, _station_number(station_id) if station_id is not None else None)
    return _parse_archive(content, identity["station_id"])


def load_rp54month(station_id, year, month, url=RP5_URL, *, timeout=60, session=None):
    """Download the original CSV.GZ bytes for one calendar month.

    Parameters
    ----------
    station_id : str or int
        Five-digit WMO station number. Pass a string to preserve a leading
        zero; an RP5 location ID or ICAO code is not supported.
    year, month : int
        Calendar year and month, with month from 1 through 12.
    url : str, default RP5_URL
        RP5 base URL used to resolve provider pages and endpoints.
    timeout : float, default 60
        Timeout in seconds for each HTTP request.
    session : requests.Session, optional
        Caller-owned session. It remains open after the operation.

    Returns
    -------
    bytes
        Original response body for the requested local month, ending today
        when the month is current.

    Raises
    ------
    ValueError
        The calendar month or station is invalid, or the month is entirely in
        the future.
    RP5Error
        A valid matching export cannot be obtained.
    requests.RequestException
        A network request or HTTP status check fails.

    Notes
    -----
    No files are written and no observations are parsed.

    See Also
    --------
    load_rp5
    load_rp54period
    """
    start = date(year, month, 1)
    end = date(year, month, monthrange(year, month)[1])
    return load_rp5(station_id, start, end, url, timeout=timeout, session=session)


def _intervals(start, end, step):
    if isinstance(step, int) and not isinstance(step, bool):
        step = relativedelta(months=step)
    if isinstance(step, timedelta):
        if step.seconds or step.microseconds:
            raise ValueError("step must contain whole calendar days")
    elif isinstance(step, relativedelta):
        if any(getattr(step, field) for field in ("hours", "minutes", "seconds", "microseconds")):
            raise ValueError("step must contain whole calendar days")
        if any(getattr(step, field) is not None for field in ("year", "month", "day", "weekday")):
            raise ValueError("step must be relative, e.g. relativedelta(months=1)")
        if step.days != int(step.days):
            raise ValueError("step must contain whole calendar days")
    else:
        raise TypeError("step must be a month count, relativedelta or timedelta")
    current, number = start, 1
    while current <= end:
        boundary = start + step * number
        if boundary <= current:
            raise ValueError("step must advance the date")
        yield current, min(end, boundary - timedelta(days=1))
        current, number = boundary, number + 1


def _validate_delay(request_delay):
    if not np.isfinite(request_delay) or request_delay < 0:
        raise ValueError("request_delay must be a finite non-negative number")


def load_rp54period(
    station_id,
    start,
    end,
    out_dir="rp5_data",
    url=RP5_URL,
    *,
    step=relativedelta(months=1),
    overwrite=False,
    timeout=60,
    request_delay=1.0,
    session=None,
):
    """Save original station exports split into download intervals.

    Parameters
    ----------
    station_id : str or int
        Five-digit WMO station number. Pass a string to preserve a leading
        zero; an RP5 location ID or ICAO code is not supported.
    start, end : str or datetime.date
        Inclusive station-local calendar dates. ISO strings and date objects
        are accepted; future end dates are clipped to today.
    out_dir : str or pathlib.Path, default "rp5_data"
        Raw root; files are written in its station-ID subdirectory.
    url : str, default RP5_URL
        RP5 base URL used to resolve provider pages and endpoints.
    step : int, dateutil.relativedelta.relativedelta or datetime.timedelta, optional
        Positive interval anchored to start. Integers count calendar months;
        timedeltas must contain whole days. The default is one calendar month.
    overwrite : bool, default False
        Request each interval again instead of using a valid completed cache.
    timeout : float, default 60
        Timeout in seconds for each HTTP request.
    request_delay : float, default 1.0
        Additional pause in seconds between downloaded intervals.
    session : requests.Session, optional
        Caller-owned session. It remains open after the operation.

    Returns
    -------
    list of pathlib.Path
        Paths in interval order, named ID_YYYYMMDD_YYYYMMDD.csv.gz. Cached
        paths are included.

    Raises
    ------
    ValueError, TypeError
        The station, date range, step or delay is invalid.
    RP5Error
        An interval does not return a valid matching archive.
    requests.RequestException
        A network request or HTTP status check fails.

    Notes
    -----
    Intervals are inclusive and non-overlapping. A historical file is reused
    only after validation and when saved after its end date. Current intervals
    and files saved before their end date was complete are refreshed. Bytes
    are published atomically without rewriting observations; successful
    earlier files survive a later failure.

    See Also
    --------
    download_stations
    read_raw
    """
    station_id = _station_number(station_id)
    start, end = _date_range(start, end)
    intervals = list(_intervals(start, end, step))
    _validate_delay(request_delay)
    station_dir = Path(out_dir) / station_id
    station_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    downloaded = False
    with nullcontext(session) if session is not None else _new_session() as client:
        for first, last in (progress := tqdm(intervals, desc=f"Loading rp5 data for {station_id}")):
            progress.set_postfix_str(f"{first}..{last}")
            path = station_dir / f"{station_id}_{first:%Y%m%d}_{last:%Y%m%d}.csv.gz"
            paths.append(path)
            if path.exists() and not overwrite and last < date.today():
                saved = datetime.fromtimestamp(path.stat().st_mtime).date()
                if saved > last:
                    try:
                        cached = path.read_bytes()
                        if not cached.startswith(b"\x1f\x8b"):
                            raise RP5Error("Not a GZ file")
                        _archive_identity(cached, station_id)
                        continue
                    except RP5Error:
                        pass  # Replace an invalid cache only after a successful download.
            if downloaded and request_delay:
                time.sleep(request_delay)
            content = load_rp5(station_id, first, last, url, timeout=timeout, session=client)
            _atomic_write(path, content)
            downloaded = True
    return paths


def load_rp5_stations(
    station_ids,
    start,
    end,
    out_dir,
    step=relativedelta(months=1),
    url=RP5_URL,
    *,
    overwrite=False,
    timeout=60,
    request_delay=1.0,
    refresh_metadata=True,
    session=None,
):
    """Download original station archives and maintain their catalog.

    Parameters
    ----------
    station_ids : iterable of str or int
        Five-digit WMO IDs; duplicates are removed in input order.
    start, end : str or datetime.date
        Inclusive station-local calendar dates. ISO strings and date objects
        are accepted; future end dates are clipped to today.
    out_dir : str or pathlib.Path
        Raw root containing station subdirectories and stations.csv.
    step : int, dateutil.relativedelta.relativedelta or datetime.timedelta, optional
        Download interval, default one calendar month. See load_rp54period.
    url : str, default RP5_URL
        RP5 base URL used to resolve provider pages and endpoints.
    overwrite : bool, default False
        Re-fetch intervals even when a valid historical cache is available.
    timeout : float, default 60
        Timeout in seconds for each HTTP request.
    request_delay : float, default 1.0
        Additional pause between period downloads; use 0 when session provides
        pacing.
    refresh_metadata : bool, default True
        Refresh station-page metadata. False reuses catalog metadata with a
        name and UTC offset; missing metadata is still fetched.
    session : requests.Session, optional
        Caller-owned session. It remains open after the operation.

    Returns
    -------
    pandas.DataFrame
        Requested catalog rows with station_id, name, latitude, longitude,
        elevation_m, utc_offset_hours, geography_source, source_url, status
        and error. attrs["files"] maps station IDs to downloaded or cached
        paths.

    Raises
    ------
    RP5BatchError
        A station failed. exception.stations contains the report after other
        stations have been attempted.
    ValueError, TypeError
        The station list or shared download options are invalid.

    Notes
    -----
    The canonical alias is download_stations. Original CSV.GZ bytes are saved
    without observation conversion. The UTF-8 semicolon-delimited catalog
    preserves other stations. Names are refined from native CSV preambles;
    coordinates and elevation refer to forecast/map points. Current offsets
    are not historical timezone rules.

    See Also
    --------
    load_rp54period
    build_l0
    """
    if isinstance(station_ids, (str, bytes)):
        raise TypeError("Pass a station list; use read_station_list() for a config file")
    station_ids = list(dict.fromkeys(_station_number(value) for value in station_ids))
    if not station_ids:
        raise ValueError("station_ids must not be empty")
    start, end = _date_range(start, end)
    list(_intervals(start, end, step))  # Validate before creating files or calling the site.
    _validate_delay(request_delay)
    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    catalog_path = root / "stations.csv"
    if catalog_path.exists():
        existing = pd.read_csv(catalog_path, sep=";", dtype={"station_id": str})
        if "station_id" not in existing or existing["station_id"].duplicated().any():
            raise ValueError(f"Invalid existing station catalog: {catalog_path}")
        rows = {row["station_id"]: row for row in existing.to_dict("records")}
    else:
        rows = {}
    files, failures = {}, []

    def save_catalog():
        columns = [
            "station_id",
            "name",
            "latitude",
            "longitude",
            "elevation_m",
            "utc_offset_hours",
            "geography_source",
            "source_url",
            "status",
            "error",
        ]
        catalog = pd.DataFrame(list(rows.values())).reindex(columns=columns)
        _atomic_write(catalog_path, catalog.to_csv(sep=";", index=False).encode("utf-8"))
        return catalog

    with nullcontext(session) if session is not None else _new_session() as client:
        for index, station_id in enumerate(station_ids):
            if index and request_delay:
                time.sleep(request_delay)
            row = {**rows.get(station_id, {}), "station_id": station_id, "status": "downloading", "error": ""}
            rows[station_id] = row
            try:
                (root / station_id).mkdir(parents=True, exist_ok=True)
                cached_metadata = (
                    isinstance(row.get("name"), str)
                    and bool(row["name"].strip())
                    and pd.notna(row.get("utc_offset_hours"))
                    and pd.notna(row.get("source_url"))
                )
                if refresh_metadata or not cached_metadata:
                    row.update(get_rp5_station_info(station_id, url, timeout=timeout, session=client))
                save_catalog()
                paths = load_rp54period(
                    station_id,
                    start,
                    end,
                    root,
                    url,
                    step=step,
                    overwrite=overwrite,
                    timeout=timeout,
                    request_delay=request_delay,
                    session=client,
                )
                files[station_id] = [str(path) for path in paths]
                identity = _archive_identity(paths[0].read_bytes(), station_id)
                if identity["name"]:
                    row["name"] = identity["name"]
                row["status"] = "complete"
            except (RP5Error, requests.RequestException, OSError, ValueError) as error:
                row.update(status="failed", error=str(error))
                for cached in sorted((root / station_id).glob("*.csv.gz")):
                    try:
                        identity = _archive_identity(cached.read_bytes(), station_id)
                    except (RP5Error, OSError):
                        continue
                    if identity["name"]:
                        row["name"] = identity["name"]
                    break
                failures.append(station_id)
            catalog = save_catalog()
    result = catalog.set_index("station_id").loc[station_ids].reset_index()
    result.attrs["files"] = files
    if failures:
        raise RP5BatchError(f"Failed stations: {', '.join(failures)}; see {catalog_path}", result)
    return result


def read_rp5_file(path, station_id=None):
    """Read one RP5 source file into native observation fields.

    Parameters
    ----------
    path : str or pathlib.Path
        Original CSV.GZ, original CSV, saved .html page or compatible legacy
        Datetime CSV.
    station_id : str or int, optional
        Expected WMO ID. Original CSV and HTML identities are validated when
        available.

    Returns
    -------
    pandas.DataFrame
        Sorted native RP5 fields indexed by naive station-local Datetime.
        Descriptive values and missing observations are retained; no UTC
        conversion is performed.

    Raises
    ------
    RP5Error
        The source has invalid identity, structure, fields or timestamps.
    ValueError
        The supplied station ID or legacy CSV cannot be read.
    OSError
        The file cannot be read.

    Notes
    -----
    Files remain unchanged and no requests are made. Metadata depends on the
    format: saved HTML provides a current offset, while CSV readers do not
    fetch one. For an explicit historical HTML reference date, call
    parse_rp5_html directly.

    See Also
    --------
    read_raw
    parse_rp5_csv, parse_rp5_html
    """
    path = Path(path)
    station_id = _station_number(station_id) if station_id is not None else None
    content = path.read_bytes()
    text = _archive_text(content)
    if path.suffix.lower() == ".html":
        return parse_rp5_html(content, station_id)
    if re.search(r"WMO_ID\s*=", text):
        identity = _archive_identity(content, station_id)
        return _parse_archive(content, identity["station_id"])
    if content.startswith(b"\x1f\x8b"):
        raise RP5Error(f"Missing station identity in {path}")
    frame = pd.read_csv(StringIO(text), index_col="Datetime")
    if not _REQUIRED_COLUMNS.issubset(frame.columns):
        raise RP5Error(f"Required rp5 columns are missing in {path}")
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame.index, errors="raise"), name="Datetime")
    if frame.index.hasnans:
        raise RP5Error(f"An observation has no timestamp in {path}")
    frame = frame.sort_index()
    frame.attrs.update(source=RP5_URL, time_basis="station-local")
    if station_id is not None:
        frame.attrs["station_id"] = station_id
    return frame


def read_rp5_dir(path, return_raw=False, *, start=None, end=None, processed=True):
    """Merge a station directory and optionally convert its fields.

    Parameters
    ----------
    path : str or pathlib.Path
        Station folder containing CSV.GZ, CSV or HTML inputs.
    return_raw : bool, default False
        Return both the processed and native tables when processed=True.
    start, end : str or datetime.date, optional
        Inclusive station-local calendar dates used to select rows.
    processed : bool, default True
        Convert native fields to the common nine columns. False returns only
        native fields and cannot be combined with return_raw=True.

    Returns
    -------
    pandas.DataFrame or tuple of pandas.DataFrame
        Processed fields by default, native fields when processed=False, or
        (processed, native) when return_raw=True. All retain the source index
        and station-local time basis; no UTC conversion is performed.

    Raises
    ------
    FileNotFoundError
        No supported input files are found.
    ValueError
        The date range or combination of return options is invalid.
    RP5Error
        An input is invalid or files identify different stations.

    Notes
    -----
    Files are ordered by increasing modification time, then filename. The
    final whole row wins at a duplicate timestamp, including NaN values. The
    operation is offline and leaves files unchanged.

    See Also
    --------
    read_raw
    normalize
    """
    if return_raw and not processed:
        raise ValueError("Use processed=False or return_raw=True, not both")
    if start is not None and end is not None and _as_date(start) > _as_date(end):
        raise ValueError("start must not be later than end")
    path = Path(path)
    files = sorted(
        [*path.glob("*.csv.gz"), *path.glob("*.csv"), *path.glob("*.html")],
        key=lambda item: (item.stat().st_mtime_ns, item.name),
    )
    if not files:
        raise FileNotFoundError(f"No rp5 CSV.GZ/CSV/HTML files in {path}")
    frames = []
    station_id = path.name if re.fullmatch(r"[0-9]{5}", path.name) else None
    for filename in files:
        frames.append(read_rp5_file(filename, station_id=station_id))
    identities = {frame.attrs.get("station_id") for frame in frames} - {None}
    if len(identities) > 1:
        raise RP5Error("The directory contains exports for different stations")
    raw = pd.concat(frames).sort_index(kind="stable")
    raw = raw.loc[~raw.index.duplicated(keep="last")]
    raw = _select_dates(raw, start, end)
    raw.attrs.update(source=RP5_URL, time_basis="station-local")
    if not processed:
        return raw
    result = process_rp5_data(raw)
    return (result, raw) if return_raw else result


def read_rp5_l0(path):
    """Read a prepared RP5 L0 CSV with an aware UTC index.

    Parameters
    ----------
    path : str or pathlib.Path
        UTF-8, semicolon-delimited RP5 L0 file with a DatetimeUTC index
        column.

    Returns
    -------
    pandas.DataFrame
        Sorted L0 fields indexed by aware UTC DatetimeUTC. attrs identifies
        RP5 and time_basis="UTC"; no local offset is subtracted.

    Raises
    ------
    OSError, ValueError
        The file or its timestamps cannot be read.

    Notes
    -----
    The canonical alias is read_l0. This reader labels the table as RP5; for
    normalized PIK CSV use pandas.read_csv and restore the index with
    pandas.to_datetime(..., utc=True).

    See Also
    --------
    build_l0
    """
    frame = pd.read_csv(path, sep=";", index_col="DatetimeUTC")
    if not set(_L0_COLUMNS).issubset(frame.columns):
        raise RP5Error(f"Required L0 columns are missing in {path}")
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame.index, utc=True, errors="raise"), name="DatetimeUTC")
    if frame.index.hasnans or frame.index.has_duplicates:
        raise RP5Error(f"Missing or duplicate UTC timestamps in {path}")
    frame = frame.apply(pd.to_numeric, errors="raise").sort_index()
    frame.attrs.update(source=RP5_URL, time_basis="UTC")
    return frame


def build_rp5_l0(
    raw_dir, out_dir=None, station_ids=None, *, overwrite=True, utc_offsets=None, preserve_history=False
):
    """Build flat common-schema UTC files from native RP5 inputs.

    Parameters
    ----------
    raw_dir : str or pathlib.Path
        Raw root with WMO station subdirectories and an optional stations.csv
        catalog.
    out_dir : str or pathlib.Path, optional
        Destination outside raw_dir, default raw_dir.parent / "L0".
    station_ids : iterable of str or int, optional
        Selected WMO IDs. None discovers five-digit station directory names.
    overwrite : bool, default True
        Rebuild existing station outputs.
    utc_offsets : mapping, optional
        WMO ID to constant local-minus-UTC hours. Values override catalog
        offsets and must be valid for the full source period.
    preserve_history : bool, default False
        Keep existing L0 rows absent from the available raw snapshot. Archive
        updates enable this mode automatically.

    Returns
    -------
    pandas.DataFrame
        Station report with station_id, status, input_files, rows, first_utc,
        last_utc, output_file and error. Deferred or empty inputs are
        represented by statuses.

    Raises
    ------
    RP5BatchError
        A station cannot be processed, including missing or invalid offsets.
        exception.stations includes the results of other stations.
    ValueError, TypeError
        The output location or station selection is invalid.
    FileNotFoundError
        The raw root does not exist.

    Notes
    -----
    The canonical alias is build_l0. Processing is offline. Duplicate local
    times use the newest file's entire row. UTC = local time - offset; offsets
    come from utc_offsets or raw/stations.csv. L0 is UTF-8,
    semicolon-delimited, with the nine common fields and aware DatetimeUTC.
    Station metadata, provenance JSON and processing_summary.csv are also
    written. Empty or invalid inputs preserve previous outputs. Raw changes
    during processing return source_changed and defer publication. No
    interpolation, gap filling or historical timezone inference is performed.

    See Also
    --------
    read_raw, read_l0
    normalize
    """
    raw_dir = Path(raw_dir).resolve()
    out_dir = (Path(out_dir) if out_dir is not None else raw_dir.parent / "L0").resolve()
    if not raw_dir.is_dir():
        raise FileNotFoundError(f"Raw directory does not exist: {raw_dir}")
    if out_dir == raw_dir or raw_dir in out_dir.parents:
        raise ValueError("L0 output must be outside the raw directory")
    if station_ids is None:
        station_ids = sorted(
            path.name for path in raw_dir.iterdir() if path.is_dir() and re.fullmatch(r"[0-9]{5}", path.name)
        )
    elif isinstance(station_ids, (str, bytes)):
        raise TypeError("station_ids must be a list, not a string")
    station_ids = list(dict.fromkeys(_station_number(value) for value in station_ids))
    if not station_ids:
        raise ValueError(f"No station directories in {raw_dir}")
    utc_offsets = {_station_number(key): value for key, value in (utc_offsets or {}).items()}

    catalog_path = raw_dir / "stations.csv"
    catalog = None
    if catalog_path.exists():
        catalog = pd.read_csv(
            StringIO(catalog_path.read_text(encoding="utf-8-sig")), sep=";", dtype={"station_id": str}
        )
        if "station_id" not in catalog or catalog["station_id"].duplicated().any():
            raise ValueError(f"Invalid station catalog: {catalog_path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    results, failures = [], []
    for station_id in station_ids:
        source_dir = raw_dir / station_id
        target = out_dir / f"{station_id}.csv"
        row = {
            "station_id": station_id,
            "status": "no_data",
            "input_files": 0,
            "rows": 0,
            "first_utc": "",
            "last_utc": "",
            "output_file": str(target) if target.exists() else "",
            "error": "",
        }
        try:
            before = _rp5_source_snapshot(source_dir)
            row["input_files"] = len(before)
            if not before:
                results.append(row)
                continue
            if target.exists() and not overwrite:
                row["status"] = "exists"
                results.append(row)
                continue
            native = read_rp5_dir(source_dir, processed=False)
            if native.empty:
                row["status"] = "empty"
                results.append(row)
                continue
            station = catalog.loc[catalog.station_id == station_id] if catalog is not None else None
            if station_id in utc_offsets:
                value, offset_source = utc_offsets[station_id], "argument"
            elif station is not None and not station.empty and "utc_offset_hours" in station:
                value, offset_source = station.iloc[0]["utc_offset_hours"], "raw/stations.csv"
            else:
                value, offset_source = None, "missing"
            try:
                offset = float(value)
            except (TypeError, ValueError) as error:
                raise RP5Error(f"Missing/invalid UTC offset for station {station_id}") from error
            if isinstance(value, (bool, np.bool_)) or not np.isfinite(offset) or abs(offset) >= 24:
                raise RP5Error(f"Missing/invalid UTC offset for station {station_id}")
            if native.index.tz is not None:
                raise RP5Error(f"Expected timezone-naive local timestamps in raw for {station_id}")
            prepared = process_rp5_data(native)
            prepared.index = (native.index - pd.Timedelta(hours=offset)).tz_localize("UTC")
            prepared.index.name = "DatetimeUTC"
            prepared.attrs.update(time_basis="UTC")
            previous_sha = None
            if preserve_history and target.exists():
                from .processing import merge_observations

                previous_sha = hashlib.sha256(target.read_bytes()).hexdigest()
                prepared = merge_observations([read_rp5_l0(target), prepared])
            content = prepared.to_csv(sep=";", index_label="DatetimeUTC").encode("utf-8")
            if _rp5_source_snapshot(source_dir) != before:
                row["status"] = "source_changed"
                row["error"] = "Raw inputs changed during processing; rerun this station"
                results.append(row)
                continue
            metadata = {
                "station_id": station_id,
                "previous_l0_sha256": previous_sha,
                "source": "Расписание Погоды, rp5.ru",
                "source_directory": str(source_dir),
                "time_basis": "UTC",
                "time_column": "DatetimeUTC",
                "source_time_basis": "station-local, timezone-naive",
                "source_utc_offset_hours": offset,
                "utc_offset_source": offset_source,
                "encoding": "UTF-8",
                "csv_delimiter": ";",
                "combined_csv": target.name,
                "observations": len(prepared),
                "first_utc_timestamp": str(prepared.index.min()),
                "last_utc_timestamp": str(prepared.index.max()),
                "source_first_local_timestamp": str(native.index.min()),
                "source_last_local_timestamp": str(native.index.max()),
                "columns": prepared.columns.tolist(),
                "units": {
                    "t2m": "degC",
                    "rh2m": "%",
                    "slp": "hPa",
                    "ps": "hPa",
                    "vel10m": "m/s",
                    "gust10m": "m/s",
                    "tcc": "tenths",
                    "lcc": "tenths",
                    "dir10m": "degrees (from)",
                },
                "source_files": [
                    {"name": name, "bytes": size, "mtime_ns": modified} for name, size, modified, _ in before
                ],
                "duplicate_policy": "latest source mtime, filename tie-break; entire row",
                "sha256": hashlib.sha256(content).hexdigest(),
                "built_at_utc": datetime.now(timezone.utc).isoformat(),
            }
            if catalog is not None:
                if not station.empty:
                    fields = [
                        "name",
                        "latitude",
                        "longitude",
                        "elevation_m",
                        "utc_offset_hours",
                        "geography_source",
                        "source_url",
                    ]
                    metadata["station_metadata"] = {}
                    for field in fields:
                        if field in station.columns:
                            value = station.iloc[0][field]
                            if pd.isna(value):
                                value = None
                            elif isinstance(value, np.generic):
                                value = value.item()
                            metadata["station_metadata"][field] = value
            _atomic_write(target, content)
            _atomic_write(
                out_dir / f"{station_id}.metadata.json",
                json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8"),
            )
            row.update(
                status="complete",
                rows=len(prepared),
                first_utc=str(prepared.index.min()),
                last_utc=str(prepared.index.max()),
                output_file=str(target),
            )
        except (RP5Error, OSError, ValueError) as error:
            row.update(status="failed", error=str(error))
            failures.append(station_id)
        results.append(row)

    if catalog is not None:
        # Download status belongs to raw. L0 processing status is reported
        # separately, so the copied station table contains only metadata.
        catalog = catalog.drop(columns=["status", "error"], errors="ignore")
        catalog["time_basis"] = "UTC"
        _atomic_write(out_dir / "stations.csv", catalog.to_csv(sep=";", index=False).encode("utf-8"))
    summary = pd.DataFrame(results)
    _atomic_write(out_dir / "processing_summary.csv", summary.to_csv(sep=";", index=False).encode("utf-8"))
    if failures:
        raise RP5BatchError(f"L0 processing failed for: {', '.join(failures)}; see {out_dir}", summary)
    return summary


download_stations = load_rp5_stations
build_l0 = build_rp5_l0
read_l0 = read_rp5_l0


def read_raw(path, *, start=None, end=None):
    """Read one station's files into a merged native RP5 table.

    Parameters
    ----------
    path : str or pathlib.Path
        Station folder, usually raw/<WMO_ID>, containing CSV.GZ, CSV or HTML.
    start, end : str or datetime.date, optional
        Inclusive source-local calendar dates for row selection.

    Returns
    -------
    pandas.DataFrame
        Sorted native RP5 fields indexed by naive station-local Datetime.
        Descriptive values and missing observations are retained; no UTC
        conversion is performed.

    Raises
    ------
    FileNotFoundError
        No supported input files are found.
    RP5Error, ValueError
        An input, station identity or date range is invalid.

    Notes
    -----
    No files are modified and no network requests are made. Later modification
    time, then filename, determines duplicate-row priority. Numeric UTC-offset
    metadata is not guaranteed for every input format; pass an appropriate
    offset when normalizing.

    See Also
    --------
    read_rp5_dir
    normalize
    """
    return read_rp5_dir(path, processed=False, start=start, end=end)
