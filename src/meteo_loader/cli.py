"""Command-line argument handling; provider and processing logic stays in API."""

import argparse
from datetime import date
import json
import sys
from pathlib import Path

from . import (
    BatchError,
    RP5BatchError,
    audit_raw,
    build_l0,
    download_stations,
    read_station_list,
    update_archive,
    __version__,
    weaclim,
)
from .http import create_session


def parser():
    """Create the archive command-line argument parser.

    Returns
    -------
    argparse.ArgumentParser
        Parser for download, update, build-l0, audit and repair. The compare
        command delegates its arguments to the comparison module.
    """
    root = argparse.ArgumentParser(prog="meteo-loader", description="RP5 / Pogoda i Klimat station archives")
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)
    for name in ["download", "update", "build-l0", "audit"]:
        command = commands.add_parser(name)
        command.add_argument("source", choices=["rp5", "weaclim"])
        command.add_argument("--json", action="store_true", help="Print the result as JSON")
        if name != "audit":
            stations = command.add_mutually_exclusive_group(required=name in {"download", "update"})
            stations.add_argument("--stations", nargs="+")
            stations.add_argument("--stations-file", type=Path)
        if name in {"download", "update"}:
            command.add_argument("--start", required=name == "download")
            command.add_argument("--end", default=date.today().isoformat())
            command.add_argument("--timeout", type=float, default=60)
            command.add_argument("--delay", type=float, default=3)
            command.add_argument("--url", help="Override the provider's base URL")
            command.add_argument(
                "--allow-http-fallback",
                action="store_true",
                help="Permit another URL scheme only after a connection failure",
            )
            command.add_argument("--overwrite", action="store_true")
            command.add_argument("--reuse-metadata", action="store_true", help="Reuse RP5 station metadata")
            steps = command.add_mutually_exclusive_group()
            steps.add_argument("--step-months", type=int, help="RP5 download step in calendar months")
            steps.add_argument("--step-days", type=int, help="RP5 download step in whole days")
            if name == "download":
                command.add_argument("--out-dir", type=Path, required=True)
            else:
                command.add_argument("--raw-dir", type=Path, required=True)
                command.add_argument("--out-dir", type=Path)
                command.add_argument(
                    "--normalized",
                    action="store_true",
                    default=None,
                    help="Use the common UTC schema for PIK; default: preserve each station's schema",
                )
        if name == "build-l0":
            command.add_argument("--raw-dir", type=Path, required=True)
            command.add_argument("--out-dir", type=Path)
            command.add_argument("--normalized", action="store_true", help="Common UTC schema for PIK")
            command.add_argument("--skip-existing", action="store_true")
        if name == "audit":
            command.add_argument("--raw-dir", type=Path, required=True)
    repair = commands.add_parser("repair", help="Replace named PIK HTML files after successful validation")
    repair.add_argument("files", nargs="+", type=Path)
    repair.add_argument("--backup-dir", type=Path, required=True)
    repair.add_argument("--timeout", type=float, default=60)
    repair.add_argument("--delay", type=float, default=3)
    repair.add_argument("--json", action="store_true")
    commands.add_parser(
        "compare", help="Compare existing UTC archives; requires the plots extra", add_help=False
    )
    return root


def main(argv=None):
    """Run an archive command and print its result.

    Parameters
    ----------
    argv : sequence of str, optional
        Command-line arguments without the executable name. None uses
        sys.argv[1:].

    Returns
    -------
    int
        Exit code: 0 for successful or valid empty results; 1 for failures or
        deferred source_changed processing.

    Notes
    -----
    Commands can read or write archives and make network requests. Most
    commands print a table or JSON; compare delegates reporting to
    comparison.main. Argument parsing may raise SystemExit for help or invalid
    syntax.
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "compare":
        from .comparison import main as compare

        return compare(arguments[1:]) or 0
    args = parser().parse_args(arguments)
    try:
        if args.command == "repair":
            result = weaclim.repair_html_files(
                args.files, args.backup_dir, timeout=args.timeout, request_delay=args.delay
            )
        elif args.command == "audit":
            result = audit_raw(args.source, args.raw_dir)
        else:
            stations = read_station_list(args.stations_file) if args.stations_file else args.stations
            if args.command == "build-l0":
                options = {"overwrite": not args.skip_existing}
                if args.source == "weaclim":
                    options["normalized"] = args.normalized
                result = build_l0(args.source, args.raw_dir, args.out_dir, stations, **options)
            else:
                with create_session(
                    timeout=args.timeout, delay=args.delay, allow_http_fallback=args.allow_http_fallback
                ) as session:
                    options = {
                        "session": session,
                        "timeout": args.timeout,
                        "request_delay": 0,
                        "overwrite": args.overwrite,
                    }
                    if args.url:
                        options["url"] = args.url
                    if args.source == "rp5":
                        from datetime import timedelta

                        options["refresh_metadata"] = not args.reuse_metadata
                        if args.step_months is not None:
                            options["step"] = args.step_months
                        elif args.step_days is not None:
                            options["step"] = timedelta(days=args.step_days)
                    elif args.step_months is not None or args.step_days is not None or args.reuse_metadata:
                        raise ValueError("Step and metadata options apply to RP5 only")
                    if args.command == "download":
                        result = download_stations(
                            args.source, stations, args.start, args.end, args.out_dir, **options
                        )
                    else:
                        if args.normalized is not None:
                            if args.source != "weaclim":
                                raise ValueError("--normalized selects the PIK schema only")
                            options["normalized"] = args.normalized
                        result = update_archive(
                            args.source,
                            stations,
                            args.raw_dir,
                            args.out_dir,
                            start=args.start,
                            end=args.end,
                            **options,
                        )
    except (BatchError, RP5BatchError) as error:
        result = error.stations
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({"error": str(error)}) if args.json else str(error))
        return 1
    print(result.to_json(orient="records", force_ascii=False) if args.json else result.to_string(index=False))
    return int(not result.empty and result["status"].isin(["failed", "source_changed"]).any())
