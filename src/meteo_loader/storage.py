"""Original-byte storage, atomic publication and archive metadata."""

import re
import time
import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def sha256(path):
    """Return the hexadecimal SHA-256 checksum of an unchanged file."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_json(path, metadata):
    """Atomically write metadata as indented UTF-8 JSON."""
    atomic_write(Path(path), json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8"))


def raw_files(folder):
    """List CSV.GZ, CSV and HTML inputs by modification time, then name."""
    folder = Path(folder)
    return sorted(
        [*folder.glob("*.csv.gz"), *folder.glob("*.csv"), *folder.glob("*.html")],
        key=lambda path: (path.stat().st_mtime_ns, path.name),
    )


def audit_files(paths, reader):
    """Read and fingerprint files while recording individual failures.

    Parameters
    ----------
    paths : iterable of str or pathlib.Path
        Source files to inspect.
    reader : callable
        Read one path and return a time-indexed DataFrame.

    Returns
    -------
    pandas.DataFrame
        Columns file, status, rows, first, last, sha256 and error. Status is
        ok, empty or failed; failed files may lack timestamps or checksums.

    Notes
    -----
    Files are not modified. Reader OSError, ValueError and RuntimeError
    exceptions are recorded per file.
    """
    import pandas as pd

    rows = []
    for item in paths:
        path = Path(item)
        row = {"file": str(path)}
        try:
            frame = reader(path)
            row.update(
                status="ok" if len(frame) else "empty",
                rows=len(frame),
                first=str(frame.index.min()),
                last=str(frame.index.max()),
                sha256=sha256(path),
                error="",
            )
        except (OSError, ValueError, RuntimeError) as error:
            row.update(status="failed", error=str(error))
        rows.append(row)
    return pd.DataFrame(rows, columns=["file", "status", "rows", "first", "last", "sha256", "error"])


def station_number(value):
    """Validate and return a five-digit WMO identifier as a string."""
    value = str(value).strip()
    if not re.fullmatch(r"[0-9]{5}", value):
        raise ValueError("station_id must be a five-digit WMO number")
    return value


def atomic_write(path, content):
    """Write bytes to a temporary sibling and atomically replace the target."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        for attempt in range(5):
            try:
                temporary.replace(path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                # On Windows a reader can briefly hold stations.csv without
                # delete sharing. Retry the atomic replacement, not the data.
                time.sleep(0.1 * 2**attempt)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def read_station_list(path):
    """Read unique WMO IDs from a UTF-8 station list.

    Parameters
    ----------
    path : str or pathlib.Path
        Text file with one five-digit WMO ID per line. A UTF-8 BOM, blank
        lines and # comments are accepted.

    Returns
    -------
    list of str
        Unique station IDs in input order, preserving leading zeros.

    Raises
    ------
    ValueError
        An ID is invalid or the file contains no station IDs.
    OSError
        The file cannot be read.

    Notes
    -----
    Only the list is read; no network requests or file writes are made. ICAO
    codes are not accepted by this station-list reader.
    """
    stations = []
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        value = line.partition("#")[0].strip()
        if value:
            station_id = station_number(value)
            if station_id not in stations:
                stations.append(station_id)
    if not stations:
        raise ValueError(f"No station IDs in {path}")
    return stations


def snapshot_raw_files(path):
    """Return stable file metadata for CSV.GZ, CSV and HTML inputs."""
    entries = []
    for filename in [*path.glob("*.csv.gz"), *path.glob("*.csv"), *path.glob("*.html")]:
        info = filename.stat()
        entries.append((filename.name, info.st_size, info.st_mtime_ns, info.st_ino))
    return tuple(sorted(entries))
