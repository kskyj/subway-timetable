"""Daily change check of the timetable sources; refresh the lines that changed.

Each watch fetches one page (one station of a line, or one page for a group of
lines; the weekday and holiday pages of one station for 9호선) and reduces it to
its timetable content. The sha256 of that content is
compared with state/watch.json.

- Same hash: nothing to do.
- Changed, automatic line: collect the whole line again into a temporary folder,
  convert it with the checks of station_boards.convert (every departure of the
  source must come out unchanged), check the rows, then replace trains/<KEY>.tsv.gz,
  rebuild the express.gz block of the line when it has one, and raise the pack
  version. Any failure leaves the data as it was and is reported.
- Dated source (9호선): the pages give the date the table takes effect. A table
  that takes effect after today (Korean date) is held, not an error: nothing is
  replaced or reported, and it is applied on its date. A collection whose pages
  give different dates, or a date before the published one, fails.
- Changed, watched line: the data needs a source this tool cannot collect (KRIC
  file, operator PDF). Report it for a person to review.
- Page not reachable (blocked, timeout, server error): a failed check, not a
  change. Reported after UNREACHABLE_REPORT failures in a row.
- Page reachable but unreadable: a structure change. Reported.

Exit status: 0 nothing for a person to do, 2 see the report, 1 the run crashed.
"""

from __future__ import annotations

import argparse
import datetime
import gzip
import hashlib
import json
import re
import ssl
import tempfile
import time
import traceback
import urllib.error
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import requests
from bs4 import BeautifulSoup

import arex
import bglrt
import express
import fetch_boards
import korail
import metro9
import pack
import seoulmetro
import sillim
import station_boards
import yangsan

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state" / "watch.json"
GAP = 1.5  # seconds between watch requests
UNREACHABLE_REPORT = 3  # failed checks in a row before a report
MAX_CHANGE = 0.25  # largest share by which the runs of one day type may change
# Failures of collection, conversion and checks. Anything else crashes the run,
# which also leaves the data as it was (the workflow commits only after a clean exit).
REFRESH_ERRORS = (
    ValueError,
    LookupError,
    AssertionError,
    OSError,
    EOFError,
    requests.RequestException,
)
KRIC_URL = "https://data.kric.go.kr/rips/M_01_01/detail.do?id=900"
# Tables taken from a later notice of the operator than the 1~8호선 file. The file
# replaces them once it takes effect on that date or after.
NEWER = {"S4": "20261207", "S5": "20261231"}
DAYS = {1: "평일", 2: "토요일", 4: "일·공휴일"}

TITLE_FAILED = "시간표 자동 갱신 실패"
TITLE_REVIEW = "시간표 변경 감지: 수동 검토 필요"
TITLE_STRUCTURE = "감시 쪽 구조 변경"
TITLE_UNREACHABLE = "감시 쪽 접속 실패"


class Unreachable(Exception):
    """The page could not be fetched: network error, block, timeout or server error."""


class Structure(Exception):
    """The page was fetched but its timetable could not be read."""


class Held(Exception):
    """The collected table takes effect after today."""

    def __init__(self, effective: str):
        super().__init__(f"적용일 {effective}")
        self.effective = effective


@dataclass(frozen=True)
class Watch:
    name: str  # state key
    keys: tuple[str, ...]  # timetable files this page stands for
    kind: str  # watched page: allnosun | arex | sillim | metro9 | seoulmetro | kric | korail | yangsan
    page: str  # allnosun "line/station id", else the code of a station or file
    auto: bool  # refresh automatically on a change
    label: str
    collect: str = ""  # source of the data when it is not the watched page: bglrt

    @property
    def source(self) -> str:
        return self.collect or self.kind


def allnosun(key: str, page: str, label: str, auto: bool) -> Watch:
    return Watch(key, (key,), "allnosun", page, auto, label)


KRIC_KEYS = (
    "S경강선",
    "S우이신설선",
    "D1",
    "D2",
    "D3",
    "G1",
)

