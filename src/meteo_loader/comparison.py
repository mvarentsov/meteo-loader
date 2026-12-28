"""Compare RP5 and PIK observations at matching UTC timestamps.

Python helpers accept common-schema DataFrames. The command-line reader
accepts normalized RP5 L0 or legacy native-field RP5 CSV, and legacy PIK
L0 with time/t_str/p_str/p0_str. Normalized PIK CSV is read separately in
Python before using align_sources and statistics. The required CLI offset
applies only to legacy station-local RP5 input. CSV, JSON, PNG and HTML
reports are produced; the compare command has no --json flag.
"""

import argparse
import base64
import hashlib
from html import escape
import json
from pathlib import Path

import numpy as np
import pandas as pd

from .rp5 import read_rp5_l0


VARIABLES = {
    "t2m": ("Температура", "°C"),
    "ps": ("Давление на станции", "гПа"),
    "slp": ("Давление на уровне моря", "гПа"),
}
PIK_COLUMNS = {"t_str": "t2m", "p_str": "ps", "p0_str": "slp"}
RP5_COLUMNS = {"T": "t2m", "Po": "ps", "P": "slp"}


def read_source(path, time_column, columns, offset_hours=0):
    """Read selected legacy CSV fields and express their times in UTC.

    Parameters
    ----------
    path : str or pathlib.Path
        Semicolon-delimited source CSV.
    time_column : str
        Name of the naive timestamp column.
    columns : mapping of str to str
        Input column names mapped to common observation names.
    offset_hours : float, default 0
        Local-minus-UTC hours subtracted before localizing the index to UTC.

    Returns
    -------
    pandas.DataFrame
        Sorted numeric fields indexed by aware UTC DatetimeUTC. Unreadable
        observation values are coerced to NaN.

    Raises
    ------
    ValueError
        Timestamps are missing, duplicated or invalid.
    OSError
        The file cannot be read.

    Notes
    -----
    No files are written. The input time column must be timezone-naive;
    prepared aware UTC RP5 files are handled by read_rp5_source.

    See Also
    --------
    read_rp5_source
    """
    frame = pd.read_csv(path, sep=";", usecols=[time_column, *columns], low_memory=False)
    times = pd.to_datetime(frame.pop(time_column), errors="raise")
    frame.index = pd.DatetimeIndex(times - pd.Timedelta(hours=offset_hours), name="DatetimeUTC").tz_localize(
        "UTC"
    )
    if frame.index.has_duplicates or frame.index.hasnans:
        raise ValueError(f"Duplicate or missing timestamps in {path}")
    frame = frame.rename(columns=columns).apply(pd.to_numeric, errors="coerce")
    return frame.sort_index()


def read_rp5_source(path, offset_hours):
    """Read prepared or legacy RP5 CSV without shifting UTC twice.

    Parameters
    ----------
    path : str or pathlib.Path
        Common-schema RP5 L0 or legacy Datetime/T/Po/P CSV.
    offset_hours : float
        Local-minus-UTC offset for legacy input. Ignored when the file already
        has DatetimeUTC.

    Returns
    -------
    pandas.DataFrame
        t2m, ps and slp with an aware UTC index. attrs["input_time_basis"]
        records whether the input was UTC or naive station-local time.

    Notes
    -----
    Input files remain unchanged. A constant offset must be suitable for the
    whole selected legacy period.

    See Also
    --------
    read_source
    align_sources
    """
    columns = pd.read_csv(path, sep=";", nrows=0).columns
    if "DatetimeUTC" in columns:
        frame = read_rp5_l0(path)[list(VARIABLES)]
        frame.attrs["input_time_basis"] = "UTC"
        return frame
    frame = read_source(path, "Datetime", RP5_COLUMNS, offset_hours)
    frame.attrs["input_time_basis"] = "station-local, naive"
    return frame


