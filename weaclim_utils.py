import pandas as pd
import numpy as np
import glob
import os
import requests
import re
from pathlib import Path
from bs4 import BeautifulSoup
from io import StringIO

from calendar import monthrange
from datetime import date, datetime, timedelta
from tqdm import tqdm

column_names = ['Время', 'Дата', 'Направление ветра', 'Скорость ветра', 'Видим.', 'Явления', 'Облачность', 'Т(С)', 'Тd(С)',
             'f(%)', 'Тe(С)', 'Тes(С)', 'Комфортность', 'P(гПа)', 'Po(гПа)', 'Тmin(С)', 'Tmax(С)', 'R(мм)', 'R24(мм)',
             'S(см)']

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

class WeaclimError(RuntimeError):
    """The response is not a valid observation table for the requested station."""


def load_weaclim4month(station_id, year, month, url="https://pogodaiklimat.ru/weather.php?",
                      *, timeout=60, session=None, return_html=False):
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
    response = client.get(
        url, params={"id": station_id, "bday": 1, "fday": last.day,
                     "amonth": month, "ayear": year, "bot": "2"},
        timeout=timeout, headers={"User-Agent": "meteo-loader/0.1"},
    )
    response.raise_for_status()
    response.encoding = "utf-8"
    soup = BeautifulSoup(response.text, "html.parser")
    identities = {field.get("value") for field in soup.find_all("input", attrs={"name": "id"})}
    if identities != {station_id}:
        raise WeaclimError(f"The page does not identify station {station_id}: {response.url}")
    html_tables = soup.find_all("table")
    if not html_tables or "UTC" not in html_tables[0].get_text(" ", strip=True):
        raise WeaclimError(f"No UTC observation table at {response.url}")
    try:
        # The first row is the header. skiprows=5 used to discard the first
        # four actual observations on the current two-table page layout.
        tables = pd.read_html(StringIO(response.text), header=0, converters={0: str, 1: str})
        if (len(tables) != 2 or tables[0].shape[1] != 2 or tables[1].shape[1] != 18
                or len(tables[0]) != len(tables[1])):
            raise ValueError("Expected aligned time/date and 18-field weather tables")
        frame = pd.concat(tables, axis=1)
        frame.columns = column_names
        clocks = frame["Время"].astype("string").str.strip()
        clocks = clocks.where(clocks.str.contains(":"), clocks + ":00")
        frame.index = pd.DatetimeIndex(pd.to_datetime(
            str(year) + "." + frame["Дата"].astype("string").str.strip() + "." + clocks,
            format="%Y.%d.%m.%H:%M", errors="raise",
        ), name="Datetime")
        frame = frame.drop(columns=["Время", "Дата"]).sort_index()
        # Some historical pages include observations from the last day of
        # the previous month. Preserve these source rows instead of rejecting
        # an otherwise valid page or silently assigning them another date.
        if (frame.index.hasnans or (frame.index < pd.Timestamp(first) - pd.Timedelta(days=1)).any()
                or (frame.index >= pd.Timestamp(last) + pd.Timedelta(days=1)).any()):
            raise ValueError("Observation dates fall outside the requested period and its preceding boundary day")
        adjacent = ((frame.index < pd.Timestamp(first))
                    | (frame.index >= pd.Timestamp(last) + pd.Timedelta(days=1))).sum()
    except (ValueError, IndexError, pd.errors.ParserError) as error:
        raise WeaclimError(f"Cannot parse the weather archive at {response.url}: {error}") from error
    frame.attrs.update(source=response.url, station_id=station_id, time_basis="UTC",
                       adjacent_date_rows=int(adjacent))
    return (frame, response.content) if return_html else frame

def load_weaclim4period(station_id, start, end, out_dir, url=None, *,
                       timeout=60, session=None, overwrite=False):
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
            frame = load_weaclim4month(station_id, current.year, current.month, url=url,
                                      timeout=timeout, session=session)
            frame.to_csv(target)
        current = (current.replace(day=28) + timedelta(days=4)).replace(day=1)


