"""Korea subway train timetable generator.

Source: source/times.csv (UTF-8, header) or fallback source/900.xlsx (first sheet), KRIC.
Output: source/kric-trains/<LINEKEY>.tsv.gz (UTF-8, no header, gzip). Every line of the
source is written there; copy only the lines that use KRIC into trains/.

Row (TAB): daymask  express  destination  names(csv)  minutes(csv, -1 missing, 1440+ after midnight)
          [arrivals(csv, same format, aligned to minutes; omitted when the source has no arrival times)]

Arrival sources: packed KRIC rows (col 8, matched to stations by code) and
unpacked Korail rows (one station per row, col 8 arrival / col 9 departure).
The APK build unpacks *.tsv.gz to *.tsv; the app reads the plain .tsv at runtime.

Several lines have since been replaced from newer sources by other tools (1~8호선: seoulmetro.py), so name
the ones to write:
    python tools/timetable.py --only D3 G1
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import itertools
import re
from collections import Counter, defaultdict, deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SRC_CSV = ROOT / "source" / "times.csv"
SRC_XLSX = ROOT / "source" / "900.xlsx"
NETWORK = ROOT / "tools" / "network.tsv"
OUT = ROOT / "source" / "kric-trains"

LINE_EXACT = {
    "경인선": "S1",
    "경부선": "S1",
    "경원선": "S1",
    "장항선": "S1",
    "안산과천선": "S4",
    "과천선": "S4",
    "안산선": "S4",
    "일산선": "S3",
    "서해선": "S서해선",
    "경춘선": "S경춘선",
    "경강선": "S경강선",
    "동해선": "B동해선",
    "인천국제공항선": "S공항철도",
}
LINE_CONTAINS = (
    ("우이신설", "S우이신설선"),
    ("신림", "S신림선"),
    ("김포골드", "S김포"),
    ("에버라인", "S용인"),
    ("용인", "S용인"),
    ("의정부", "S의정부"),
    ("부산김해", "B부산김해"),
    ("공항", "S공항철도"),
    ("신분당", "S신분당선"),
    ("수인", "S수인분당선"),
    ("분당", "S수인분당선"),
    ("경의", "S경의중앙선"),
    ("중앙선", "S경의중앙선"),
    ("대경", "D대경선"),
)
REGION = (
    ("서울", "S"),
    ("수도권", "S"),
    ("부산", "B"),
    ("대구", "D"),
    ("대전", "J"),
    ("광주", "G"),
)
# network.tsv region name → prefix
REGION_WORDS = (
    ("수도권", "S"),
    ("서울", "S"),
    ("인천", "S"),
    ("경기", "S"),
    ("부산", "B"),
    ("울산", "B"),
    ("경남", "B"),
    ("대구", "D"),
    ("경북", "D"),
    ("대전", "J"),
    ("광주", "G"),
)

ALIAS = {"총신대입구": "이수", "신판교": "판교", "서울": "서울역", "신길온천": "능길"}
# Operator spelling → network.tsv station key, per line.
KEY_ALIAS = {
    ("B2", "국제금융.부산은행"): "국제금융센터·부산은행",
    ("B2", "경성대.부경대"): "경성대·부경대",
    ("G1", "학동증심사"): "학동증심사입구",
    ("G1", "금남4가"): "금남로4가",
    ("G1", "금남5가"): "금남로5가",
    ("G1", "양동"): "양동시장",
    ("G1", "컨벤션"): "김대중컨벤션센터",
}
# Lines listed a second time. 온수~석남 is also part of the through trains of 서울 도시철도 7호선, and every
# 1호선 train is in 경인선 or 경부선 (K and S numbers); the Seoul Metro copy differs by a minute or a destination.
SKIP_LINES = {"수도권 도시철도 7호선", "서울 도시철도 1호선"}
# The direction columns name the line's ends even for trains that stop short (소태행 written as 녹동), and in
# a few trains they are swapped for some of the rows. One train is all its rows, going to its last station.
ONE_DIRECTION = {"G1"}
# Every train is listed by both operators (서울 도시철도 3호선 + 일산선).
TWIN_LISTED = {"S3"}
# Same name, different station within one region.
HOMONYM = {
    ("S5", "양평"): "양평(5호선)",
    ("S경의중앙선", "신촌"): "신촌(경의중앙선)",
}

PAREN = re.compile(r"[(（\[].*?[)）\]]|[(（\[].*$")
SPACE = re.compile(r"\s+")
TIME = re.compile(r"(\d{1,2}):(\d{2})")
# Packed one-row-per-train cells: "001-05:00+002-05:01", "3125-5:32:00,3126-5:33:30",
# "001-05:00/002-05:01", "001+06:00+002+06:45".
PACKED = re.compile(r"^\s*[0-9A-Za-z]+[-+]\d{1,2}:\d{2}")
PACKED_TIME = re.compile(
    r"(?<![0-9A-Za-z:])([0-9A-Za-z]+)[-+](\d{1,2}:\d{2}(?::\d{2})?)"
)
PACKED_SPLIT = re.compile(r"\s*[+,/]\s*(?=[0-9A-Za-z]+-)")
DIGIT_LINE = re.compile(r"(\d)호선")

MAX_HOP = 180  # max minutes between consecutive timed stops
MAX_JOIN = 60  # max wait when joining segments of one train
NIGHT = 180  # first time before 03:00 belongs to the previous service day
LOOP_STOPS = 20  # a circular lap has at least this many stops
LOOP_DWELL = 2  # max minutes at the lap boundary before the next lap leaves


@dataclass
class Seg:
    express: int
    dest: str
    names: list[str]
    mins: list[int | None]
    arrs: list[int | None]


STATIONS: dict[str, set[str]] = {}
DROPPED: Counter[str] = Counter()


def text(v: Any) -> str:
    return "" if v is None else str(v).strip()


def line_key(line: str) -> str | None:
    t = SPACE.sub("", line)
    if t in LINE_EXACT:
        return LINE_EXACT[t]
    for word, key in LINE_CONTAINS:
        if word in t:
            return key
    m = DIGIT_LINE.search(t)
    if m:
        if "인천" in t:
            return "S인천" + m.group(1)
        for word, prefix in REGION:
            if t.startswith(word):
                return prefix + m.group(1)
    return None


def day_mask(s: str) -> int:
    if "명절" in s:
        return 0
    m = 0
    if "평일" in s:
        m |= 1
    if "토" in s or "주말" in s:
        m |= 2
    if "휴일" in s or "일요일" in s or "주말" in s:
        m |= 4
    return m


def norm(name: str, key: str) -> str:
    n = SPACE.sub("", PAREN.sub("", name)).replace(",", "")
    if len(n) > 1 and n.endswith("역") and n != "서울역":
        n = n[:-1]
    n = ALIAS.get(n, n)
    n = KEY_ALIAS.get((key, n), n)
    return HOMONYM.get((key, n), n)


NUMBERED = re.compile(r"(인천)?(\d+)호선$")


def network_key(prefix: str, line: str) -> str | None:
    """Timetable key of a network.tsv line; same rule as the app's timetableKey()."""
    n = SPACE.sub("", PAREN.sub("", line)).replace("·", "")
    m = NUMBERED.search(n)
    if m:
        return prefix + (m.group(1) or "") + m.group(2)
    keys = {*LINE_EXACT.values(), *(k for _, k in LINE_CONTAINS)}
    fit = [
        k
        for k in keys
        if k.startswith(prefix) and not k[1:2].isdigit() and n.startswith(k[1:])
    ]
    return max(fit, key=len) if fit else None