WATCHES: tuple[Watch, ...] = (
    # allnosun.com station boards: data collected from the same boards.
    allnosun("S수인분당선", "suinbundang/MTRKRK1K240", "수인분당선 영통", True),
    allnosun("S경의중앙선", "gyeongui/MTRKRK4K311", "경의중앙선 효창공원앞", True),
    allnosun("S경춘선", "gyeongchun/MTRKRK2P128", "경춘선 평내호평", True),
    allnosun("S서해선", "seohae/MTRSWWSS17", "서해선 소새울", True),
    allnosun("SGTX-A", "gtxa/MTRGXA9006", "GTX-A 서울역", True),
    allnosun("S인천1", "incheonine1/MTRICI1123", "인천1호선 간석오거리", True),
    allnosun("S인천2", "incheonine2/MTRICI2214", "인천2호선 서부여성회관", True),
    allnosun("S김포", "gimpogold/MTRGMG1G105", "김포골드라인 걸포북변", True),
    allnosun("S의정부", "uijeongbu/MTRULU10118", "의정부경전철 동오", True),
    allnosun("S용인", "everline/MTREVE1Y116", "에버라인 삼가", True),
    allnosun("S자기부상", "incheonmaglev/MTRIAM10104", "자기부상 파라다이스시티", True),
    allnosun("B1", "busanline1/MTRBS1115", "부산 1호선 부산진", True),
    allnosun("B2", "busanline2/MTRBS2222", "부산 2호선 동의대", True),
    allnosun("B3", "busanline3/MTRBS3309", "부산 3호선 미남", True),
    allnosun("B4", "busanline4/MTRBS4408", "부산 4호선 금사", True),
    allnosun("D대경선", "daegyeong/MTRKRK7014", "대경선 왜관", True),
    allnosun("J1", "daejeonline1/MTRDJ10012", "대전 1호선 정부청사", True),
    # Operator station tables.
    Watch("S공항철도", ("S공항철도",), "arex", "070", True, "공항철도 검암(운영사)"),
    Watch("S신림선", ("S신림선",), "sillim", "4", True, "신림선 보라매(운영사)"),
    # Dataset page of the operator's file, with its effective date.
    Watch(
        "SEOUL",
        tuple(seoulmetro.LINES),
        "seoulmetro",
        "15098251",
        True,
        "서울교통공사 1~8호선 열차운행시각표",
    ),
    # Weekday and holiday pages of one station, with their effective date.
    Watch("S9", ("S9",), "metro9", "4115", True, "9호선 여의도 평일·휴일(운영사)"),
    # The operator site refuses GitHub's servers (403). The board signals a change and
    # --refresh collects the operator tables from a computer that can open the site.
    Watch(
        "B부산김해",
        ("B부산김해",),
        "allnosun",
        "bgl/MTRBGB10111",
        False,
        "부산김해경전철 지내",
        "bglrt",
    ),
    # Operator PDF in a notice attachment, not collected automatically.
    allnosun("S신분당선", "shinbundang/MTRDXD14312", "신분당선 정자", False),
    # Operator xlsx of the 열차시간표 board (korail.py), downloaded by hand. The board also
    # announces new tables of the other 코레일 lines, before their station boards change.
    Watch(
        "KORAIL",
        ("B동해선",),
        "korail",
        "전동열차",
        False,
        "코레일 전동열차 시각표 게시판",
    ),
    # Operator station tables (yangsan.py), collected by hand.
    Watch(
        "B양산선", ("B양산선",), "yangsan", "104-down", False, "양산선 양산시청(운영사)"
    ),
    # KRIC file downloaded by hand; the boards only signal a possible change.
    allnosun("S경강선", "gyeonggang/MTRKRK5k415", "경강선 곤지암", False),
    allnosun("S우이신설선", "uisinseol/MTRUIUIS116", "우이신설선 삼양사거리", False),
    allnosun("D1", "daeguline1/MTRDG10133", "대구 1호선 칠성시장", False),
    allnosun("D2", "daeguline2/MTRDG20230", "대구 2호선 반월당", False),
    allnosun("D3", "daeguline3/MTRDG3327", "대구 3호선 달성공원", False),
    allnosun("G1", "gwangjuline1/MTRGJ1110", "광주 1호선 화정", False),
    Watch("KRIC", KRIC_KEYS, "kric", "900", False, "철도산업정보센터 운행정보 파일"),
)