def statistics(aligned):
    """Calculate differences for valid pairs separately by variable.

    Parameters
    ----------
    aligned : pandas.DataFrame
        Aligned table containing t2m, ps and slp with _rp5 and _pik suffixes,
        as returned by align_sources.

    Returns
    -------
    pandas.DataFrame
        One row per variable with name, unit, n, bias_rp5_minus_pik, mae,
        rmse, max_abs, correlation, n_exact and n_within_0_1. Missing values
        are excluded separately for each variable.

    Notes
    -----
    Differences are RP5 minus PIK. Exact equality uses absolute tolerance
    1e-8; the 0.1 threshold is applied in each variable's units. Correlation
    requires at least two valid pairs. No resampling, interpolation or file
    writes are performed.

    See Also
    --------
    align_sources
    """
    rows = []
    for variable, (label, unit) in VARIABLES.items():
        pair = aligned[[f"{variable}_rp5", f"{variable}_pik"]].dropna()
        difference = pair.iloc[:, 0] - pair.iloc[:, 1]
        rows.append(
            {
                "variable": variable,
                "name": label,
                "unit": unit,
                "n": len(pair),
                "bias_rp5_minus_pik": difference.mean(),
                "mae": difference.abs().mean(),
                "rmse": np.sqrt((difference**2).mean()),
                "max_abs": difference.abs().max(),
                "correlation": pair.iloc[:, 0].corr(pair.iloc[:, 1]) if len(pair) >= 2 else np.nan,
                "n_exact": int(np.isclose(difference, 0, atol=1e-8, rtol=0).sum()),
                "n_within_0_1": int((difference.abs() <= 0.1 + 1e-8).sum()),
            }
        )
    return pd.DataFrame(rows)


def align_sources(rp5, pik):
    """Align common observation fields on the union of timestamps.

    Parameters
    ----------
    rp5, pik : pandas.DataFrame
        Tables with unique, compatible aware UTC indexes and t2m, ps and slp
        columns.

    Returns
    -------
    pandas.DataFrame
        Outer-joined table with _rp5 and _pik fields, rp5_present and
        pik_present row flags, and a _difference column per variable.
        Difference values are RP5 minus PIK.

    Notes
    -----
    Inputs are not modified. Presence flags indicate source timestamps, not
    the availability of every value. Filter both flags for common times;
    statistics handles missing values per variable. No temporal matching
    tolerance or interpolation is applied.

    See Also
    --------
    statistics
    """
    joined = rp5.add_suffix("_rp5").join(pik.add_suffix("_pik"), how="outer")
    joined["rp5_present"] = joined.index.isin(rp5.index)
    joined["pik_present"] = joined.index.isin(pik.index)
    for variable in VARIABLES:
        joined[f"{variable}_difference"] = joined[f"{variable}_rp5"] - joined[f"{variable}_pik"]
    return joined


def plot_comparison(rp5, pik, common, output, station_id, station_name=None):
    """Save temperature and pressure comparison plots to a PNG file.

    Parameters
    ----------
    rp5, pik : pandas.DataFrame
        Common fields t2m, ps and slp with aware UTC DatetimeIndexes.
    common : pandas.DataFrame
        Aligned rows at matching source timestamps, including _difference
        columns.
    output : str or pathlib.Path
        Output image path.
    station_id : str
        WMO ID used in the figure title.
    station_name : str, optional
        Display name; defaults to the station ID.

    Returns
    -------
    None
        The figure is saved to output and closed.

    Raises
    ------
    RuntimeError
        The optional plotting dependencies are unavailable.

    Notes
    -----
    The plots extra is required. Left panels show daily means for
    presentation; right panels use original-time differences. No observation
    files are modified.
    """
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt
    except ImportError as error:
        raise RuntimeError("Install meteo-loader[plots] to create reports") from error

    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10})
    fig, axes = plt.subplots(3, 2, figsize=(15, 10), layout="constrained")
    fig.suptitle(f"{station_name or station_id} (WMO {station_id}): rp5 и «Погода и климат»", fontsize=17)
    colors = {"rp5": "#166a9a", "pik": "#d57a17"}
    # Only the presentation is aggregated. All statistics and differences use
    # the original observations at exactly matching timestamps.
    daily_rp5, daily_pik = rp5.resample("D").mean(), pik.resample("D").mean()
    for row, (variable, (label, unit)) in enumerate(VARIABLES.items()):
        left, right = axes[row]
        left.plot(daily_rp5.index, daily_rp5[variable], color=colors["rp5"], lw=1.3, label="rp5")
        left.plot(daily_pik.index, daily_pik[variable], color=colors["pik"], lw=1.1, ls="--", label="PIK")
        left.set_ylabel(f"{label}, {unit}")
        left.set_title("Среднесуточные значения (UTC)" if row == 0 else "")
        if row == 0:
            left.legend(loc="lower right", frameon=False)
        left.axvline(pik.index.max(), color="#7b8794", ls=":", lw=1)
        right.plot(common.index, common[f"{variable}_difference"], color="#b64236", lw=0.8)
        right.axhline(0, color="#475569", lw=0.6)
        right.set_title("Разность rp5 − PIK по совпавшим срокам" if row == 0 else "")
        right.set_ylabel(f"Разность, {unit}")
        for axis in (left, right):
            axis.grid(alpha=0.2)
            axis.xaxis.set_major_locator(mdates.MonthLocator())
            axis.xaxis.set_major_formatter(mdates.DateFormatter("%m.%Y"))
            axis.spines[["top", "right"]].set_visible(False)
            axis.tick_params(axis="x", labelrotation=25)
    axes[-1, 0].set_xlabel("Дата (UTC)")
    axes[-1, 1].set_xlabel("Дата (UTC)")
    fig.savefig(output, dpi=170, facecolor="white")
    plt.close(fig)


