"""코레일 전동열차 시각표 (xlsx on https://www.korail.com, 열차시간표 board), one column per train.

The file address is /file/cubedata/COMMON/ and the fileId of the post in BOARD.

Each sheet has 시발역, 종착역 and 열차번호 rows, then two rows per station: arrival and departure to
30 seconds. A passed station has no arrival. Station names are cut to three letters. There is no
Saturday table: 휴일 covers Saturday, Sunday and holidays.

동해선: posted 2026-12-24, in force from 2026-12-31 (북울산 opened).

    python tools/korail.py source/donghae.xlsx           # check only
    python tools/korail.py source/donghae.xlsx --write   # then run pack.py
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
from typing import Any

import timetable
from seoulmetro import Train, bundled, departures, table, write
from timetable import known, network_stations

BOARD = "https://www.korail.com/com/userBoard.do?schBcid=ticketTable&mode=list&page=1&schStr=&bdCode="
KEY = "B동해선"
SHEETS = {
    f"{d} {w}": m for d, m in (("평일", 1), ("휴일", 6)) for w in ("상행", "하행")
}
NAMES = {
    "거제해": "거제해맞이",
    "부교대": "교대",
    "부산원": "부산원동",
    "신해운": "신해운대",
    "오시리": "오시리아",
    "좌천": "좌천(동해선)",
}
NIGHT = 3 * 3600


def seconds(value: Any) -> int | None:
    """Seconds of the service day; before 03:00 belongs to the day before."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, str):
        h, m, s = (int(x) for x in value.split(":"))
        at = h * 3600 + m * 60 + s
    elif isinstance(value, (int, float)):
        at = round(value * 86400)
    elif isinstance(value, (dt.time, dt.datetime)):
        at = value.hour * 3600 + value.minute * 60 + value.second
    else:
        raise TypeError(f"unexpected time {value!r}")
    at %= 86400
    return at if at >= NIGHT else at + 86400


def posts(body: bytes, word: str) -> list[list[str]]:
    """Title and file of the timetables on the board, temporary ones left out."""
    found = [
        [str(p["bdTitle"]).strip(), *p["fileId"]]
        for p in json.loads(body)["boardList"]
        if word in p["bdTitle"] and "임시" not in p["bdTitle"]
    ]
    if not found:
        raise ValueError("no timetable on the board")
    return sorted(found)


def read(path: Path) -> list[Train]:
    from openpyxl import load_workbook

    timetable.STATIONS.update(network_stations())
    book = load_workbook(path, data_only=True)
    if [s.title for s in book.worksheets] != list(SHEETS):
        raise ValueError(f"unexpected sheets {book.sheetnames}")

    def station(value: object) -> str:
        text = str(value).strip()
        name = NAMES.get(text, text)
        if not known(name, KEY):
            raise ValueError(f"{name} is not in network.tsv")
        return name

    out: list[Train] = []
    for sheet in book.worksheets:
        rows = [r[1:] for r in sheet.iter_rows(values_only=True)]
        head = next(i for i, r in enumerate(rows) if r[0] == "시발역")
        first, last, number = rows[head : head + 3]
        if (last[0], number[0]) != ("종착역", "열차번호"):
            raise ValueError(f"{sheet.title}: unexpected header")
        body = rows[head + 3 :]
        labels = [
            (i, station(r[0])) for i, r in enumerate(body) if str(r[0] or "").strip()
        ]
        if [i for i, _ in labels] != list(range(0, 2 * len(labels), 2)):
            raise ValueError(f"{sheet.title}: unexpected station rows")
        for col in range(1, len(number)):
            if not str(number[col] or "").strip():
                continue
            where = f"{sheet.title} {number[col]}"
            stops = [
                (name, seconds(body[i][col]), seconds(body[i + 1][col]))
                for i, name in labels
            ]
            stops = [s for s in stops if s[1:] != (None, None)]
            ends = (stops[0][0], stops[-1][0])
            if ends != (station(first[col]), station(last[col])):
                raise ValueError(f"{where}: runs {ends}")
            if any(None in s[1:] for s in stops[1:-1]):
                raise ValueError(f"{where}: a station is passed")
            times = [t for s in stops for t in s[1:] if t is not None]
            if times != sorted(times):
                raise ValueError(f"{where}: times not in order")
            number_text = str(number[col]).strip()
            out.append(Train(number_text, SHEETS[sheet.title], 0, ends[1], stops))
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("file", type=Path)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    trains = read(args.file)
    rows = table(trains)
    new, old = departures(rows), departures(bundled(KEY))
    print(
        f"{KEY}: trains={len(trains)} rows={len(rows)} departures={len(new)} app={len(old)} same={len(new & old)}"
    )
    if args.write:
        write(KEY, rows)


if __name__ == "__main__":
    main()