def network_stations() -> dict[str, set[str]]:
    """Station names of network.tsv per timetable key and per region prefix (S/B/D/J/G)."""
    out: dict[str, set[str]] = defaultdict(set)
    with NETWORK.open(encoding="utf-8") as f:
        for row in f:
            cols = row.rstrip("\n").split("\t")
            if len(cols) < 5:
                continue
            prefix = next((p for word, p in REGION_WORDS if word in cols[0]), None)
            if prefix is None:
                continue
            out[prefix].add(plain(cols[4]))
            key = network_key(prefix, cols[1])
            if key:
                out[key].add(plain(cols[4]))
    return out


def plain(name: str) -> str:
    """Same comparison key as the app's normalizeStation()."""
    n = SPACE.sub("", PAREN.sub("", name))
    if len(n) > 1 and n.endswith("역") and n != "서울역":
        n = n[:-1]
    return {"총신대입구": "이수", "신판교": "판교"}.get(n, n)


def known(name: str, key: str) -> bool:
    """False for depots and signal points (기지, 마전, 시흥연결선): not a station of this line in network.tsv."""
    return plain(name) in (STATIONS.get(key) or STATIONS[key[0]])


def minutes(v: Any) -> int | None:
    if v is None or v == "":
        return None
    if isinstance(v, (dt.datetime, dt.time)):
        return v.hour * 60 + v.minute
    if isinstance(v, dt.timedelta):
        return int(v.total_seconds()) // 60
    if isinstance(v, (int, float)):  # Excel day fraction
        return round(float(v) * 86400) // 60
    m = TIME.search(str(v))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def pick(arr: Sequence[Any], dep: Sequence[Any]) -> list[int | None]:
    """Departure (else arrival) per stop; 00:00 is a placeholder unless the train runs near midnight."""
    raw: list[int | None] = []
    zero: list[bool] = []
    for a, d in zip(arr, dep):
        x, y = minutes(a), minutes(d)
        z = x == 0 or y == 0
        x = None if x == 0 else x
        y = None if y == 0 else y
        v = y if y is not None else x
        raw.append(v)
        zero.append(z and v is None)
    n = len(raw)
    for i in range(n):
        if not zero[i]:
            continue
        nb = next(
            (raw[j] for j in (i - 1, i + 1) if 0 <= j < n and raw[j] is not None), None
        )
        if nb is not None and near_midnight(nb):
            raw[i] = 0
    return raw


