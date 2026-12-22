"""Read Seoul Metro Line 9 station tables (metro9.co.kr, subwayTmAjax.do).

One page per station and day type: DT (weekday) and HD (Saturday and holiday).
Each lists departures by hour in two columns, 중앙보훈병원 방면 and 개화 방면;
* marks express and parentheses a short run. Westbound express ends at Gimpo.
Match in order by destination and class.

Every page carries the date its table takes effect (adptnStrtDt). The weekday
page served by default gives that date for both tabs; the holiday pages are
requested with it. All pages of one collection must give the same date.
"""

import datetime
import itertools
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from station_boards import convert

ROOT = Path(__file__).resolve().parent.parent
URL = "https://www.metro9.co.kr/prog/subwayTm/kor/sub01_02/subwayTmAjax.do"
FOLDERS = {"DT": "line9", "HD": "holiday9"}
MASKS = {"DT": 1, "HD": 6}

STATIONS = (
    "개화",
    "김포공항",
    "공항시장",
    "신방화",
    "마곡나루",
    "양천향교",
    "가양",
    "증미",
    "등촌",
    "염창",
    "신목동",
    "선유도",
    "당산",
    "국회의사당",
    "여의도",
    "샛강",
    "노량진",
    "노들",
    "흑석",
    "동작",
    "구반포",
    "신반포",
    "고속터미널",
    "사평",
    "신논현",
    "언주",
    "선정릉",
    "삼성중앙",
    "봉은사",
    "종합운동장",
    "삼전",
    "석촌고분",
    "석촌",
    "송파나루",
    "한성백제",
    "올림픽공원",
    "둔촌오륜",
    "중앙보훈병원",
)
CODE = {name: 4101 + i for i, name in enumerate(STATIONS)}
POS = {name: i for i, name in enumerate(STATIONS)}
TBODY = re.compile(r"<tbody>(.*?)</tbody>", re.DOTALL)
THEAD = re.compile(r"<thead>(.*?)</thead>", re.DOTALL)
ROW = re.compile(r"<th>(\d+)시</th>(.*?)</tr>", re.DOTALL)
CELL = re.compile(r"<td>(.*?)</td>", re.DOTALL)
SPAN = re.compile(r"<span[^>]*>(.*?)</span>", re.DOTALL)
ENTRY = re.compile(r"(\*?)(\d{1,2})분(?:\(([^)]+)\))?")
EFFECTIVE = re.compile(r'id="adptnStrtDt" name="adptnStrtDt" value="(\d*)"')
TAB = re.compile(r'id="tmTabSe" name="tmTabSe" value="(\w*)"')
TABS = re.compile(
    r'<li[^>]*\bclass="js-tab\b([^"]*)"[^>]*\bdata-tab-se="(\w*)"'
    r'[^>]*\bdata-adptn-strt-dt="(\d*)"'
)


@dataclass(frozen=True)
class Dep:
    minute: int
    express: int
    dest: str | None


Table = list[list[Dep]]  # [direction] -> departures; 0 중앙보훈병원 방면, 1 개화 방면


def parse_body(body: str, where: str) -> Table:
    cols: Table = [[], []]
    for hour, row in ROW.findall(body):
        h = int(hour)
        h += 24 if h < 3 else 0
        cells = CELL.findall(row)
        if len(cells) != 2:
            raise ValueError(f"{where} {hour}시: {len(cells)} cells")
        for k, cell in enumerate(cells):
            for text in SPAN.findall(cell):
                m = ENTRY.fullmatch(text.strip())
                if m is None:
                    raise ValueError(
                        f"{where} {hour}시: unexpected entry {text.strip()!r}"
                    )
                minute = int(m.group(2))
                if minute > 59:
                    raise ValueError(f"{where} {hour}시: minute {minute}")
                cols[k].append(Dep(60 * h + minute, int(m.group(1) == "*"), m.group(3)))
    for k, col in enumerate(cols):
        if any(b.minute < a.minute for a, b in itertools.pairwise(col)):
            raise ValueError(f"{where} direction {k}: times not in order")
    return cols


def tab_dates(text: str) -> dict[str, str]:
    """Effective date of each tab offered on a page, by tab code (DT, HD, ...)."""
    return {tab: date for _, tab, date in TABS.findall(text)}


def check_date(value: str, where: str) -> str:
    """value when it is a real yyyymmdd date."""
    try:
        datetime.datetime.strptime(value, "%Y%m%d")
    except ValueError:
        raise ValueError(f"{where}: effective date {value!r}") from None
    return value


def read_page(text: str, where: str, code: int, tab: str) -> tuple[str, Table]:
    """Effective date and table of one station page of the given tab."""
    effective, shown = EFFECTIVE.search(text), TAB.search(text)
    if effective is None or shown is None or f"\"outsdStnCd\": '{code}'" not in text:
        raise ValueError(f"{where}: page markers missing")
    if shown[1] != tab:
        raise ValueError(f"{where}: tab {shown[1]!r}, expected {tab}")
    date = check_date(effective[1], where)
    selected = [(t, d) for on, t, d in TABS.findall(text) if "on" in on.split()]
    if selected != [(tab, date)]:
        raise ValueError(f"{where}: selected tab {selected}, page date {date}")
    head = THEAD.search(text)
    if head is None or not re.search(
        r"중앙보훈병원 방면</th>\s*<th>개화 방면", head.group(1)
    ):
        raise ValueError(f"{where}: unexpected column order")
    bodies = TBODY.findall(text)
    if len(bodies) < 2:
        raise ValueError(f"{where}: {len(bodies)} tables")
    first = parse_body(bodies[0], where)
    # The server renders the selected tab into both panels; a difference means a changed page layout.
    if parse_body(bodies[1], where) != first:
        raise ValueError(f"{where}: panels differ")
    if not first[0] and not first[1]:
        raise ValueError(f"{where}: empty timetable")
    return date, first


