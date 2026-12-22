"""Read 부산김해경전철 station tables from the operator site (bglrt.com, 역별 정보).

One page per station with a full table (전체운행시간표) for each terminus: hour rows with
the minutes of weekdays, Saturdays and holidays. The page has no effective date and does
not say whether the minute is the arrival or the departure.
"""

import re
import time
from collections import defaultdict
from pathlib import Path

from bs4 import BeautifulSoup

from station_boards import NETWORK, convert

URL = "https://www.bglrt.com/00011/00149.web?scode={}"
ROUTE = "BS-BGL-main"
FIRST_CODE = 901  # 사상; station codes follow the route to 가야대
MASKS = (1, 2, 4)


def stations() -> list[str]:
    names = [
        fields[4]
        for row in NETWORK.read_text(encoding="utf8").splitlines()
        if (fields := row.split("\t"))[3] == ROUTE
    ]
    if len(names) != 21 or (names[0], names[-1]) != ("사상", "가야대"):
        raise ValueError(f"unexpected route {names}")
    return names


def plain(name: str) -> str:
    return re.sub(r"\(.*?\)|[\s·]", "", name)


def parse_page(path: Path, station: str, names: list[str]):
    """{(mask, terminus index): [minute]} of one station page."""
    page = BeautifulSoup(path.read_text(encoding="utf8"), "html.parser")
    board: dict[tuple[int, int], list[int]] = defaultdict(list)
    for pane in page.select('div[id^="tabs3a1pane"]'):
        head = pane.select_one("h4")
        title = plain(head.get_text()) if head else ""
        dest = next(
            (
                i
                for i in (0, len(names) - 1)
                if title.startswith(plain(names[i]) + "행")
            ),
            None,
        )
        if dest is None:
            raise ValueError(f"{path.name}: unexpected direction {title!r}")
        if names[dest] == station:
            continue
        table = next(
            (
                t
                for t in pane.select("table")
                if (c := t.select_one("caption")) and "전체운행시간표" in c.get_text()
            ),
            None,
        )
        if table is None:
            raise ValueError(f"{path.name}: no full table to {names[dest]}")
        days = [
            h.get_text(strip=True) for h in table.select("thead tr")[-1].select("th")
        ]
        if days != ["평일", "토요일", "휴일"]:
            raise ValueError(f"{path.name}: unexpected columns {days}")
        for row in table.select("tbody tr"):
            hour, *cells = [c.get_text(" ", strip=True) for c in row.select("td")]
            if len(cells) != len(MASKS) or not hour.isdigit():
                raise ValueError(f"{path.name}: unexpected row {hour!r}")
            for mask, cell in zip(MASKS, cells):
                for text in cell.split():
                    if not text.isdigit() or int(text) > 59:
                        raise ValueError(f"{path.name}: unexpected minute {text!r}")
                    board[mask, dest].append(
                        60 * (int(hour) + (24 if int(hour) < 3 else 0)) + int(text)
                    )
    ends = 1 if station in (names[0], names[-1]) else 2
    if len(board) != ends * len(MASKS) or any(t != sorted(t) for t in board.values()):
        raise ValueError(f"{path.name}: incomplete table of {station}")
    return board


def fetch(folder: Path):
    import requests

    folder.mkdir(parents=True, exist_ok=True)
    names = stations()
    for i, station in enumerate(names):
        page = folder / f"s{FIRST_CODE + i}.html"
        if page.exists():
            raise FileExistsError(page)
        response = requests.get(
            URL.format(FIRST_CODE + i),
            timeout=40,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        response.raise_for_status()
        page.write_bytes(response.content)
        parse_page(page, station, names)
        time.sleep(1.0)


def source(folder: Path, _line: str):
    names = stations()
    groups = defaultdict(lambda: defaultdict(list))
    for i, station in enumerate(names):
        for (mask, dest), times in parse_page(
            folder / f"s{FIRST_CODE + i}.html", station, names
        ).items():
            groups[mask, dest, dest > i, 0][i] += times
    return "B부산김해", names, groups


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    if args.fetch:
        fetch(args.folder)
    convert(args.folder, "bglrt (operator)", args.write, source)
