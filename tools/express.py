"""Local vs express timetable generator.

Source: seoulmetro.py (operator tables) for 1호선 and 4호선. The other lines share the boarding tables;
source/times.csv or source/900.xlsx (KRIC, downloaded by hand) only gives how long their last hop takes.
Output: express.gz (UTF-8 text, gzip), read by kr.jedaero.core.Timetable.

Without the KRIC source, replace_lines() rebuilds the blocks of the lines in OVERLAY
from their boarding tables and tools/terminal_hops.tsv, keeping the other blocks.

Only lines that really run express trains in the source are written. Each line block:

    L<TAB>line                       network line name (e.g. 9호선)
    P<TAB>express(0|1)<TAB>names     stop pattern, id = order within the block, names comma separated
    T<TAB>pattern<TAB>daymask<TAB>times

daymask: 1 weekday, 2 Saturday, 4 Sunday/holiday.
times: arrival,departure per stop in seconds of the service day (after midnight > 86400);
first value absolute, the rest deltas from the previous value.
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import itertools
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import median_low
from typing import Any

import seoulmetro

ROOT = Path(__file__).resolve().parent.parent
SRC_CSV = ROOT / "source" / "times.csv"
SRC_XLSX = ROOT / "source" / "900.xlsx"
OUT = ROOT / "express.gz"
HOPS = Path(__file__).resolve().parent / "terminal_hops.tsv"

# Lines of the operator file (seoulmetro.py) that run express trains.
OPERATOR = (("S1", "1호선"), ("S4", "4호선"))

# Boarding table key -> network line whose express block is built from that table.
OVERLAY = (
    ("S9", "9호선"),
    ("S수인분당선", "수인분당선"),
    ("S경의중앙선", "경의중앙선"),
    ("S경춘선", "경춘선"),
)

# Source line (spaces removed) -> network line.
LINE_EXACT = {
    "서울도시철도9호선": "9호선",
    "서울9호선": "9호선",
    "수인분당선": "수인분당선",
    "수인선": "수인분당선",
    "분당선": "수인분당선",
    "경의중앙선": "경의중앙선",
    "경의선": "경의중앙선",
    "중앙선": "경의중앙선",
    "경춘선": "경춘선",
}
ALIAS = {
    "총신대입구": "총신대입구(이수)",
    "이수": "총신대입구(이수)",
    "신판교": "판교",
    "서울": "서울역",
    "신길온천": "능길",
}
HOMONYM = {
    ("경의중앙선", "신촌"): "신촌(경의중앙선)",
    ("경의중앙선", "양평"): "양평(경의중앙선)",
}
NOT_METRO = ("ITX", "itx", "누리로", "무궁화", "새마을", "KTX", "관광")

PAREN = re.compile(r"[(（\[].*?[)）\]]|[(（\[].*$")
SPACE = re.compile(r"\s+")
TIME = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?")
PACKED = re.compile(r"^\s*[0-9A-Za-z]+-\d{1,2}:\d{2}")

DAY = 86400
NIGHT = 3 * 3600  # first time before 03:00 belongs to the previous service day
MAX_HOP = 3 * 3600  # max seconds between consecutive stops
MAX_JOIN = 3600  # max wait when joining segments of one train

Stop = tuple[str, int, int]  # name, arrival, departure


@dataclass
class Seg:
    express: bool
    stops: list[Stop]


def text(v: Any) -> str:
    return "" if v is None else str(v).strip()


def line_of(raw: str) -> str | None:
    return LINE_EXACT.get(SPACE.sub("", raw))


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


def kind(s: str) -> bool | None:
    """True express, False local, None not a metro train."""
    if any(w in s for w in NOT_METRO):
        return None
    if "급행" in s or "특급" in s:
        return True
    if s in ("", "일반", "완행", "보통"):
        return False
    return None


def norm(name: str, line: str) -> str:
    n = SPACE.sub("", PAREN.sub("", name)).replace(",", "")
    if len(n) > 1 and n.endswith("역") and n != "서울역":
        n = n[:-1]
    n = ALIAS.get(n, n)
    return HOMONYM.get((line, n), n)


def seconds(v: Any) -> int | None:
    if v is None or v == "":
        return None
    if isinstance(v, dt.datetime):
        v = v.time()
    if isinstance(v, dt.time):
        return v.hour * 3600 + v.minute * 60 + v.second
    if isinstance(v, dt.timedelta):
        return int(v.total_seconds())
    if isinstance(v, (int, float)):  # Excel day fraction
        return round(float(v) * DAY)
    m = TIME.search(str(v))
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3) or 0)


def clean(raw: list[tuple[str, int | None, int | None]]) -> list[Stop] | None:
    """Placeholder zeros, midnight unwrap, missing first arrival / last departure, ordering checks."""
    n = len(raw)

    def near_midnight(i: int) -> bool:
        for j in (i - 1, i + 1):
            if 0 <= j < n:
                for t in raw[j][1:]:
                    if t is not None and t != 0 and (t >= DAY - 3600 or t <= 3600):
                        return True
        return False

    fixed: list[Stop] = []
    for i, (name, a, d) in enumerate(raw):
        if (a == 0 or d == 0) and not near_midnight(i):
            a = None if a == 0 else a
            d = None if d == 0 else d
        if a is None:
            a = d
        elif d is None:
            d = a
        if a is None or d is None:
            continue  # passes without a timed stop
        fixed.append((name, a, d))
    out: list[Stop] = []
    off: int | None = None
    prev: int | None = None
    for name, a, d in fixed:
        pair: list[int] = []
        for t in (a, d):
            if off is None:
                off = DAY if t < NIGHT else 0
            t += off
            if prev is not None and t < prev - DAY // 2:
                off += DAY
                t += DAY
            pair.append(t)
            prev = t
        if (
            out and out[-1][0] == name
        ):  # repeated row: keep first arrival, last departure
            out[-1] = (name, out[-1][1], pair[1])
            continue
        out.append((name, pair[0], pair[1]))
    if len(out) < 2:
        return None
    flat = [t for _, a, d in out for t in (a, d)]
    if any(not 0 <= b - a <= MAX_HOP for a, b in itertools.pairwise(flat)):
        return None
    return out


def packed(v: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for part in text(v).split("+"):
        code, sep, rest = part.partition("-")
        if sep:
            out.append((code.strip(), rest.strip()))
    return out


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


GroupKey = tuple[str, int, str]  # train, daymask, line


def collect(stats: Counter[str]) -> dict[GroupKey, list[Seg]]:
    groups: dict[GroupKey, list[Seg]] = defaultdict(list)
    cur: tuple[str, ...] | None = None
    buf: list[Sequence[Any]] = []

    def add(rows: list[Sequence[Any]], is_packed: bool) -> None:
        r0 = rows[0]
        line = line_of(text(r0[2]))
        if line is None:
            return
        mask = day_mask(text(r0[6]))
        express = kind(text(r0[5]))
        if mask == 0 or express is None:
            stats["skip_kind_or_day"] += 1
            return
        raw: list[tuple[str, int | None, int | None]] = []
        if is_packed:
            arr = dict(packed(r0[8]))
            dep = dict(packed(r0[9]))
            for code, name in packed(r0[7]):  # aligned by stop code, not position
                raw.append(
                    (norm(name, line), seconds(arr.get(code)), seconds(dep.get(code)))
                )
        else:
            raw = [(norm(text(r[7]), line), seconds(r[8]), seconds(r[9])) for r in rows]
        if line == "1호선":
            raw = [r for r in raw if r[0] not in ("마전", "시흥연")]
        stops = clean(raw)
        if stops is None:
            stats["invalid"] += 1
            return
        groups[(text(r0[0]), mask, line)].append(Seg(express, stops))
        stats["segments"] += 1

    for row in read_rows():
        stats["source_rows"] += 1
        if PACKED.match(text(row[8])) or PACKED.match(text(row[9])):
            add([row], True)
            continue
        k = (text(row[0]), text(row[6]), text(row[2]), text(row[3]), text(row[4]))
        if k != cur and buf:
            add(buf, False)
            buf = []
        cur = k
        buf.append(row)
    if buf:
        add(buf, False)
    return groups


def merge(segs: list[Seg]) -> list[Seg]:
    """Join sections of one train (e.g. 경부선 + 서울 1호선); drop duplicate listings."""
    segs = sorted(segs, key=lambda s: s.stops[0][2])
    out: list[Seg] = []
    for s in segs:
        if out:
            p = out[-1]
            if set(s.stops) <= set(p.stops):
                continue
            last, first = p.stops[-1], s.stops[0]
            if last[0] == first[0] and last[1] <= first[2] <= last[1] + MAX_JOIN:
                p.stops[-1] = (last[0], last[1], max(first[2], last[1]))
                p.stops += s.stops[1:]
                p.express |= s.express
                continue
        out.append(s)
    return out


def encode(stops: list[Stop]) -> str:
    flat = [t for _, a, d in stops for t in (a, d)]
    return ",".join([str(flat[0])] + [str(b - a) for a, b in itertools.pairwise(flat)])


def tables(
    groups: dict[GroupKey, list[Seg]], stats: Counter[str]
) -> tuple[
    dict[str, dict[tuple[bool, str, str], int]],
    dict[tuple[str, bool, str, str], list[int]],
]:
    durations: dict[tuple[str, bool, str, str], list[int]] = defaultdict(list)

    # line -> (express, names, times) -> daymask
    lines: dict[str, dict[tuple[bool, str, str], int]] = defaultdict(dict)
    for (_, mask, line), segs in groups.items():
        for s in merge(segs):
            flat = [t for _, a, d in s.stops for t in (a, d)]
            if any(not 0 <= b - a <= MAX_HOP for a, b in itertools.pairwise(flat)):
                stats["invalid"] += 1
                continue
            if len(s.stops) >= 2:
                (prev, _, depart), (end, arrive, _) = s.stops[-2:]
                if 0 < arrive - depart <= 1200:
                    durations[line, s.express, prev, end].append(arrive - depart)
            key = (s.express, ",".join(n for n, _, _ in s.stops), encode(s.stops))
            t = lines[line]
            t[key] = t.get(key, 0) | mask
    return lines, durations


Hops = dict[
    tuple[bool, str, str], int
]  # (express, stop before the terminus, terminus) -> seconds


def terminal_hops(
    durations: dict[tuple[str, bool, str, str], list[int]], name: str
) -> Hops:
    # Require three historical runs with the same stopping pattern at the end.
    return {
        (express, a, b): median_low(times)
        for (ln, express, a, b), times in durations.items()
        if ln == name and len(times) >= 3
    }


def save_hops(path: Path) -> None:
    """Write the last-hop durations of the OVERLAY lines from the KRIC source."""
    _, durations = tables(collect(Counter()), Counter())
    rows = [
        f"{name}\t{int(express)}\t{a}\t{b}\t{seconds}\n"
        for _, name in OVERLAY
        for (express, a, b), seconds in sorted(terminal_hops(durations, name).items())
    ]
    path.write_text("".join(rows), encoding="utf8", newline="\n")


def load_hops(path: Path = HOPS) -> dict[str, Hops]:
    out: dict[str, Hops] = defaultdict(dict)
    for row in path.read_text(encoding="utf8").splitlines():
        name, express, a, b, seconds = row.split("\t")
        out[name][express == "1", a, b] = int(seconds)
    return out


def main() -> None:
    stats: Counter[str] = Counter()
    groups = collect(stats)
    lines, durations = tables(groups, stats)

    # Keep the comparison and boarding tables on the same edition.
    # Store a duration, never a scheduled departure, for the last hop.
    for key, name in OVERLAY:
        overlay = station_patterns(key, terminal_hops(durations, name))
        if overlay is not None:
            lines[name] = overlay
    for key, name in OPERATOR:
        lines[name] = operator_trains(seoulmetro.trains_of(key), name)
    write_lines(lines, stats)


def operator_trains(
    trains: list[seoulmetro.Train], line: str
) -> dict[tuple[bool, str, str], int]:
    result: dict[tuple[bool, str, str], int] = {}
    for t in trains:
        stops = [
            (norm(n, line), a if a is not None else d, d if d is not None else a)
            for n, a, d in t.stops
        ]
        run = [(n, a, d) for n, a, d in stops if a is not None and d is not None]
        k = (t.express == 1, ",".join(n for n, _, _ in run), encode(run))
        result[k] = result.get(k, 0) | t.mask
    return result


def station_patterns(
    asset: str, hops: Hops, root: Path = OUT.parent
) -> dict[tuple[bool, str, str], int] | None:
    result: dict[tuple[bool, str, str], int] = {}
    path = root / "trains" / f"{asset}.tsv.gz"
    boarding = []
    with gzip.open(path, "rt", encoding="utf8") as f:
        for row in f:
            fields = row.strip().split("\t")
            if len(fields) == 6 and not fields[5].startswith("~"):
                # Original KRIC tables carry arrivals. Keep their second-resolution express feed.
                return None
            mask, express, dest, names, minutes = fields[:5]
            stops = [
                (n, int(m) * 60, int(m) * 60)
                for n, m in zip(names.split(","), minutes.split(","), strict=True)
                if int(m) >= 0
            ]
            duration = (
                hops.get((express == "1", stops[-1][0], dest))
                if stops and minutes.endswith(",-1")
                else None
            )
            if duration:
                eta = stops[-1][2] + duration
                stops.append((dest, eta, eta))
            boarding.append(
                "\t".join(fields[:5]) + (f"\t~{duration}" if duration else "") + "\n"
            )
            if len(stops) >= 2:
                key = (express == "1", ",".join(n for n, _, _ in stops), encode(stops))
                result[key] = result.get(key, 0) | int(mask)
    with (
        path.open("wb") as raw,
        gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz,
    ):
        gz.write("".join(boarding).encode("utf8"))
    return result


def block(line: str, trains: dict[tuple[bool, str, str], int]) -> list[str]:
    """Lines of one express.gz block, or none when the line runs no express trains."""
    n_exp = sum(1 for e, _, _ in trains if e)
    if n_exp == 0:
        print(f"{line}: no express trains, skipped")
        return []
    patterns: dict[tuple[bool, str], int] = {}
    rows: list[tuple[int, int, int, str]] = []
    for (e, names, times), mask in trains.items():
        pid = patterns.setdefault((e, names), len(patterns))
        rows.append((int(times.split(",", 1)[0]), pid, mask, times))
    body = [f"L\t{line}\n"]
    body += [f"P\t{int(e)}\t{names}\n" for (e, names) in patterns]
    body += [f"T\t{pid}\t{mask}\t{times}\n" for _, pid, mask, times in sorted(rows)]
    print(f"{line}: trains={len(trains)} express={n_exp} patterns={len(patterns)}")
    return body


def write_gz(path: Path, body: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with (
        path.open("wb") as f,
        gzip.GzipFile(filename="", mode="wb", fileobj=f, mtime=0) as gz,
    ):
        gz.write("".join(body).encode("utf-8"))


def write_lines(
    lines: dict[str, dict[tuple[bool, str, str], int]], stats: Counter[str]
) -> None:
    body: list[str] = []
    for line in sorted(lines):
        body += block(line, lines[line])
    write_gz(OUT, body)
    print(
        f"{OUT.name}: {OUT.stat().st_size} bytes "
        + " ".join(f"{k}={v}" for k, v in sorted(stats.items()))
    )


def replace_lines(
    path: Path, lines: dict[str, dict[tuple[bool, str, str], int]]
) -> None:
    """Rewrite the blocks of the given lines in an existing express.gz, keeping the others."""
    blocks: dict[str, list[str]] = {}
    name = None
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        for row in f:
            if row.startswith("L\t"):
                name = row[2:].rstrip("\n")
                if name in blocks:
                    raise ValueError(f"{path.name}: {name} twice")
                blocks[name] = []
            elif name is None:
                raise ValueError(f"{path.name}: rows before the first line")
            blocks[name].append(row)
    for line, trains in lines.items():
        blocks[line] = block(line, trains)
    write_gz(path, [row for line in sorted(blocks) for row in blocks[line]])


if __name__ == "__main__":
    import sys

    if sys.argv[1:2] == ["--hops"]:
        save_hops(HOPS)
    else:
        main()