def parse_page(path: Path, code: int, tab: str) -> tuple[str, Table]:
    where = f"{path.parent.name}/{path.name}"
    return read_page(path.read_text(encoding="utf-8"), where, code, tab)


def load_official(root: Path) -> tuple[str, dict[str, dict[str, Table]]]:
    """The one effective date of all pages and the tables by tab and station."""
    out: dict[str, dict[str, Table]] = {}
    dates: dict[str, list[str]] = defaultdict(list)
    for tab, folder in FOLDERS.items():
        out[tab] = {}
        for name in STATIONS:
            path = root / folder / f"{CODE[name]}.html"
            date, out[tab][name] = parse_page(path, CODE[name], tab)
            dates[date].append(f"{folder}/{path.name}")
    if len(dates) != 1:
        found = {date: len(pages) for date, pages in sorted(dates.items())}
        raise ValueError(f"pages on different effective dates: {found}")
    check_coverage(out)
    return next(iter(dates)), out


def edition(root: Path) -> str:
    """Effective date (yyyymmdd) shared by every collected page."""
    return load_official(root)[0]


def check_coverage(data: dict[str, dict[str, Table]]) -> None:
    """Both day types, both directions, local and express trains are all there.

    Every station but the terminus of a direction must have local departures in it.
    """
    for tab, boards in data.items():
        for direction, end in ((0, STATIONS[-1]), (1, STATIONS[0])):
            silent = [
                name
                for name, board in boards.items()
                if name != end and not any(not d.express for d in board[direction])
            ]
            if silent:
                raise ValueError(f"{tab} direction {direction}: no local at {silent}")
            if boards[end][direction]:
                raise ValueError(f"{tab}: departures from {end} towards itself")
            if not any(
                d.express for board in boards.values() for d in board[direction]
            ):
                raise ValueError(f"{tab} direction {direction}: no express")
    if data["DT"] == data["HD"]:
        raise ValueError("weekday and holiday tables are the same")


def params(code: int, tab: str, effective: str) -> dict[str, str | int]:
    """Form of a station request: the default weekday page, or a tab on a date."""
    if tab == "DT" and not effective:
        return {
            "outsdStnCd": code,
            "tmTabSe": "",
            "updwtDvsnCd": "",
            "trnDateCd": "",
            "adptnStrtDt": "",
        }
    return {
        "outsdStnCd": code,
        "tmTabSe": tab,
        "updwtDvsnCd": "1",
        "trnDateCd": tab,
        "adptnStrtDt": effective,
        "arrvHms": "08",
        "trnTypCd": "10",
    }


def request(code: int, tab: str = "DT", effective: str = "") -> bytes:
    import requests

    response = requests.post(URL, data=params(code, tab, effective), timeout=30)
    response.raise_for_status()
    return response.content


def holiday_date(weekday_page: bytes, where: str) -> str:
    """Effective date the weekday page gives for the holiday tab."""
    date = tab_dates(weekday_page.decode("utf-8")).get("HD")
    if date is None:
        raise ValueError(f"{where}: no holiday tab")
    return check_date(date, where)


def fetch(root: Path):
    import time

    for tab, name in FOLDERS.items():
        folder = root / name
        folder.mkdir(parents=True, exist_ok=True)
        for code in CODE.values():
            page = folder / f"{code}.html"
            if page.exists():
                raise FileExistsError(page)
            if tab == "DT":
                body = request(code)
            else:
                weekday = (root / FOLDERS["DT"] / f"{code}.html").read_bytes()
                body = request(code, tab, holiday_date(weekday, f"{code}"))
            page.write_bytes(body)
            parse_page(page, code, tab)
            time.sleep(1.0)


def source(folder, line):
    groups = defaultdict(lambda: defaultdict(list))
    _, data = load_official(folder)
    for tab, boards in data.items():
        mask = MASKS[tab]
        for station, board in boards.items():
            for direction, deps in enumerate(board):
                for dep in deps:
                    dest = (
                        POS[dep.dest]
                        if dep.dest
                        else (dep.express if direction else len(STATIONS) - 1)
                    )
                    if dest == POS[station] or (dest > POS[station]) != (
                        direction == 0
                    ):
                        raise ValueError(
                            f"{tab} {station}: {dep} not towards direction {direction}"
                        )
                    groups[mask, dest, direction == 0, dep.express][
                        POS[station]
                    ].append(dep.minute)
    return "S9", STATIONS, groups


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ROOT / "source")
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    if args.fetch:
        fetch(args.root)
    print("effective", edition(args.root))
    convert(args.root, "metro9", args.write, source)
