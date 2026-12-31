"""김포골드라인: weekday trains to 김포공항 from the operator's PDF, the rest from allnosun boards.

The notice of 2026-12-29 (https://gimpogoldline.com/?page_id=596&mod=document&uid=9283) changes only
the weekday trains to 김포공항 from 2026-12-31: one page per station, one row per hour.

    python tools/fetch_boards.py boards gimpogold
    python tools/gimpo.py boards 김포공항행평일.pdf            # check only
    python tools/gimpo.py boards 김포공항행평일.pdf --write    # then run pack.py
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any

import pdfplumber

import station_boards

LINE = "gimpogold"
DEST = "김포공항"
WEEKDAY = 1


def weekday(path: Path) -> dict[str, list[int]]:
    """Departure minutes of each station."""
    out: dict[str, list[int]] = {}
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            title, *rows = (page.extract_text() or "").splitlines()
            times: list[int] = []
            for row in rows:
                hour, *cells = row.split()
                for cell in cells:
                    if not re.fullmatch(rf"{int(hour):02d}:[0-5]\d", cell):
                        raise ValueError(f"{title}: unexpected cell {cell} in {row!r}")
                    times.append(int(hour) * 60 + int(cell[-2:]))
            if not times or times != sorted(times):
                raise ValueError(f"{title}: times not in order")
            out[station_boards.normalize(title.strip())] = times
    return out


def reader(pdf: Path) -> Any:
    """station_boards reader with the weekday boards to 김포공항 replaced."""

    def load(folder: Path, line: str) -> Any:
        ((key, names, groups),) = station_boards.load(folder, line)
        end = names.index(DEST)
        (group,) = [g for g in groups if g[0] == WEEKDAY and g[1] == end]
        new = {
            names.index(name): times for name, times in weekday(pdf).items() if times
        }
        if set(new) != set(groups[group]):
            raise ValueError("the PDF does not cover the stations of the boards")
        groups[group].clear()
        groups[group].update(new)
        return key, names, groups

    return load


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    station_boards.convert(args.folder, LINE, args.write, reader(args.pdf))


if __name__ == "__main__":
    main()