# ---------------------------------------------------------------- fetching


def page_url(w: Watch) -> str:
    if w.kind == "allnosun":
        line, station = w.page.split("/")
        return f"https://allnosun.com/metro/{line}/station/{station}"
    if w.kind == "arex":
        return arex.URL.format(w.page)
    if w.kind == "sillim":
        return sillim.URL.format(int(w.page))
    if w.kind == "metro9":
        return metro9.URL
    if w.kind == "seoulmetro":
        return seoulmetro.PAGE
    if w.kind == "korail":
        return korail.BOARD
    if w.kind == "yangsan":
        station, direction = w.page.split("-")
        return yangsan.URL.format(station, direction)
    return KRIC_URL


def classify(error: Exception) -> Exception:
    """Unreachable for network trouble, blocks and server errors; others unchanged."""
    status = None
    if isinstance(error, requests.HTTPError) and error.response is not None:
        status = error.response.status_code
    elif isinstance(error, urllib.error.HTTPError):
        status = error.code
    if status is not None:
        if status in (403, 408, 429) or status >= 500:
            return Unreachable(f"HTTP {status}")
        return Structure(f"HTTP {status}")
    network = (
        requests.RequestException,
        urllib.error.URLError,
        ConnectionError,
        TimeoutError,
        ssl.SSLError,
    )
    if isinstance(error, network):
        return Unreachable(f"{type(error).__name__}: {error}"[:300])
    return error


def download(w: Watch) -> bytes:
    """The watched page. Raises Unreachable or Structure."""
    url = page_url(w)
    try:
        if w.kind == "sillim":
            return sillim.download(int(w.page))
        if w.kind == "metro9":
            return download_metro9(int(w.page))
        plain = w.kind in ("allnosun", "kric")
        headers = None if plain else {"User-Agent": "Mozilla/5.0"}
        response = requests.get(url, headers=headers, timeout=40)
        response.raise_for_status()
        return response.content
    except Structure:
        raise
    except Exception as error:
        raise classify(error) from error


def download_metro9(code: int) -> bytes:
    """Weekday page served by default, then the holiday page on the date it gives."""
    weekday = metro9.request(code)
    try:
        date = metro9.holiday_date(weekday, f"metro9 {code}")
    except (ValueError, UnicodeDecodeError) as error:
        raise Structure(str(error)[:300]) from error
    time.sleep(GAP)
    return metro9_pages(weekday, metro9.request(code, "HD", date))


def metro9_pages(weekday: bytes, holiday: bytes) -> bytes:
    """The two watched pages of a metro9 station as one body."""
    pages = {"DT": weekday.decode("utf-8"), "HD": holiday.decode("utf-8")}
    return json.dumps(pages, ensure_ascii=False).encode("utf-8")


# ------------------------------------------------------------- page content


def dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def station_name(w: Watch) -> str:
    if w.kind == "arex":
        return arex.stations()[arex.CODES.index(w.page)]
    return sillim.stations()[int(w.page) - 1]


def content(w: Watch, body: bytes) -> str:
    """Timetable content of a watched page as canonical JSON. Raises Structure."""
    try:
        if w.kind == "allnosun":
            groups = fetch_boards.groups(BeautifulSoup(body, "html.parser"))
            if not any(directions for _, directions in groups):
                raise Structure("no timetable on the page")
            return dumps(groups)
        if w.kind in ("arex", "sillim"):
            module = arex if w.kind == "arex" else sillim
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / f"{w.page}.html"
                path.write_bytes(body)
                board = module.parse_page(path, station_name(w))
            return dumps(sorted([list(k), v] for k, v in board.items()))
        if w.kind == "metro9":
            return metro9_content(body.decode("utf-8"), w.page)
        if w.kind == "seoulmetro":
            date, detail = seoulmetro.edition(body.decode("utf-8"))
            return dumps({"effective": date, "file": detail})
        if w.kind == "korail":
            return dumps(korail.posts(body, w.page))
        if w.kind == "yangsan":
            station, direction = w.page.split("-")
            return dumps(yangsan.board(body, int(station), direction))
        return kric_content(body)
    except Structure:
        raise
    except Exception as error:
        raise Structure(f"{type(error).__name__}: {error}"[:300]) from error