def unwrap(raw: Sequence[int | None]) -> list[int | None]:
    out: list[int | None] = []
    off: int | None = None
    prev: int | None = None
    for m in raw:
        if m is None:
            out.append(None)
            continue
        if off is None:
            off = 1440 if m < NIGHT else 0
        m += off
        if prev is not None and m < prev - 720:
            off += 1440
            m += 1440
        out.append(m)
        prev = m
    return out


def near_midnight(m: int) -> bool:
    return m % 1440 >= 1380 or m % 1440 <= 60


def align(arr: Sequence[Any], deps: Sequence[int | None]) -> list[int | None]:
    """Arrival minutes on the same unwrapped day axis as deps (arrival <= departure at a stop)."""
    out: list[int | None] = []
    prev: int | None = None
    for a, d in zip(arr, deps):
        x = minutes(a)
        ref = d if d is not None else prev
        if x is None or (x == 0 and (ref is None or not near_midnight(ref))):
            out.append(None)
        elif ref is None:
            out.append(x + (1440 if x < NIGHT else 0))
        else:
            x += round((ref - x) / 1440) * 1440
            if d is not None and x > d:
                x -= 1440
            out.append(x if d is None or d - x <= MAX_HOP else None)
        if out[-1] is not None:
            prev = out[-1]
        if d is not None:
            prev = d
    return out


def timed(mins: Sequence[int | None]) -> list[int]:
    return [m for m in mins if m is not None]


def valid(s: Seg) -> bool:
    t = timed(s.mins)
    if len(s.names) < 2 or len(t) < 2:
        return False
    # Some packed rows have scrambled station codes. Departures alone still
    # increase, but arrival at the next station precedes the previous departure.
    prev = None
    for dep, arr in zip(s.mins, s.arrs):
        if arr is not None and prev is not None and arr < prev:
            return False
        if dep is not None:
            prev = dep
    return all(0 <= b - a <= MAX_HOP for a, b in itertools.pairwise(t))


