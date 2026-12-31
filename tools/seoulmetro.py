"""Seoul Metro train timetable (1~8호선, every station of 1호선 and 4호선 through trains included).

Source: source/seoulmetro.csv, 서울교통공사_서울 도시철도 열차운행시각표
(https://www.data.go.kr/data/15098251/fileData.do, CP949, one row per train and station).
4호선: source/line4.xlsx instead, the table attached to the operator's notice of 2026-11-27, in force
from 2026-12-07 (http://www.seoulmetro.co.kr/kr/board.do?menuIdx=546&bbsIdx=2222082).
5호선 weekday: the trains of source/line5.xlsx, attached to the notice of 2026-12-30 and in force from
2026-12-31 (http://www.seoulmetro.co.kr/kr/board.do?menuIdx=546&bbsIdx=2222233), replace the trains
with the same number. 9599 is only in the csv and stays.
One sheet per day type and direction, one column per train. A passed station has equal arrival and departure.
Output: trains/<LINEKEY>.tsv.gz in the format of timetable.py.

    python tools/seoulmetro.py --fetch       # download the file of 1~8호선
    python tools/seoulmetro.py S1            # check only
    python tools/seoulmetro.py S1 --write    # then run express.py and pack.py

A station an express train passes has the arrival 00:00:00, no arrival although the train
does not start there, or no departure although it does not end there. Those rows are left out. 00:00:00 is never midnight here: the
file writes hours past midnight as 24 and 25. Local trains listed with two stations that are
not next to each other (5호선 둔촌동 → 상일동) are left out too: no map shows them to riders.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import timetable
from timetable import Row, Seg, extend_loops, known, network_stations, norm, valid

PAGE = "https://www.data.go.kr/data/15098251/fileData.do"
DETAIL = "https://www.data.go.kr/tcs/dss/selectFileDataDownload.do"
DOWNLOAD = "https://www.data.go.kr/cmm/cmm/fileDownload.do"
SRC = timetable.ROOT / "source" / "seoulmetro.csv"
LINE4 = timetable.ROOT / "source" / "line4.xlsx"
LINE5 = timetable.ROOT / "source" / "line5.xlsx"
SHEETS = {
    "S4": {
        f"4호선 {d} {w}": m
        for d, m in (("평일", 1), ("휴일", 6))
        for w in ("상행", "하행")
    },
    "S5": {f"5호선 평일 {w}": 1 for w in ("상행", "하행")},
}
SHEET_NAMES = {"별가람": "별내별가람"}
DAYS = {"DAY": 1, "SAT": 2, "END": 4}
LINES = {f"S{n}": str(n) for n in range(1, 9)}
UNSET = ("", "00:00:00")


def edition(page: str) -> tuple[str, str]:
    """(effective date yyyymmdd, file id) of the dataset page."""
    dates = set(re.findall(r"열차운행시각표_(\d{8})", page))
    ids = set(re.findall(r"fn_fileDataDown\('15098251', '(uddi:[0-9a-f-]+)'", page))
    if len(dates) != 1 or len(ids) != 1:
        raise ValueError(f"dataset page: dates {sorted(dates)}, files {len(ids)}")
    return dates.pop(), ids.pop()


def fetch(path: Path) -> str:
    """Download the current file and return its effective date."""
    import requests

    def get(url: str, **params: str) -> requests.Response:
        response = requests.get(
            url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=120
        )
        response.raise_for_status()
        time.sleep(1.0)
        return response

    date, detail = edition(get(PAGE).text)
    info = get(
        DETAIL, publicDataPk="15098251", publicDataDetailPk=detail, fileDetailSn="1"
    ).json()
    if not str(info["dataSetFileDetailInfo"]["dataNm"]).endswith(date):
        raise ValueError("the file is not the one on the dataset page")
    body = get(
        DOWNLOAD, atchFileId=info["atchFileId"], fileDetailSn=str(info["fileDetailSn"])
    ).content
    if not body.decode("cp949").startswith('"고유번호","호선"'):
        raise ValueError("the download is not the timetable file")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return date


@dataclass
class Train:
    number: str
    mask: int
    express: int
    dest: str
    stops: list[
        tuple[str, int | None, int | None]
    ]  # name, arrival, departure in seconds


def seconds(value: str) -> int | None:
    if value in UNSET:
        return None
    h, m, s = (int(x) for x in value.split(":"))
    if not (3 <= h <= 26 and m < 60 and s < 60):
        raise ValueError(f"unexpected time {value}")
    return h * 3600 + m * 60 + s


def read(path: Path, key: str) -> list[Train]:
    """Trains of one line. Raises when a train is not a clean run between its two ends."""
    timetable.STATIONS.update(network_stations())
    groups: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    with path.open(encoding="cp949", newline="") as f:
        for r in csv.DictReader(f):
            if r["호선"] == LINES[key]:
                groups[r["열차코드"], r["주중주말"]].append(r)
    out: list[Train] = []
    for (number, day), rows in groups.items():
        where = f"{key} {day} {number}"
        ends = {(r["출발역"], r["도착역"], r["급행여부"]) for r in rows}
        if len(ends) != 1:
            raise ValueError(f"{where}: more than one train")
        first, last, express = ends.pop()
        dest = norm(last, key)
        stops = []
        for r in rows:
            name = norm(r["역사명"], key)
            if not known(name, key):
                raise ValueError(f"{where}: {name} is not in network.tsv")
            arr, dep = seconds(r["열차도착시간"]), seconds(r["열차출발시간"])
            if arr is None and (
                dep is None or r["열차도착시간"] or name != norm(first, key)
            ):
                if express == "1":
                    continue
                if dep is None:
                    raise ValueError(f"{where}: no time at {name}")
            if express == "1" and dep is None and name != dest:
                continue
            stops.append((name, arr, dep))
        stops.sort(key=lambda s: s[2] if s[2] is not None else s[1] or 0)
        times = [t for _, a, d in stops for t in (a, d) if t is not None]
        if times != sorted(times) or len(stops) < 2:
            raise ValueError(f"{where}: times not in order")
        if stops[0][0] != norm(first, key) or stops[-1][0] != dest:
            raise ValueError(
                f"{where}: {stops[0][0]}~{stops[-1][0]} is not {first}~{last}"
            )
        out.append(Train(number, DAYS[day], int(express), dest, stops))
    if {t.mask for t in out} != set(DAYS.values()):
        raise ValueError(f"{key}: a day type is missing")
    hops = {
        (a[0], b[0])
        for t in out
        if len(t.stops) > 2
        for a, b in zip(t.stops, t.stops[1:])
    }
    return [
        t
        for t in out
        if t.express or len(t.stops) > 2 or (t.stops[0][0], t.stops[1][0]) in hops
    ]


def clock(value: Any) -> int | None:
    """Seconds of a sheet cell; hours past midnight come as 0 or 1, or as a day and more."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        h, m, s = (int(x) for x in value.split(":"))
        if h > 26 or m > 59 or s > 59:
            raise ValueError(f"unexpected time {value}")
        return (h * 3600 + m * 60 + s) % 86400
    if isinstance(value, dt.timedelta):
        return int(value.total_seconds()) % 86400
    if isinstance(value, (dt.time, dt.datetime)):
        return value.hour * 3600 + value.minute * 60 + value.second
    raise ValueError(f"unexpected time {value!r}")