def metro9_content(text: str, code: str) -> str:
    """Effective date and table of the weekday and holiday pages, read as collected."""
    pages = json.loads(text)
    out = {}
    for tab in metro9.FOLDERS:
        where = f"metro9 {tab} {code}"
        date, table = metro9.read_page(pages[tab], where, int(code), tab)
        rows = [[[d.minute, d.express, d.dest] for d in column] for column in table]
        out[tab] = {"effective": date, "table": rows}
    return dumps(out)


def pending(w: Watch, text: str) -> str | None:
    """Effective date shown on the watched pages of a dated source, or None.

    None also when the pages disagree; the collection then fails on that.
    """
    if w.kind == "seoulmetro":
        return json.loads(text)["effective"]
    if w.kind != "metro9":
        return None
    dates = {page["effective"] for page in json.loads(text).values()}
    return dates.pop() if len(dates) == 1 else None


def kric_content(body: bytes) -> str:
    """Edition and modification date of the KRIC train file (not the download count)."""
    text = BeautifulSoup(body, "html.parser").get_text(" ")
    text = re.sub(r"\s+", " ", text)
    edition = re.search(r"전체_도시철도운행정보_(\d{8})", text)
    modified = re.search(r"수정일 (\d{4}-\d{2}-\d{2})", text)
    if edition is None or modified is None:
        raise Structure("KRIC: edition or modification date missing")
    return dumps({"edition": edition[1], "modified": modified[1]})


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- refreshing


def collect_allnosun(w: Watch, folder: Path) -> None:
    fetch_boards.fetch(folder, [w.page.split("/")[0]])


def collect_arex(_w: Watch, folder: Path) -> None:
    arex.fetch(folder)


def collect_sillim(_w: Watch, folder: Path) -> None:
    sillim.fetch(folder)


def collect_metro9(_w: Watch, folder: Path) -> None:
    metro9.fetch(folder)


def collect_bglrt(_w: Watch, folder: Path) -> None:
    bglrt.fetch(folder)


def collect_seoulmetro(_w: Watch, folder: Path) -> None:
    date = seoulmetro.fetch(folder / "seoulmetro.csv")
    (folder / "effective.txt").write_text(date, encoding="utf-8")


Patterns = dict[tuple[bool, str, str], int]  # one line's block of express.gz

COLLECT: dict[str, Callable[[Watch, Path], None]] = {
    "allnosun": collect_allnosun,
    "arex": collect_arex,
    "sillim": collect_sillim,
    "bglrt": collect_bglrt,
    "metro9": collect_metro9,
    "seoulmetro": collect_seoulmetro,
}


def dated(w: Watch, folder: Path) -> str | None:
    """Effective date of the collected table, or None when the source gives none."""
    if w.source == "metro9":
        return metro9.edition(folder)
    if w.source == "seoulmetro":
        return (folder / "effective.txt").read_text(encoding="utf-8")
    return None


def convert(w: Watch, folder: Path, out: Path) -> dict[str, Patterns]:
    """Write trains/<KEY>.tsv.gz under out, with the original-versus-output checks.

    Returns the express blocks that come from the source itself.
    """
    blocks: dict[str, Patterns] = {}
    if w.source == "allnosun":
        station_boards.convert(folder, w.page.split("/")[0], True, assets=out)
    elif w.source == "arex":
        station_boards.convert(folder, "arex", True, arex.source, assets=out)
        station_boards.estimate_terminals(w.name, arex.TERMINAL_SEC, assets=out)
    elif w.source == "sillim":
        station_boards.convert(folder, "sillim", True, sillim.source, assets=out)
        station_boards.estimate_terminals(w.name, sillim.TERMINAL_SEC, assets=out)
    elif w.source == "bglrt":
        station_boards.convert(folder, "bglrt", True, bglrt.source, assets=out)
    elif w.source == "metro9":
        station_boards.convert(folder, "metro9", True, metro9.source, assets=out)
    elif w.source == "seoulmetro":
        for key in w.keys:
            trains = seoulmetro.read(folder / "seoulmetro.csv", key)
            seoulmetro.write(key, seoulmetro.table(trains), out / "trains")
            line = dict(express.OPERATOR).get(key)
            if line is not None:
                blocks[line] = express.operator_trains(trains, line)
    else:
        raise ValueError(f"{w.name}: no converter")
    return blocks