def _pik_wind(value):
    if pd.isna(value):
        return np.nan, np.nan
    if isinstance(value, (int, float, np.number)):
        return float(value), np.nan
    text = str(value).strip().replace("−", "-").replace(",", ".")
    if text.casefold() == "штиль":
        return 0.0, np.nan
    gust_match = re.search(r"\{\s*(\d+(?:\.\d+)?)\s*\}", text)
    gust = float(gust_match[1]) if gust_match else np.nan
    base = text.split("{", 1)[0].strip()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(?:\s*[-–]\s*(\d+(?:\.\d+)?))?", base)
    if not match:
        return np.nan, gust
    speed = float(match[1])
    if match[2] is not None:
        speed = (speed + float(match[2])) / 2
    return speed, gust


def _pik_cloud(value):
    if pd.isna(value):
        return np.nan, np.nan
    text = str(value).strip().casefold()
    if "н/о" in text:
        return np.nan, np.nan
    if "ясно" in text:
        return 0.0, 0.0
    if "нет нижн" in text:
        return np.nan, 0.0
    match = re.search(r"(\d+(?:[.,]\d+)?|\?)\s*/\s*(\d+(?:[.,]\d+)?|\?)", text)
    def amount(token):
        if token == "?":
            return np.nan
        number = float(token.replace(",", "."))
        return number if 0 <= number <= 10 else np.nan
    if match:
        return amount(match[1]), amount(match[2])
    match = re.fullmatch(r"(\d+(?:[.,]\d+)?)(?:\s+балл(?:а|ов)?)?", text)
    if match:
        number = amount(match[1])
        return number, number
    return np.nan, np.nan


def process_weaclim_data(raw):
    """Normalize native PIK fields without altering raw or its time basis."""
    required = {"Т(С)", "f(%)", "P(гПа)", "Po(гПа)", "Скорость ветра", "Облачность", "Направление ветра"}
    if not required.issubset(raw.columns):
        raise WeaclimError("Required native PIK columns are missing")
    result = raw[["Т(С)", "f(%)", "P(гПа)", "Po(гПа)"]].apply(pd.to_numeric, errors="coerce")
    result.columns = ["t2m", "rh2m", "slp", "ps"]
    wind = [_pik_wind(value) for value in raw["Скорость ветра"]]
    cloud = [_pik_cloud(value) for value in raw["Облачность"]]
    result["vel10m"] = [pair[0] for pair in wind]
    result["gust10m"] = [pair[1] for pair in wind]
    result["tcc"] = [pair[0] for pair in cloud]
    result["lcc"] = [pair[1] for pair in cloud]
    directions = dict(zip(("С", "ССВ", "СВ", "ВСВ", "В", "ВЮВ", "ЮВ", "ЮЮВ",
                           "Ю", "ЮЮЗ", "ЮЗ", "ЗЮЗ", "З", "ЗСЗ", "СЗ", "ССЗ"), np.arange(0, 360, 22.5)))
    result["dir10m"] = raw["Направление ветра"].map(directions)
    result.attrs = dict(raw.attrs)
    return result


def read_weaclim_dir(path, return_raw=False, *, start=None, end=None):
    """Read native monthly CSV files; latest source wins at repeated times."""
    files = sorted(Path(path).glob("*.csv"), key=lambda p: (p.stat().st_mtime_ns, p.name))
    if not files:
        raise FileNotFoundError(f"No PIK CSV files in {path}")
    frames = [pd.read_csv(filename, index_col="Datetime", parse_dates=["Datetime"]) for filename in files]
    frame = pd.concat(frames).sort_index(kind="stable")
    frame = frame.loc[~frame.index.duplicated(keep="last")]
    if start is not None:
        frame = frame.loc[frame.index >= pd.Timestamp(start)]
    if end is not None:
        frame = frame.loc[frame.index < pd.Timestamp(end).normalize() + pd.Timedelta(days=1)]
    frame.attrs.update(time_basis="UTC")
    result = process_weaclim_data(frame)
    return (result, frame) if return_raw else result
