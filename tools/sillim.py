"""Read Sillim Line station tables from the operator site (sillimlrt.com, 열차시각표).

One page per station: 평일 and 주말·공휴일 tabs, each with 하행(관악산방면) and
상행(샛강방면) departures by hour. The pages give no destination; every train is
taken to run to the end of the line, and trains starting mid-line appear as
extra departures from their first station.
"""

import itertools
import re
import ssl
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

from bs4 import BeautifulSoup, Tag

from station_boards import NETWORK, convert, estimate_terminals, normalize

ROOT = Path(__file__).resolve().parent.parent
URL = "https://www.sillimlrt.com/kr/html/sub01/010102{:02d}.html"
ROUTE = "SM-SILLIM-main"
# The server leaves out its intermediate certificate, so the Let's Encrypt ones that can
# issue it are kept here. Each still has to lead to a root the system trusts.
CHAIN = Path(__file__).resolve().parent / "sillim_chain.pem"
TABS = (("tab1", 1), ("tab2", 6))  # weekday; Saturday and holiday share one table
DIRECTIONS = ("관악산방면", "샛강방면")

Board = dict[tuple[int, int], list[int]]  # (day mask, direction) -> departure minutes

# The 주말·공휴일 샛강방면 table of 보라매 repeats other rows at 20시 and 21시, which puts
# its trains after their own 서울지방병무청 departures. The 17 trains are in the KRIC
# 20260630 records with the same 보라매공원 and 서울지방병무청 minutes as the pages;
# their 보라매 minutes come from those records. Remove this once the page is corrected.
MISPRINT = ("보라매", 6, 1)
PRINTED = {20: [4, 11, 18, 25, 32, 39, 46, 53], 21: [2, 9, 16, 23, 30, 37, 44, 51, 58]}
RECORDED = {20: [1, 8, 15, 22, 29, 36, 43, 50, 57], 21: [4, 11, 18, 25, 32, 39, 46, 53]}

# Last hop to each terminus in seconds: lower median of the KRIC 20260630 records
# (120 s in 328 of 348 runs to 관악산, 60 s in 332 of 346 runs to 샛강).
TERMINAL_SEC = {("서울대벤처타운", "관악산"): 120, ("대방", "샛강"): 60}


def stations() -> list[str]:
    names = [
        fields[4]
        for row in NETWORK.read_text(encoding="utf8").splitlines()
        if (fields := row.split("\t"))[3] == ROUTE
    ]
    if len(names) != 11 or (names[0], names[-1]) != ("샛강", "관악산"):
        raise ValueError(f"unexpected route {names}")
    return names


def minutes(text: str, where: str) -> list[int]:
    """Minutes of one hour. The site sometimes drops a space or leaves a comma."""
    out = []
    for token in re.split(r"[\s,]+", text.strip()):
        if token in ("", "-"):
            continue
        if not token.isdigit() or len(token) % 2:
            raise ValueError(f"{where}: unexpected entry {token!r}")
        out += [int(token[i : i + 2]) for i in range(0, len(token), 2)]
    if any(m > 59 for m in out) or any(b <= a for a, b in itertools.pairwise(out)):
        raise ValueError(f"{where}: minutes {out}")
    return out


def parse_page(path: Path, station: str) -> Board:
    page = BeautifulSoup(path.read_text(encoding="utf8"), "html.parser")
    selected = page.select_one("#tab_moType1 li.on")
    if selected is None or normalize(selected.get_text(strip=True)) != normalize(
        station
    ):
        raise ValueError(f"{path.name}: not the page of {station}")
    board: Board = {}
    for tab, mask in TABS:
        panel = page.select_one(f"#{tab}")
        tables = panel.select("table") if panel else []
        if len(tables) != 3:
            raise ValueError(f"{path.name} {tab}: {len(tables)} tables")
        for direction, table in enumerate(tables[1:]):
            caption = table.find_previous(string=re.compile(r"방면"))
            where = f"{path.name} {tab} {DIRECTIONS[direction]}"
            if caption is None or DIRECTIONS[direction] not in caption:
                raise ValueError(f"{where}: unexpected table order")
            times = []
            for row in table.select("tbody tr"):
                cells = [c for c in row.children if isinstance(c, Tag)]
                if len(cells) != 2 or not cells[0].get_text(strip=True).isdigit():
                    raise ValueError(f"{where}: unexpected row {row.get_text(' ')!r}")
                hour = int(cells[0].get_text(strip=True))
                hour += 24 if hour < 3 else 0
                times += [60 * hour + m for m in minutes(cells[1].get_text(" "), where)]
            if any(b <= a for a, b in itertools.pairwise(times)):
                raise ValueError(f"{where}: times not in order")
            board[mask, direction] = times
    return board


def download(number: int, timeout: float = 30) -> bytes:
    context = ssl.create_default_context()
    context.load_verify_locations(CHAIN)
    # Python 3.13 turns this on, which would end the check at a certificate in CHAIN.
    context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    request = urllib.request.Request(
        URL.format(number), headers={"User-Agent": "Mozilla/5.0"}
    )
    with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
        return response.read()


def fetch(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    for i, station in enumerate(stations(), 1):
        page = folder / f"{i:02d}.html"
        if page.exists():
            raise FileExistsError(page)
        page.write_bytes(download(i))
        parse_page(page, station)
        time.sleep(1.0)


def corrected(times: list[int]) -> list[int]:
    printed = {h: [t % 60 for t in times if t // 60 == h] for h in PRINTED}
    if printed != PRINTED:
        raise ValueError(f"보라매 page changed, review MISPRINT: {printed}")
    kept = [t for t in times if t // 60 not in PRINTED]
    return sorted(kept + [60 * h + m for h, row in RECORDED.items() for m in row])


def source(folder: Path, _line: str):
    names = stations()
    last = len(names) - 1
    groups = defaultdict(lambda: defaultdict(list))
    for i, station in enumerate(names):
        board = parse_page(folder / f"{i + 1:02d}.html", station)
        if station == MISPRINT[0]:
            board[MISPRINT[1:]] = corrected(board[MISPRINT[1:]])
        for (mask, direction), times in board.items():
            dest = 0 if direction else last
            if times and i == dest:
                raise ValueError(f"{station}: departures past the last stop")
            if times:
                groups[mask, dest, direction == 0, 0][i] += times
    if {k[0] for k in groups} != {1, 6}:
        raise ValueError("a day type is missing")
    return "S신림선", names, groups


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    if args.fetch:
        fetch(args.folder)
    convert(args.folder, "sillim (operator)", args.write, source)
    if args.write:
        estimate_terminals("S신림선", TERMINAL_SEC)
