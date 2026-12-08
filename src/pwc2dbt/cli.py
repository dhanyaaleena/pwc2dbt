"""Command-line entrypoint: `pwc2dbt convert <xml> --out <dir>`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pwc2dbt import __version__

from pwc2dbt.convert import EXIT_BAD_INPUT, EXIT_OK, EXIT_STUBBED  # noqa: F401  (design §5)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pwc2dbt", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    convert = sub.add_parser("convert", help="convert a PowerCenter XML export into a dbt project")
    convert.add_argument("xml", type=Path, help="PowerCenter repository export (.xml)")
    convert.add_argument("--out", type=Path, required=True, help="directory to write the dbt project into")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "convert":
        if not args.xml.is_file():
            print(f"error: {args.xml} not found", file=sys.stderr)
            return EXIT_BAD_INPUT
        from pwc2dbt.convert import convert

        return convert(args.xml, args.out)

    return EXIT_BAD_INPUT  # unreachable: argparse enforces a subcommand


if __name__ == "__main__":
    sys.exit(main())