def build(
    names: list[str],
    arr: Sequence[Any],
    dep: Sequence[Any],
    key: str,
    express: int,
    dest: str,
) -> Seg:
    ns: list[str] = []
    ms: list[int | None] = []
    ar: list[int | None] = []
    deps = unwrap(pick(arr, dep))
    for name, m, a in zip((norm(n, key) for n in names), deps, align(arr, deps)):
        if not known(name, key):
            DROPPED[f"{key} {name}"] += 1
            continue
        if ns and ns[-1] == name:  # repeated stop row: later departure, earlier arrival
            if m is not None:
                ms[-1] = m
            if ar[-1] is None:
                ar[-1] = a
            continue
        ns.append(name)
        ms.append(m)
        ar.append(a)
    return Seg(express, norm(dest, key), ns, ms, ar)


def packed(v: Any) -> list[tuple[str, str]]:
    """Station cell: code-name items separated by '+', ',' or '/'."""
    out: list[tuple[str, str]] = []
    for part in PACKED_SPLIT.split(text(v)):
        code, sep, rest = part.partition("-")
        if sep:
            out.append((code.strip(), rest.strip()))
    return out


def by_code(v: Any) -> dict[str, deque[str]]:
    """Time cell: code-time or code+time items; empty cell gives no times (none invented)."""
    d: dict[str, deque[str]] = defaultdict(deque)
    for code, t in PACKED_TIME.findall(text(v)):
        d[code].append(t)
    return d


def opposite_names() -> dict[tuple[str, str, str], list[str]]:
    """(line, origin, destination) → station names taken from the complete list of the opposite direction."""
    out: dict[tuple[str, str, str], list[str]] = {}
    for r in read_rows():
        k = (text(r[2]), text(r[4]), text(r[3]))
        if k in out:
            continue
        st = packed(r[7])
        if len(st) > 1 and [c for c, _ in st] == [
            f"{i:03d}" for i in range(1, len(st) + 1)
        ]:
            out[k] = [n for _, n in reversed(st)]
    return out


def fill_names(
    st: list[tuple[str, str]], codes: set[str], full: list[str] | None
) -> list[tuple[str, str]]:
    """Stations the name list leaves out although the train has times for their codes (대구 3호선 청라언덕~수성시장).

    Their names come from the opposite direction, only when that list agrees on every station that is named here.
    """
    if full is None or not codes - {c for c, _ in st}:
        return st
    whole = {f"{i:03d}": n for i, n in enumerate(full, 1)}
    if not codes <= whole.keys() or any(whole.get(c) != n for c, n in st):
        return st
    return sorted(whole.items())


def take(d: dict[str, deque[str]], code: str) -> str | None:
    q = d.get(code)
    return q.popleft() if q else None


def read_rows() -> Iterator[Sequence[Any]]:
    if SRC_CSV.exists():
        with SRC_CSV.open(encoding="utf-8-sig", newline="") as f:
            r = csv.reader(f)
            next(r, None)
            for row in r:
                if len(row) >= 10:
                    yield row
        return
    from openpyxl import load_workbook

    wb = load_workbook(SRC_XLSX, read_only=True, data_only=True)
    try:
        for row in wb.worksheets[0].iter_rows(min_row=2, max_col=10, values_only=True):
            if len(row) >= 10:
                yield row
    finally:
        wb.close()


GroupKey = tuple[str, int, str]  # train, daymask, linekey