def file_hash(path):
    """Return the SHA-256 checksum of the bytes at a pathlib.Path."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_report(metadata, metrics, outliers, missing_times, missing_values, figure, target):
    """Write a self-contained HTML comparison report.

    Parameters
    ----------
    metadata : dict
        Comparison context, input paths, coverage, station details and
        UTC-offset information prepared by main.
    metrics : pandas.DataFrame
        Per-variable statistics returned by statistics.
    outliers, missing_times, missing_values : pandas.DataFrame
        Diagnostic tables prepared from aligned observations.
    figure : pathlib.Path
        Existing comparison PNG to embed as base64.
    target : pathlib.Path
        Destination HTML file.

    Returns
    -------
    None
        The UTF-8 report is written to target.

    Notes
    -----
    The input image is read and input tables are not modified. Generated
    report labels retain the current presentation language; native source
    fields and observations are not translated.
    """
    summary = metrics[["name", "unit", "n", "bias_rp5_minus_pik", "mae", "rmse", "max_abs", "n_exact"]].copy()
    summary.columns = [
        "Величина",
        "Ед.",
        "Пар",
        "Смещение rp5−PIK",
        "MAE",
        "RMSE",
        "Макс. |Δ|",
        "Точных совпадений",
    ]

    def table(frame):
        return frame.to_html(index=True, border=0, float_format=lambda number: f"{number:.4f}", na_rep="—")

    image_data = base64.b64encode(figure.read_bytes()).decode("ascii")
    time_note = (
        "Входной rp5 L0 уже содержит UTC; повторный сдвиг времени не применяется."
        if metadata["rp5_time_basis"] == "UTC"
        else f"rp5 содержит местное время; при сравнении вычтено {metadata['rp5_utc_offset_hours']:g} ч."
    )
    report = f"""<!doctype html>