def runs(data: bytes) -> Counter[int]:
    """Runs per day type of a boarding table; raises ValueError on a malformed row."""
    count: Counter[int] = Counter()
    rows = gzip.decompress(data).decode("utf-8").splitlines()
    if not rows:
        raise ValueError("empty timetable")
    for n, row in enumerate(rows, 1):
        fields = row.split("\t")
        if len(fields) not in (5, 6):
            raise ValueError(f"row {n}: {len(fields)} fields")
        mask, kind, dest, names, minutes = fields[:5]
        stops, times = names.split(","), [int(m) for m in minutes.split(",")]
        if not mask.isdigit() or not 1 <= int(mask) <= 7 or kind not in "01":
            raise ValueError(f"row {n}: day {mask} or class {kind}")
        if not dest or len(stops) != len(times) or len(stops) < 2:
            raise ValueError(f"row {n}: stops and minutes")
        known = [t for t in times if t != -1]
        if not known or min(times) < -1 or known != sorted(known):
            raise ValueError(f"row {n}: minutes out of order")
        if len(fields) == 6:
            extra = fields[5]
            if extra.startswith("~"):
                if not extra[1:].isdigit():
                    raise ValueError(f"row {n}: terminal seconds {extra}")
            elif len(extra.split(",")) != len(stops):
                raise ValueError(f"row {n}: arrivals")
        for day in DAYS:
            count[day] += bool(int(mask) & day)
    return count


def compare(old: Counter[int], new: Counter[int]) -> str | None:
    """Why the new table is held back, or None. Large changes need a person."""
    for day, label in DAYS.items():
        if not new[day]:
            return f"{label} 운행 없음"
        if old[day] and abs(new[day] - old[day]) > MAX_CHANGE * old[day]:
            return f"{label} 운행 {old[day]} → {new[day]} (변화 {MAX_CHANGE:.0%} 초과)"
    return None


@dataclass
class Result:
    changed: list[str] = field(default_factory=list)  # replaced timetable keys
    overlays: dict[str, Patterns] = field(default_factory=dict)
    reports: dict[str, list[str]] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)

    def report(self, title: str, text: str) -> None:
        self.reports.setdefault(title, []).append(text)
        self.log.append(f"[{title}] {text}")


def ymd(day: datetime.date) -> str:
    return day.strftime("%Y%m%d")


