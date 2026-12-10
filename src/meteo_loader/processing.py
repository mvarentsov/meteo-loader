"""Pure DataFrame transformations; no network or filesystem access."""

import re
import numpy as np
import pandas as pd
from .errors import RP5Error, WeaclimError

UNITS = {
    "t2m": "degC",
    "rh2m": "%",
    "slp": "hPa",
    "ps": "hPa",
    "vel10m": "m/s",
    "gust10m": "m/s",
    "tcc": "tenths",
    "lcc": "tenths",
    "dir10m": "degrees (from)",
}

_L0_COLUMNS = ["t2m", "rh2m", "slp", "ps", "vel10m", "gust10m", "tcc", "lcc", "dir10m"]


_NO_LOW_CLOUDS = "слоисто-кучевых, слоистых, кучевых или кучево-дождевых облаков нет"


_WIND_DIRECTIONS = dict(
    zip(
        (
            "севера",
            "северо-северо-востока",
            "северо-востока",
            "востоко-северо-востока",
            "востока",
            "востоко-юго-востока",
            "юго-востока",
            "юго-юго-востока",
            "юга",
            "юго-юго-запада",
            "юго-запада",
            "западо-юго-запада",
            "запада",
            "западо-северо-запада",
            "северо-запада",
            "северо-северо-запада",
        ),
        np.arange(0, 360, 22.5),
    )
)


def _cloud_amount(value):
    """Represent percent categories by their midpoint, expressed in tenths."""
    if pd.isna(value):
        return np.nan
    text = str(value).lower().strip()
    if "облаков нет" in text:
        return 0.0
    if "небо не видно" in text:
        return np.nan
    numbers = [float(number.replace(",", ".")) for number in re.findall(r"\d+(?:[.,]\d+)?", text)]
    if "%" not in text or not numbers:
        return np.nan
    if "или менее" in text:
        return numbers[0] / 20
    if "или более" in text and len(numbers) > 1:
        return (numbers[0] + numbers[1]) / 20
    return float(np.mean(numbers)) / 10


def process_rp5_data(raw):
    """Convert a native-field DataFrame into the main read_weaclim_dir fields.

    t2m: C; rh2m: %; slp/ps: hPa; vel10m/gust10m: m/s; tcc/lcc: 0..10;
    dir10m: degrees, wind coming FROM that direction. gust10m=max(ff10,ff3).
    Cloud categories use their midpoint; Cl distinguishes low/middle clouds.
    Missing values, obscured sky and calm/variable directions remain NaN.
    Neither the input table nor its station-local time index is modified.
    """
    if not {"T", "Po", "P", "U", "DD", "Ff", "ff10", "ff3", "N", "Cl", "Nh"}.issubset(raw.columns):
        raise RP5Error("Required native rp5 columns are missing")
    columns = {"T": "t2m", "U": "rh2m", "P": "slp", "Po": "ps", "Ff": "vel10m"}
    processed = raw[list(columns)].apply(pd.to_numeric, errors="coerce").rename(columns=columns)
    processed["gust10m"] = raw[["ff10", "ff3"]].apply(pd.to_numeric, errors="coerce").max(axis=1)
    processed["tcc"] = raw["N"].apply(_cloud_amount)
    low_cloud_types = raw["Cl"].astype("string").str.lower().str.strip()
    low_cloud_known = low_cloud_types.notna() & low_cloud_types.ne("")
    low_cloud_known &= ~low_cloud_types.str.contains("не видн", regex=False, na=False)
    processed["lcc"] = raw["Nh"].apply(_cloud_amount).where(low_cloud_known)
    no_low_clouds = low_cloud_types.str.contains(_NO_LOW_CLOUDS, regex=False, na=False)
    processed.loc[no_low_clouds | processed["tcc"].eq(0), "lcc"] = 0.0
    directions = raw["DD"].astype("string").str.lower().str.strip()
    directions = directions.str.replace(r"^ветер, дующий с\s+", "", regex=True).str.rstrip(". ")
    processed["dir10m"] = directions.map(_WIND_DIRECTIONS).astype(float)
    processed.attrs.update(raw.attrs)
    return processed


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
    directions = dict(
        zip(
            (
                "С",
                "ССВ",
                "СВ",
                "ВСВ",
                "В",
                "ВЮВ",
                "ЮВ",
                "ЮЮВ",
                "Ю",
                "ЮЮЗ",
                "ЮЗ",
                "ЗЮЗ",
                "З",
                "ЗСЗ",
                "СЗ",
                "ССЗ",
            ),
            np.arange(0, 360, 22.5),
        )
    )
    result["dir10m"] = raw["Направление ветра"].map(directions)
    result.attrs = dict(raw.attrs)
    return result


def merge_observations(frames):
    """Merge in source-priority order, retaining the whole latest row."""
    frames = list(frames)
    if not frames:
        raise ValueError("At least one observation table is required")
    metadata = dict(frames[-1].attrs)
    copies = []
    for frame in frames:
        copy = frame.copy()
        copy.attrs.clear()
        copies.append(copy)
    result = pd.concat(copies).sort_index(kind="stable")
    result = result.loc[~result.index.duplicated(keep="last")]
    result.attrs = metadata
    return result


def normalize(raw, source, *, utc_offset_hours=None):
    """Return the common nine-field table with an explicit UTC time index.

    PIK's naive timestamps already denote UTC. RP5 naive timestamps require
    a supplied offset or explicit metadata. Historical offset validity is
    the caller's responsibility; no current page is fetched here.

    Args:
        raw: Native observation DataFrame with a DatetimeIndex; not modified.
        source: "rp5" or "weaclim" (also accepts "pik").
        utc_offset_hours: Constant local-minus-UTC offset for naive RP5
            timestamps. Defaults to raw.attrs['utc_offset_hours']. Ignored
            for PIK or timezone-aware timestamps.

    Returns:
        New DataFrame indexed by timezone-aware DatetimeUTC, with t2m, rh2m,
        slp, ps, vel10m, gust10m, tcc, lcc and dir10m columns. Units are also
        recorded in result.attrs['units']; observations are not interpolated.
    """
    if source == "rp5":
        result = process_rp5_data(raw)
    elif source in {"weaclim", "pik"}:
        result = process_weaclim_data(raw)
    else:
        raise ValueError("source must be rp5 or weaclim")
    index = pd.DatetimeIndex(raw.index)
    if index.hasnans:
        raise ValueError("Missing observation timestamps")
    if index.tz is not None:
        index = index.tz_convert("UTC")
    elif source == "rp5":
        offset = utc_offset_hours if utc_offset_hours is not None else raw.attrs.get("utc_offset_hours")
        if isinstance(offset, (bool, np.bool_)) or offset is None:
            raise ValueError("An explicit RP5 UTC offset is required")
        offset = float(offset)
        if not np.isfinite(offset) or abs(offset) >= 24:
            raise ValueError("Invalid UTC offset")
        index = (index - pd.Timedelta(hours=offset)).tz_localize("UTC")
    else:
        index = index.tz_localize("UTC")
    result.index = index.rename("DatetimeUTC")
    result = result[_L0_COLUMNS].sort_index(kind="stable")
    result.attrs.update(time_basis="UTC", source=source, units=dict(UNITS))
    return result
