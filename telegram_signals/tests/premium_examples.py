"""Export DEMO reports. Run with python -m telegram_signals.tests.premium_examples DIR."""

import argparse
import asyncio
from pathlib import Path

from telegram_signals.reports.renderer import render_pdf, render_png

from .premium_fixtures import CASES, make_report


async def export(directory: Path, png_only: bool):
    directory.mkdir(parents=True, exist_ok=True)
    for case in CASES:
        report = make_report(case)
        (directory / f"{case}.png").write_bytes(await render_png(report))
        if not png_only:
            (directory / f"{case}.pdf").write_bytes(await render_pdf(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--png-only", action="store_true")
    args = parser.parse_args()
    asyncio.run(export(args.directory, args.png_only))