def refresh(
    w: Watch,
    result: Result,
    hops: dict[str, express.Hops],
    today: datetime.date,
    published: str | None = None,
) -> str | None:
    """Collect, convert and check the lines of a watch, then replace their files.

    Raises on failure, before any file is replaced.

    Returns the effective date of a dated source. published is the date of the
    data in use; Held is raised for a date after today.
    """
    overlay = dict(express.OVERLAY).get(w.name)
    with tempfile.TemporaryDirectory() as tmp:
        folder, out = Path(tmp) / "source", Path(tmp) / "out"
        (out / "trains").mkdir(parents=True)
        try:
            COLLECT[w.source](w, folder)
        except Exception as error:
            raise classify(error) from error
        effective = dated(w, folder)
        if effective is not None:
            if effective > ymd(today):
                raise Held(effective)
            if published and effective < published:
                raise ValueError(f"적용일 {effective}: 반영된 {published}보다 이전")
        blocks = convert(w, folder, out)
        if overlay is not None:
            patterns = express.station_patterns(w.name, hops[overlay], out)
            if patterns is None:
                raise ValueError("express overlay: unexpected arrival columns")
            blocks[overlay] = patterns
        ready: list[tuple[str, bytes, str]] = []
        for key in w.keys:
            if effective is not None and effective < NEWER.get(key, ""):
                result.log.append(f"{key}: {NEWER[key]} 판을 그대로 둠")
                continue
            new = (out / "trains" / f"{key}.tsv.gz").read_bytes()
            target = ROOT / "trains" / f"{key}.tsv.gz"
            old = target.read_bytes() if target.exists() else b""
            before, after = runs(old) if old else Counter(), runs(new)
            held = compare(before, after)
            if held:
                raise ValueError(f"검토 필요: {key} {held}")
            if new == old:
                result.log.append(f"{key}: 다시 받았으나 시간표 내용은 같음")
                continue
            counts = ", ".join(f"{DAYS[d]} {before[d]}→{after[d]}" for d in DAYS)
            ready.append((key, new, counts))
        for key, new, counts in ready:
            (ROOT / "trains" / f"{key}.tsv.gz").write_bytes(new)
            result.changed.append(key)
            when = f", 적용일 {effective}" if effective else ""
            result.log.append(f"{key}: 갱신 ({counts}{when})")
        result.overlays.update(blocks)
    return effective


# ------------------------------------------------------------------- running


def load_state(path: Path) -> dict[str, dict]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_state(path: Path, state: dict[str, dict]) -> bool:
    text = json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return True


def failed(
    w: Watch, st: dict, result: Result, error: Exception, counter: str = "fails"
) -> None:
    """A failed fetch, not a change. Reported once when it reaches the limit.

    counter "fails" counts the watched page, "refresh_fails" the full collection.
    """
    st[counter] = st.get(counter, 0) + 1
    what = "확인" if counter == "fails" else "다시 받기"
    result.log.append(f"{w.name}: {what} 실패 {st[counter]}회 연속 - {error}")
    if st[counter] == UNREACHABLE_REPORT:
        where = f"{w.name} ({w.label}, {page_url(w)})"
        result.report(
            TITLE_UNREACHABLE, f"{where}: {what} {st[counter]}회 연속 실패 - {error}"
        )


def hold(w: Watch, st: dict, result: Result, h: str, effective: str) -> None:
    """Keep the data until the effective date. Not a failure: no report."""
    if (st.get("held"), st.get("held_until")) == (h, effective):
        result.log.append(f"{w.name}: 보류 중 (적용일 {effective})")
    else:
        result.log.append(f"{w.name}: 새 시간표 보류, 적용일 {effective}에 반영")
    st["held"], st["held_until"] = h, effective
    st.pop("refresh_fails", None)


def unhold(st: dict) -> None:
    st.pop("held", None)
    st.pop("held_until", None)