def read_sheets(path: Path, key: str) -> list[Train]:
    """Trains of the operator's sheets of one line. A station with no dwell is passed."""
    from openpyxl import load_workbook

    timetable.STATIONS.update(network_stations())
    out: list[Train] = []
    book = load_workbook(path, data_only=True)
    if [s.title for s in book.worksheets] != list(SHEETS[key]):
        raise ValueError(f"unexpected sheets {book.sheetnames}")
    for sheet in book.worksheets:
        rows = list(sheet.iter_rows(values_only=True))
        if [r[0] for r in rows[:4]] != ["열차번호", "출발역", "도착역", "연결열번"]:
            raise ValueError(f"{sheet.title}: unexpected header")
        for col in range(2, len(rows[0])):
            if rows[0][col] is None:
                continue
            where = f"{sheet.title} {rows[0][col]}"
            first, dest = (norm(str(rows[i][col]), key) for i in (1, 2))
            times: dict[str, dict[str, int]] = {}
            name, late, previous = "", 0, -1
            for r in rows[4:]:
                name = (
                    norm(SHEET_NAMES.get(str(r[0]), str(r[0])), key) if r[0] else name
                )
                at = clock(r[col])
                if at is None:
                    continue
                if not known(name, key) or r[1] not in ("도착", "출발"):
                    raise ValueError(f"{where}: unexpected row {name} {r[1]}")
                late = 86400 if late or at < 3 * 3600 else 0
                if at + late < previous:
                    raise ValueError(f"{where}: times not in order at {name}")
                previous = at + late
                times.setdefault(name, {})[str(r[1])] = previous
            stops = [
                (n, t.get("도착"), t.get("출발"))
                for n, t in times.items()
                if t.get("도착") != t.get("출발")
            ]
            if len(stops) < 2 or stops[0][0] != first or stops[-1][0] != dest:
                raise ValueError(
                    f"{where}: {[s[0] for s in stops[:1] + stops[-1:]]} is not {first}~{dest}"
                )
            passed = len(stops) < len(times)
            out.append(
                Train(
                    str(rows[0][col]),
                    SHEETS[key][sheet.title],
                    int(passed),
                    dest,
                    stops,
                )
            )
    return out


