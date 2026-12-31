"""양산선: the operator's station tables (https://www.yangsanmetro.kr/guide/service-schedule).

One page per station and direction, minutes only, no arrival at the terminals. The site says weekday
and holiday trains are the same.

    python tools/yangsan.py pages --fetch     # download into a new folder
    python tools/yangsan.py pages             # check only
    python tools/yangsan.py pages --write     # then run pack.py
"""

from __future__ import annotations

import argparse
import gzip
import re
import time
from pathlib import Path

from bs4 import BeautifulSoup

URL = "https://www.yangsanmetro.kr/guide/service-schedule?station={}&dir={}"
KEY = "B양산선"
STATIONS = {
    101: "노포",
    102: "사송",
    103: "내송",
    104: "양산시청",
    105: "양산중앙",
    106: "신기",
    107: "북정",
}
TABS = {"up": "upbound", "down": "southbound"}
EVERY_DAY = 7
# Minutes between departures of neighbouring stations.
HOP = (2, 7)
HOPS: dict[frozenset[str], tuple[int, int]] = {frozenset(("내송", "양산시청")): (6, 8)}
ROOT = Path(__file__).resolve().parents[1]


def fetch(folder: Path) -> None:
    import requests

    folder.mkdir(parents=True)
    for station in STATIONS:
        for direction in TABS:
            time.sleep(1.0)
            r = requests.get(URL.format(station, direction), timeout=30)
            r.raise_for_status()
            (folder / f"{station}-{direction}.htm").write_bytes(r.content)


def board(page: bytes, station: int, direction: str) -> list[int]:
    """Departure minutes of one station towards one end."""
    tab = BeautifulSoup(page, "html.parser").select_one(f".{TABS[direction]}-line-tab")
    chosen = tab and tab.select_one(".station-link.on")
    if tab is None or chosen is None or STATIONS[station] not in chosen.get_text():
        raise ValueError(f"{station} {direction}: not the page of {STATIONS[station]}")
    times: list[int] = []
    for row in tab.select(".daily-timetable tbody tr"):
        hour = row.select_one(".hour")
        for cell in row.select("td span"):
            minute = re.fullmatch(
                r"(?:첫차|막차)?\s*([0-5]?\d)", cell.get_text(" ", strip=True)
            )
            if hour is None or minute is None:
                raise ValueError(f"{station} {direction}: unexpected cell {cell}")
            h = int(re.sub(r"\D", "", hour.get_text()))
            times.append((h if h >= 3 else h + 24) * 60 + int(minute[1]))
    if times != sorted(set(times)):
        raise ValueError(f"{station} {direction}: times not in order")
    return times


def join(boards: list[tuple[str, list[int]]]) -> list[list[tuple[str, int]]]:
    """Trains of one direction. Trains keep their order, and some start at a station in between."""
    active: list[list[tuple[str, int]]] = []
    for name, times in boards:
        waiting, active = active, []
        for t in times:
            low, high = HOPS.get(
                frozenset((name, waiting[0][-1][0])) if waiting else frozenset(), HOP
            )
            if waiting and low <= t - waiting[0][-1][1] <= high:
                active.append([*waiting.pop(0), (name, t)])
            else:
                active.append([(name, t)])
        if waiting:
            raise ValueError(f"{name}: {len(waiting)} trains do not arrive")
    return active


def rows(folder: Path) -> list[str]:
    """Lines of the timetable file."""
    out: list[tuple[int, str]] = []
    for direction in TABS:
        order = sorted(STATIONS, reverse=direction == "up")
        boards = [
            (
                STATIONS[s],
                board((folder / f"{s}-{direction}.htm").read_bytes(), s, direction),
            )
            for s in order
        ]
        dest, last = boards.pop()
        if last or not all(times for _, times in boards):
            raise ValueError(f"{direction}: departures missing or at the last station")
        trains = join(boards)
        joined = sorted((n, t) for train in trains for n, t in train)
        if joined != sorted((n, t) for n, times in boards for t in times):
            raise ValueError(f"{direction}: the trains do not give back the tables")
        for train in trains:
            if train[-1][0] != boards[-1][0]:
                raise ValueError(f"{direction}: a train ends before {dest}")
            names = ",".join([*(n for n, _ in train), dest])
            minutes = ",".join([*(str(t) for _, t in train), "-1"])
            out.append((train[0][1], f"{EVERY_DAY}\t0\t{dest}\t{names}\t{minutes}\n"))
    return [line for _, line in sorted(out)]


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    if args.fetch:
        fetch(args.folder)
    lines = rows(args.folder)
    print(f"{KEY}: trains={len(lines)}")
    if args.write:
        path = ROOT / "trains" / f"{KEY}.tsv.gz"
        with (
            path.open("wb") as f,
            gzip.GzipFile(filename="", mode="wb", fileobj=f, mtime=0) as gz,
        ):
            gz.write("".join(lines).encode("utf8"))


if __name__ == "__main__":
    main()