def collect(stats: Counter[str], unknown: Counter[str]) -> dict[GroupKey, list[Seg]]:
    # 휴일 covers Saturday only when this source line has no separate Saturday
    # schedule. Check before merging different operators into a single key.
    saturday_lines = {text(r[2]) for r in read_rows() if day_mask(text(r[6])) & 2}
    opposite = opposite_names()
    groups: dict[GroupKey, list[Seg]] = defaultdict(list)
    cur: tuple[str, ...] | None = None
    buf: list[Sequence[Any]] = []

    def add(rows: list[Sequence[Any]], is_packed: bool) -> None:
        r0 = rows[0]
        line = text(r0[2])
        key = line_key(line)
        mask = day_mask(text(r0[6]))
        if text(r0[6]) == "휴일" and line not in saturday_lines:
            mask |= 2
        if line in SKIP_LINES:
            stats["skip_listed_again"] += 1
            return
        if key is None:
            unknown[line] += 1
            stats["skip_line"] += 1
            return
        if mask == 0:
            stats["skip_day"] += 1
            return
        t5 = text(r0[5])
        if key == "S공항철도" and ("직통" in t5 or "특급" in t5):
            stats["skip_direct"] += 1  # AREX 직통: separate ticket, not a regular train
            return
        express = 1 if "급행" in t5 or "특급" in t5 else 0
        if is_packed:
            arr, dep = by_code(r0[8]), by_code(r0[9])
            listed = packed(r0[7])
            st = fill_names(
                listed,
                arr.keys() | dep.keys(),
                opposite.get((line, text(r0[3]), text(r0[4]))),
            )
            stats["filled_names"] += len(st) > len(listed)
            names = [n for _, n in st]
            a = [take(arr, c) for c, _ in st]
            d = [take(dep, c) for c, _ in st]
        else:
            names = [text(r[7]) for r in rows]
            a = [r[8] for r in rows]
            d = [r[9] for r in rows]
        groups[(text(r0[0]), mask, key)].append(
            build(names, a, d, key, express, text(r0[4]))
        )
        stats["segments"] += 1

    for row in read_rows():
        stats["source_rows"] += 1
        if PACKED.match(text(row[8])) or PACKED.match(text(row[9])):
            add([row], True)
            continue
        k = (text(row[0]), text(row[6]), text(row[2]), text(row[3]), text(row[4]))
        if line_key(k[2]) in ONE_DIRECTION:
            k = k[:3]
        if k != cur and buf:
            add(buf, False)
            buf = []
        cur = k
        buf.append(row)
    if buf:
        add(buf, False)
    return groups


def merge(segs: list[Seg]) -> list[Seg]:
    """Join segments of one train (e.g. 경부선 + 1호선) so riders never change at a through station."""
    segs = sorted(segs, key=lambda s: timed(s.mins)[0])
    out: list[Seg] = []
    for s in segs:
        if out:
            p = out[-1]
            pe, sb = timed(p.mins)[-1], timed(s.mins)[0]
            if set(zip(s.names, s.mins)) <= set(zip(p.names, p.mins)):
                continue  # duplicate listing
            if p.names[-1] == s.names[0] and pe <= sb <= pe + MAX_JOIN:
                j = s.mins[0] if s.mins[0] is not None else p.mins[-1]
                ja = p.arrs[-1] if p.arrs[-1] is not None else s.arrs[0]
                p.names += s.names[1:]
                p.mins = p.mins[:-1] + [j] + s.mins[1:]
                p.arrs = p.arrs[:-1] + [ja] + s.arrs[1:]
                p.dest = s.dest
                p.express |= s.express
                continue
        out.append(s)
    return out