def check(
    w: Watch,
    st: dict,
    result: Result,
    hops: dict[str, express.Hops],
    today: datetime.date,
    force: bool = False,
) -> None:
    where = f"{w.name} ({w.label}, {page_url(w)})"
    try:
        text = content(w, download(w))
        h = digest(text)
    except Unreachable as error:
        failed(w, st, result, error)
        return
    except Structure as error:
        st["fails"] = 0
        result.log.append(f"{w.name}: 구조 변경 - {error}")
        if st.get("error") != str(error):
            st["error"] = str(error)
            result.report(TITLE_STRUCTURE, f"{where}: {error}")
        return
    if st.get("fails", 0) >= UNREACHABLE_REPORT:
        result.log.append(f"{w.name}: 접속 복구")
    st["fails"] = 0
    st.pop("error", None)
    if "hash" not in st and not force:
        st["hash"] = h
        result.log.append(f"{w.name}: 기준 기록")
        return
    if h == st.get("hash") and not force:
        st.pop("refresh_fails", None)
        unhold(st)
        return
    if not w.auto and not force:
        st["hash"] = h
        keys = ", ".join(w.keys)
        result.report(
            TITLE_REVIEW,
            f"{where}: 바뀜. 대상 {keys}, 자동 갱신 안 함",
        )
        return
    if h == st.get("rejected") and not force:
        result.log.append(f"{w.name}: 이전에 갱신이 실패한 내용 그대로, 다시 받지 않음")
        return
    # Never applied before its date, not even on --refresh.
    effective = pending(w, text)
    if effective is not None and effective > ymd(today):
        hold(w, st, result, h, effective)
        return
    held = st.get("held_until", "")
    if h == st.get("held") and held > ymd(today) and not force:
        hold(w, st, result, h, held)
        return
    try:
        applied = refresh(w, result, hops, today, st.get("effective"))
    except Held as error:
        hold(w, st, result, h, error.effective)
        return
    except Unreachable as error:
        failed(w, st, result, error, "refresh_fails")
        return
    except REFRESH_ERRORS as error:
        unhold(st)
        st["rejected"] = h
        frame = traceback.extract_tb(error.__traceback__)[-1]
        at = f"{Path(frame.filename).name}:{frame.lineno}"
        message = f"{type(error).__name__} ({at}): {error}"[:500]
        result.report(TITLE_FAILED, f"{where}: 데이터는 그대로 두었다. {message}")
        return
    st["hash"] = h
    st.pop("rejected", None)
    st.pop("refresh_fails", None)
    unhold(st)
    if applied is not None:
        st["effective"] = applied


def finish(result: Result, today: datetime.date) -> int | None:
    """Rebuild express.gz blocks and the manifest after replaced timetables."""
    if not result.changed:
        return None
    lines = {
        line: patterns
        for key, line in (*express.OVERLAY, *express.OPERATOR)
        if key in result.changed and (patterns := result.overlays.get(line))
    }
    if lines:
        express.replace_lines(ROOT / "express.gz", lines)
    version = pack.build(ROOT, today)
    problems = pack.check(ROOT)
    if problems:
        raise ValueError(f"manifest: {problems}")
    return version


def write_reports(folder: Path, result: Result, version: int | None) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for n, (title, items) in enumerate(sorted(result.reports.items()), 1):
        body = "\n".join(f"- {item}" for item in items)
        (folder / f"issue-{n}.md").write_text(f"{title}\n{body}\n", encoding="utf-8")
    if version is not None:
        message = f"시간표 {version}: {', '.join(result.changed)} 갱신"
        (folder / "commit.txt").write_text(message + "\n", encoding="utf-8")


def run(
    names: list[str] | None,
    force: bool,
    report_dir: Path | None,
    today: datetime.date,
    state_path: Path = STATE,
) -> int:
    state = load_state(state_path)
    hops = express.load_hops()
    result = Result()
    chosen = [w for w in WATCHES if not names or w.name in names]
    if names and len(chosen) != len(set(names)):
        raise SystemExit(f"unknown watch in {names}")
    last = 0.0
    for w in chosen:
        time.sleep(max(0.0, last + GAP - time.monotonic()))
        last = time.monotonic()
        check(w, state.setdefault(w.name, {}), result, hops, today, force)
        last = time.monotonic()
    version = finish(result, today)
    save_state(state_path, state)
    for line in result.log:
        print(line)
    if version is not None:
        print(f"판 번호 {version}")
    if report_dir is not None:
        write_reports(report_dir, result, version)
    return 2 if result.reports else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the timetable sources.")
    parser.add_argument("names", nargs="*", help="watch names (default: all)")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="collect the named lines again even without a change (needs names)",
    )
    parser.add_argument("--report-dir", type=Path, help="issue-*.md and commit.txt")
    args = parser.parse_args()
    if args.refresh and not args.names:
        parser.error("--refresh needs the names of the lines")
    for name in args.names if args.refresh else ():
        w = next((w for w in WATCHES if w.name == name), None)
        if w is None or w.source not in COLLECT:
            parser.error(f"{name}: no collector")
    today = datetime.datetime.now(pack.KST).date()
    return run(args.names, args.refresh, args.report_dir, today)


if __name__ == "__main__":
    raise SystemExit(main())