<html lang="ru"><meta charset="utf-8"><title>{escape(metadata["station"])} {metadata["station_id"]}: сравнение rp5 и PIK</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;color:#172536;max-width:1280px;margin:36px auto;padding:0 24px}}
h1{{font-size:28px}}h2{{font-size:21px;margin-top:32px}}table{{border-collapse:collapse;font-size:13px;display:block;overflow-x:auto}}
td,th{{padding:7px 10px;border-bottom:1px solid #dce3eb;text-align:right;white-space:nowrap}}th{{background:#eef3f8}}
img{{max-width:100%}}code{{background:#f0f4f7;padding:2px 5px}}.note{{color:#4b6075}}a{{color:#166a9a}}</style>
<h1>{escape(metadata["station"])} (WMO {metadata["station_id"]}): rp5 и «Погода и климат»</h1>
<p>Запрошенный период: {metadata["start_date"]} — {metadata["end_date"]}. {time_note}
Время PIK трактуется как UTC.</p>
<p>rp5: {metadata["rp5_rows_local_archive"]} записей в выгрузке, {metadata["rp5_rows_utc_period"]} в выбранном периоде UTC.
PIK: {metadata["pik_rows_utc_period"]} записей. Общих сроков: <b>{metadata["matched_timestamps"]}</b>.
Период сравнения: {metadata["overlap_start_utc"]} — {metadata["overlap_end_utc"]}.</p>
<p>Сравниваются только точные совпадения времени, без интерполяции и заполнения пропусков.
Температура: <code>t2m ↔ t_str</code>. Давление станции: <code>ps ↔ p_str</code>.
Давление моря: <code>slp ↔ p0_str</code>. Давление в обоих источниках выражено в гПа.
Число пар считается отдельно для каждой величины. Разности определены как rp5 − PIK.</p>
<h2>Расхождения по совпавшим срокам</h2>{table(summary.set_index("Величина"))}
<p class="note">MAE — средняя абсолютная разность. RMSE — корень из средней квадратичной разности.
Точное совпадение проверяется с допуском 10⁻⁸ для ошибок представления чисел.</p>
<img alt="Сравнение температуры и давления" src="data:image/png;base64,{image_data}">
<h2>Разности больше 0.1 °C или 0.1 гПа</h2>{table(outliers)}
<p>Порог применяется к каждой величине в её единицах. Причину отличия исходных наблюдений
по двум архивам установить нельзя. Остальные различия давления не превышают 0.1 гПа.</p>
<h2>Отсутствующие сроки в общем периоде</h2>{table(missing_times)}
<h2>Пропущенные значения при наличии срока в обоих источниках</h2>{table(missing_values)}
<p class="note">Сроки после окончания PIK не считаются пропусками его существующего архива.
Графики слева показывают среднесуточные значения отдельно по каждому источнику.
Все показатели и графики разностей справа рассчитаны по исходным срокам.</p>
<h2>Источники и воспроизводимость</h2>
<p><a href="https://rp5.ru/archive.php?wmo_id={metadata["station_id"]}&amp;lang=ru">Расписание Погоды, rp5.ru</a>.
<a href="https://www.pogodaiklimat.ru/weather.php?id={metadata["station_id"]}">Погода и климат</a>.
Время в таблицах архива PIK обозначено как UTC.</p>
<p>rp5: <code>{escape(metadata["rp5_csv"])}</code><br>PIK: <code>{escape(metadata["pik_csv"])}</code></p>
<p class="note">Использован заданный пользователем сдвиг {metadata["rp5_utc_offset_hours"]:g} часов.
Это метаданные отображаемого местного времени, а не историческая база часовых поясов.
Для станций с сезонным переводом часов один текущий сдвиг нельзя автоматически применять ко всему году.</p>
<p>В каталоге отчёта сохранены <code>aligned_observations.csv</code>, <code>statistics.csv</code>,
<code>monthly_statistics.csv</code>, <code>outliers.csv</code>, <code>coverage_gaps.csv</code>,
<code>utc_offset_check.csv</code> и <code>metadata.json</code> с параметрами и SHA-256 исходных файлов.</p></html>"""
    target.write_text(report, encoding="utf-8")


def main(argv=None):
    """Run the comparison command and write its report files.

    Parameters
    ----------
    argv : sequence of str, optional
        Comparison arguments without the executable name. None uses
        sys.argv[1:].

    Returns
    -------
    None
        Statistics and diagnostics are printed and report files are written.

    Raises
    ------
    ValueError
        The selected dates, UTC offset or input timestamps are invalid.
    RuntimeError
        Plotting is unavailable or the PIK input changes during analysis.

    Notes
    -----
    The CLI accepts prepared RP5 UTC L0 or legacy local-time CSV, and legacy
    PIK UTC L0. Normalized PIK tables can instead be compared with the Python
    helpers. The destination receives CSV diagnostics, metadata JSON, a PNG
    and an HTML report. All numeric comparisons use exact UTC matches without
    interpolation.

    See Also
    --------
    align_sources, statistics
    read_rp5_source
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--station-id", required=True)
    parser.add_argument("--station-name")
    parser.add_argument("--expected-frequency", help="Optional expected time grid, e.g. 3h")
    parser.add_argument("--rp5-csv", type=Path, required=True)
    parser.add_argument("--pik-csv", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--utc-offset-hours", type=float, required=True)
    args = parser.parse_args(argv)
    start, stop = pd.Timestamp(args.start, tz="UTC"), pd.Timestamp(args.end, tz="UTC") + pd.Timedelta(days=1)
    if start >= stop or not np.isfinite(args.utc_offset_hours):
        raise ValueError("Invalid date range or UTC offset")
    before_pik = file_hash(args.pik_csv)
    rp5_all = read_rp5_source(args.rp5_csv, args.utc_offset_hours)
    pik_all = read_source(args.pik_csv, "time", PIK_COLUMNS)
    rp5 = rp5_all.loc[(rp5_all.index >= start) & (rp5_all.index < stop)]
    pik = pik_all.loc[(pik_all.index >= start) & (pik_all.index < stop)]
    if rp5.empty or pik.empty:
        raise ValueError("A source has no observations in the selected period")
    aligned = align_sources(rp5, pik)
    common = aligned.loc[aligned["rp5_present"] & aligned["pik_present"]]
    if common.empty:
        raise ValueError("No exact UTC timestamp matches; check the time offset")
    metrics = statistics(common)
    differences = [f"{variable}_difference" for variable in VARIABLES]
    value_columns = [
        column
        for variable in VARIABLES
        for column in (f"{variable}_rp5", f"{variable}_pik", f"{variable}_difference")
    ]
    outliers = common.loc[(common[differences].abs() > 0.1 + 1e-8).any(axis=1), value_columns]
    overlap_start, overlap_end = max(rp5.index.min(), pik.index.min()), min(rp5.index.max(), pik.index.max())
    # A user-specified grid can reveal gaps shared by both sources.
    expected = (
        pd.date_range(overlap_start, overlap_end, freq=args.expected_frequency, name="DatetimeUTC")
        if args.expected_frequency
        else aligned.loc[overlap_start:overlap_end].index
    )
    coverage = aligned.reindex(expected)
    coverage[["rp5_present", "pik_present"]] = (
        coverage[["rp5_present", "pik_present"]].fillna(False).astype(bool)
    )
    missing_times = coverage.loc[
        ~coverage["rp5_present"] | ~coverage["pik_present"], ["rp5_present", "pik_present"]
    ]
    values_only = [column for column in value_columns if not column.endswith("_difference")]
    missing_values = common.loc[common[values_only].isna().any(axis=1), values_only]
    monthly = []
    for month, observations in common.groupby(pd.Grouper(freq="MS")):
        if not observations.empty:
            stats = statistics(observations)
            stats.insert(0, "month_utc", month.strftime("%Y-%m"))
            monthly.append(stats)
    offset_diagnostics = []
    for candidate in range(-12, 15):
        shifted = rp5.copy()
        shifted.index += pd.Timedelta(hours=args.utc_offset_hours - candidate)
        diagnostic = statistics(align_sources(shifted, pik)).set_index("variable")
        offset_diagnostics.append(
            {
                "assumed_rp5_offset_hours": candidate,
                "temperature_pairs": int(diagnostic.loc["t2m", "n"]),
                "temperature_rmse": diagnostic.loc["t2m", "rmse"],
                "station_pressure_rmse": diagnostic.loc["ps", "rmse"],
            }
        )
    metadata = {
        "station_id": args.station_id,
        "station": args.station_name or args.station_id,
        "start_date": args.start,
        "end_date": args.end,
        "rp5_csv": str(args.rp5_csv.resolve()),
        "pik_csv": str(args.pik_csv.resolve()),
        "rp5_sha256": file_hash(args.rp5_csv),
        "pik_sha256": before_pik,
        "rp5_time_basis": rp5_all.attrs["input_time_basis"],
        "pik_time_basis": "UTC, naive",
        "rp5_utc_offset_hours": args.utc_offset_hours,
        "offset_evidence": "caller supplied; no current page offset inferred",
        "rp5_rows_local_archive": len(rp5_all),
        "rp5_rows_utc_period": len(rp5),
        "pik_rows_utc_period": len(pik),
        "matched_timestamps": len(common),
        "rp5_first_local": str(
            rp5_all.index.min().tz_localize(None) + pd.Timedelta(hours=args.utc_offset_hours)
        ),
        "rp5_last_local": str(
            rp5_all.index.max().tz_localize(None) + pd.Timedelta(hours=args.utc_offset_hours)
        ),
        "pik_first_utc": str(pik.index.min()),
        "pik_last_utc": str(pik.index.max()),
        "overlap_start_utc": str(overlap_start),
        "overlap_end_utc": str(overlap_end),
        "unmatched_timestamps_in_overlap": len(missing_times),
        "outlier_timestamps_over_0_1": len(outliers),
        "comparison_method": "exact UTC inner join per variable; no interpolation",
        "units": {"t2m": "degC", "ps": "hPa", "slp": "hPa"},
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for filename, frame in {
        "aligned_observations.csv": aligned,
        "statistics.csv": metrics,
        "monthly_statistics.csv": pd.concat(monthly, ignore_index=True),
        "outliers.csv": outliers,
        "coverage_gaps.csv": missing_times,
        "missing_values.csv": missing_values,
        "utc_offset_check.csv": pd.DataFrame(offset_diagnostics),
    }.items():
        frame.to_csv(
            args.out_dir / filename,
            sep=";",
            encoding="utf-8",
            index=isinstance(frame.index, pd.DatetimeIndex),
        )
    plot = args.out_dir / "comparison.png"
    plot_comparison(rp5, pik, common, plot, metadata["station_id"], metadata["station"])
    make_report(
        metadata, metrics, outliers, missing_times, missing_values, plot, args.out_dir / "report.html"
    )
    if file_hash(args.pik_csv) != before_pik:
        raise RuntimeError("PIK source changed during analysis")
    (args.out_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(metrics.to_string(index=False), flush=True)
    print("\nOUTLIERS\n" + outliers.to_string(), flush=True)
    print("\nMISSING TIMES\n" + missing_times.to_string(), flush=True)
    print("\nMISSING VALUES\n" + missing_values.to_string(), flush=True)
    print(f"\nSAVED {args.out_dir.resolve()}", flush=True)


if __name__ == "__main__":
    main()