def extend_loops(segs: list[Seg]) -> int:
    """Circular line (2호선): a lap ends where the next one starts, under another train number.

    Append the first half of the next lap so a rider crossing the boundary (왕십리 → 성수 → 건대입구)
    finds one train. Returns the number of extended laps.
    """
    starts: dict[tuple[str, str], list[tuple[int, Seg]]] = defaultdict(list)
    for s in segs:
        if s.mins[0] is not None:
            starts[(s.names[0], s.names[1])].append((s.mins[0], s))
    links: list[tuple[Seg, Seg, int]] = []
    for s in segs:
        end = s.mins[-1]
        if len(s.names) < LOOP_STOPS or s.names[0] != s.names[-1] or end is None:
            continue
        nxt = [
            (m, n)
            for m, n in starts[(s.names[0], s.names[1])]
            if n is not s and end <= m <= end + LOOP_DWELL
        ]
        if nxt:
            links.append((s, min(nxt, key=lambda c: c[0])[1], len(s.names) // 2 + 1))
    for (
        s,
        n,
        k,
    ) in (
        links
    ):  # slices stay inside the next lap's own stops even if it was extended first
        k = min(k, len(n.names))
        s.arrs = (
            s.arrs[:-1]
            + [s.arrs[-1] if s.arrs[-1] is not None else n.arrs[0]]
            + n.arrs[1:k]
        )
        s.mins = s.mins[:-1] + [n.mins[0]] + n.mins[1:k]
        s.names = s.names + n.names[1:k]
    return len(links)


Row = tuple[int, str, str, str, str]  # express, destination, names, minutes, arrivals


def drop_twins(table: dict[Row, int]) -> int:
    """One train listed twice: same stops and days, minutes equal or one apart.

    Keeps the earlier listing, except that one of them writes 24:00 as 23:59.
    """
    seen: dict[tuple[int, str, str, int], list[tuple[list[int], Row]]] = defaultdict(
        list
    )
    dropped = 0
    for row, mask in sorted(
        table.items(), key=lambda kv: [int(m) for m in kv[0][3].split(",")]
    ):
        mins = [int(m) for m in row[3].split(",")]
        kept = seen[(row[0], row[1], row[2], mask)]
        twin = next(
            (k for k in kept if all(abs(x - y) <= 1 for x, y in zip(k[0], mins))), None
        )
        if twin is None:
            kept.append((mins, row))
            continue
        dropped += 1
        if (1439, 1440) in zip(twin[0], mins):
            kept.remove(twin)
            kept.append((mins, row))
            del table[twin[1]]
        else:
            del table[row]
    return dropped


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate train timetables from the KRIC table."
    )
    parser.add_argument(
        "--only", nargs="+", metavar="LINEKEY", help="write only these lines"
    )
    only = set(parser.parse_args().only or ())
    stats: Counter[str] = Counter()
    unknown: Counter[str] = Counter()
    STATIONS.update(network_stations())
    groups = collect(stats, unknown)

    merged: dict[tuple[str, int], list[Seg]] = defaultdict(list)
    for (_, mask, key), segs in groups.items():
        good = [s for s in segs if valid(s)]
        stats["invalid"] += len(segs) - len(good)
        runs = merge(good)
        merged[(key, mask)] += runs

    tables: dict[str, dict[Row, int]] = defaultdict(dict)
    for (key, mask), segs in merged.items():
        stats["loop_links"] += extend_loops(segs)
        for s in segs:
            if not valid(s):
                stats["invalid"] += 1
                continue
            if key in ONE_DIRECTION:
                s.dest = s.names[-1]
            arrs = (
                ",".join("-1" if a is None else str(a) for a in s.arrs)
                if any(a is not None for a in s.arrs)
                else ""
            )
            stats["with_arrivals"] += bool(arrs)
            row = (
                s.express,
                s.dest,
                ",".join(s.names),
                ",".join("-1" if m is None else str(m) for m in s.mins),
                arrs,
            )
            t = tables[key]
            t[row] = t.get(row, 0) | mask

    if missing := only - tables.keys():
        parser.error(f"no trains for {', '.join(sorted(missing))}")
    OUT.mkdir(parents=True, exist_ok=True)
    total = 0
    for key in sorted(only or tables):
        t = tables[key]
        if key in TWIN_LISTED:
            stats["twins"] += drop_twins(t)
        rows = sorted(
            t.items(),
            key=lambda kv: (
                int(next(x for x in kv[0][3].split(",") if x != "-1")),
                kv[0],
            ),
        )
        body = "".join(
            f"{mask}\t{e}\t{dest}\t{names}\t{mins}"
            + (f"\t{arrs}" if arrs else "")
            + "\n"
            for (e, dest, names, mins, arrs), mask in rows
        )
        with (
            (OUT / f"{key}.tsv.gz").open("wb") as f,
            gzip.GzipFile(filename="", mode="wb", fileobj=f, mtime=0) as gz,
        ):
            gz.write(body.encode("utf-8"))
        total += len(rows)
        print(f"{key}\t{len(rows)}")

    print(
        f"lines={len(tables)} trains={total} "
        + " ".join(f"{k}={v}" for k, v in sorted(stats.items()))
    )
    for line, n in unknown.most_common():
        print(f"unknown line: {line} ({n})")
    for name, n in DROPPED.most_common(40):
        print(f"dropped stop not in network: {name[:40]} ({n})")


if __name__ == "__main__":
    main()