def trains_of(key: str) -> list[Train]:
    if key == "S4":
        return read_sheets(LINE4, key)
    trains = read(SRC, key)
    if key == "S5":
        newer = read_sheets(LINE5, key)
        numbers = {t.number for t in newer}
        trains = [t for t in trains if t.mask != 1 or t.number not in numbers] + newer
    return trains


def joined(values: list[int | None]) -> str:
    return ",".join("-1" if v is None else str(v) for v in values)


def table(trains: list[Train]) -> dict[Row, int]:
    """Rows of the boarding table: minutes are departures, or the arrival at the last stop."""
    days: dict[int, list[Seg]] = defaultdict(list)
    for t in trains:
        mins = [(d if d is not None else a) for _, a, d in t.stops]
        days[t.mask].append(
            Seg(
                t.express,
                t.dest,
                [n for n, _, _ in t.stops],
                [None if m is None else m // 60 for m in mins],
                [None if a is None else a // 60 for _, a, _ in t.stops],
            )
        )
    rows: dict[Row, int] = {}
    for mask, segs in days.items():
        extend_loops(segs)
        for s in segs:
            if not valid(s):
                raise ValueError(f"invalid run to {s.dest}")
            row = (s.express, s.dest, ",".join(s.names), joined(s.mins), joined(s.arrs))
            rows[row] = rows.get(row, 0) | mask
    return rows


def departures(rows: dict[Row, int]) -> Counter[tuple[str, int, str, str, int]]:
    """(station, minute, next station, destination, day) of every departure; laps joined by extend_loops count once."""
    out: set[tuple[str, int, str, str, int]] = set()
    for (_, dest, names, mins, _), mask in rows.items():
        ns, ms = names.split(","), mins.split(",")
        lap = next(
            (i for i in range(timetable.LOOP_STOPS, len(ns)) if ns[i] == ns[0]), len(ns)
        )
        for i in range(min(lap, len(ns) - 1)):
            if ms[i] != "-1":
                out |= {
                    (ns[i], int(ms[i]), ns[i + 1], dest, b)
                    for b in DAYS.values()
                    if mask & b
                }
    return Counter(out)


def bundled(key: str) -> dict[Row, int]:
    rows: dict[Row, int] = {}
    with gzip.open(
        (timetable.ROOT / "trains") / f"{key}.tsv.gz", "rt", encoding="utf8"
    ) as f:
        for line in f:
            v = line.rstrip("\n").split("\t")
            rows[int(v[1]), v[2], v[3], v[4], v[5] if len(v) > 5 else ""] = int(v[0])
    return rows


def write(
    key: str, rows: dict[Row, int], folder: Path = (timetable.ROOT / "trains")
) -> None:
    order = sorted(rows.items(), key=lambda kv: (int(kv[0][3].split(",")[0]), kv[0]))
    body = "".join(
        f"{mask}\t{e}\t{dest}\t{names}\t{mins}\t{arrs}\n"
        for (e, dest, names, mins, arrs), mask in order
    )
    with (
        (folder / f"{key}.tsv.gz").open("wb") as f,
        gzip.GzipFile(filename="", mode="wb", fileobj=f, mtime=0) as gz,
    ):
        gz.write(body.encode("utf8"))


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument(
        "lines", nargs="*", metavar="LINEKEY", help="default: 1~8호선, check only"
    )
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    if args.fetch:
        print("effective date", fetch(SRC))
    if args.write and not args.lines:
        parser.error("name the lines to write")
    for key in args.lines or LINES:
        try:
            trains = trains_of(key)
            rows = table(trains)
        except ValueError as error:
            if args.write:
                raise
            print(key, error)
            continue
        new, old = departures(rows), departures(bundled(key))
        print(
            f"{key}: trains={len(trains)} rows={len(rows)} departures={len(new)} app={len(old)} same={len(new & old)}"
        )
        if args.write:
            write(key, rows)


if __name__ == "__main__":
    main()
