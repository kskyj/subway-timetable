"""Read AREX all-stop station tables from the operator site (airportrailroad.com, 열차시각표).

One page per station: 평일 and 휴일 tabs, each with a 서울역 방면 and an
인천공항2터미널 방면 table. Every minute carries the code of its train: A for the
direct trains, which are left out, and B for all-stop trains, followed by the code
of the last stop.
"""

import time
from collections import defaultdict
from pathlib import Path

from bs4 import BeautifulSoup

from station_boards import NETWORK, convert, estimate_terminals

URL = "https://www.airportrailroad.com/train/normal/info/{}/0"
ROUTE = "SM-AREX-main"
# Station pages in route order, 서울역 to 인천공항2터미널.
CODES: tuple[str, ...] = (
    "010",
    "020",
    "030",
    "040",
    "049",
    "050",
    "060",
    "070",
    "075",
    "077",
    "080",
    "090",
    "100",
    "110",
)
CAPTIONS = (
    ("열차시각표(평일)_서울역 방면", 1, False),
    ("열차시각표(평일)_인천공항2터미널 방면", 1, True),
    ("열차시각표(휴일)_서울역 방면", 6, False),
    ("열차시각표(휴일)_인천공항2터미널 방면", 6, True),
)

# Last hop to each terminus in seconds: lower median of the KRIC 20260630 all-stop
# records (279 runs to 인천공항2터미널, 342 to 서울역, 67 to 검암). The two runs to
# 디지털미디어시티 are too few, so those arrivals stay unknown.
TERMINAL_SEC = {
    ("인천공항1터미널", "인천공항2터미널"): 360,
    ("공덕", "서울역"): 240,
    ("계양", "검암"): 360,
}

# (day mask, towards 인천공항2터미널, last stop code) -> departure minutes
Board = dict[tuple[int, bool, str], list[int]]


def stations() -> list[str]:
    names = [
        fields[4]
        for row in NETWORK.read_text(encoding="utf8").splitlines()
        if (fields := row.split("\t"))[3] == ROUTE
    ]
    if len(names) != len(CODES) or (names[0], names[-1]) != (
        "서울역",
        "인천공항2터미널",
    ):
        raise ValueError(f"unexpected route {names}")
    return names


def parse_page(path: Path, station: str) -> Board:
    page = BeautifulSoup(path.read_text(encoding="utf8"), "html.parser")
    title = page.select_one(".comSchedule")
    if title is None or station.removesuffix("역") not in page.get_text():
        raise ValueError(f"{path.name}: not the timetable of {station}")
    tables = page.select(".comSchedule table")
    if len(tables) != len(CAPTIONS):
        raise ValueError(f"{path.name}: {len(tables)} tables")
    board: Board = defaultdict(list)
    for table, (caption, mask, outbound) in zip(tables, CAPTIONS):
        found = table.select_one("caption")
        where = f"{path.name} {caption}"
        if found is None or not found.get_text(strip=True).startswith(caption):
            raise ValueError(f"{where}: unexpected table order")
        previous = -1
        for row in table.select("tbody tr")[1:]:
            cells = row.select("td")
            if len(cells) != 2 or not cells[0].get_text(strip=True).isdigit():
                raise ValueError(f"{where}: unexpected row")
            hour = int(cells[0].get_text(strip=True))
            hour += 24 if hour < 3 else 0
            for span in cells[1].select("span[data-id]"):
                code, text = str(span["data-id"]), span.get_text(strip=True)
                if not text.isdigit() or int(text) > 59 or code[1:] not in CODES:
                    raise ValueError(f"{where}: unexpected entry {code} {text!r}")
                minute = 60 * hour + int(text)
                if minute < previous:
                    raise ValueError(f"{where}: times not in order")
                previous = minute
                if code[0] == "B":
                    board[mask, outbound, code[1:]].append(minute)
                elif code[0] != "A":
                    raise ValueError(f"{where}: unknown service {code}")
    return board


def fetch(folder: Path):
    import requests

    folder.mkdir(parents=True, exist_ok=True)
    for code, station in zip(CODES, stations()):
        page = folder / f"{code}.html"
        if page.exists():
            raise FileExistsError(page)
        response = requests.get(
            URL.format(code), timeout=40, headers={"User-Agent": "Mozilla/5.0"}
        )
        response.raise_for_status()
        page.write_bytes(response.content)
        parse_page(page, station)
        time.sleep(1.0)


def source(folder: Path, _line: str):
    names = stations()
    groups = defaultdict(lambda: defaultdict(list))
    for i, (code, station) in enumerate(zip(CODES, names)):
        board = parse_page(folder / f"{code}.html", station)
        for (mask, outbound, last), times in board.items():
            dest = CODES.index(last)
            if (dest > i) != outbound:
                raise ValueError(f"{station}: {last} is not towards this direction")
            groups[mask, dest, outbound, 0][i] += times
    if {k[0] for k in groups} != {1, 6}:
        raise ValueError("a day type is missing")
    return "S공항철도", names, groups


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    if args.fetch:
        fetch(args.folder)
    convert(args.folder, "arex (operator)", args.write, source)
    if args.write:
        estimate_terminals("S공항철도", TERMINAL_SEC)
