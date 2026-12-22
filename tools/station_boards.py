"""Convert cached allnosun.com/metro station boards into offline runs on validated paths.

Only use for lines without overtaking within the same destination and service
class. Match by order, keeping extra depot starts. Never extrapolate terminal
minutes. Review differences and rejected links before specifying --write.
"""

import argparse
import gzip
import itertools
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

# Repository root: the published trains/ folder and express.gz live here.
ASSETS = Path(__file__).resolve().parents[1]
NETWORK = Path(__file__).resolve().parent / "network.tsv"
LINES = {
    "seoulline3": ("S3", "SM-3-main"),
    "seoulline8": ("S8", "SM-8-main"),
    "gyeongchun": ("S경춘선", "SM-GC-cheongnyangni SM-GC-gwangundae"),
    "gyeongui": (
        "S경의중앙선",
        "SM-KJ-main SM-KJ-jipyeong SM-KJ-seoul SM-KJ-imjingang",
    ),
    "daegyeong": ("D대경선", "DG-DK-main"),
    "donghae": ("B동해선", "BS-DH-main"),
    "daejeonline1": ("J1", "DJ-1-main"),
    "gwangjuline1": ("G1", "GJ-1-main"),
    "suinbundang": ("S수인분당선", "SM-SB-main"),
    "incheonmaglev": ("S자기부상", "SM-MAGLEV-main"),
    "everline": ("S용인", "SM-EVER-main"),
    "gtxa": ("SGTX-A", "SM-GTXA-north SM-GTXA-south"),
    "incheonine2": ("S인천2", "SM-IC2-main"),
    "incheonine1": ("S인천1", "SM-IC1-main"),
    "seoulline4": ("S4", "SM-4-main"),
    "seohae": ("S서해선", "SM-SH-main"),
    "sillim": ("S신림선", "SM-SILLIM-main"),
    "uijeongbu": ("S의정부", "SM-UL-main"),
    "uisinseol": ("S우이신설선", "SM-UI-main"),
    "gimpogold": ("S김포", "SM-GIMPO-main"),
    "bgl": ("B부산김해", "BS-BGL-main"),
    **{f"busanline{i}": (f"B{i}", f"BS-{i}-main") for i in range(1, 5)},
}
ALIASES = {
    "광주송정": "광주송정역",
    "대구": "대구역",
    "동대구": "동대구역",
    "부산": "부산역",
    "서울": "서울역",
    "신길온천": "능길",
    "서해구청": "서구청",
}


def normalize(name):
    name = re.sub(r"\(.*?\)|[ ·]", "", name)
    return ALIASES.get(name, name)


def load(folder, line):
    key, routes = LINES[line]
    paths = defaultdict(list)
    for row in NETWORK.read_text(encoding="utf8").splitlines():
        fields = row.split("\t")
        if fields[3] in routes.split():
            paths[fields[3]].append(fields[4])
    branches = {"main": [s for k in routes.split() for s in paths[k]]}
    if line == "gyeongchun":
        branches = {
            "main": paths["SM-GC-cheongnyangni"],
            "gwangundae": paths["SM-GC-gwangundae"],
        }
    if line == "gyeongui":
        branches = {
            "main": paths["SM-KJ-main"] + ["지평"],
            "seoul": paths["SM-KJ-seoul"],
            "imjingang": paths["SM-KJ-imjingang"],
        }
    names = list(dict.fromkeys(s for stops in branches.values() for s in stops))
    ids = {normalize(s): i for i, s in enumerate(names)}
    files = json.loads((folder / (line + ".json")).read_text(encoding="utf8"))
    seen = set()
    groups = {b: defaultdict(lambda: defaultdict(list)) for b in branches}
    for f in files:
        r = json.loads((folder / f).read_text(encoding="utf8"))
        station = r["station"].split("역 시간표")[0].split()[-1]
        i = ids[normalize(station)]
        assert i not in seen
        seen.add(i)
        for day, directions in r["groups"]:
            mask = 7 if line == "incheonmaglev" else {"01": 1, "02": 2, "03": 4}[day]
            for direction, entries in directions.items():
                for entry in entries:
                    clock, *tags, dest = entry.split("|")
                    h, m = map(int, clock.split(":"))
                    t = 60 * (h + 24 if h < 3 else h) + m
                    j = ids[normalize(dest.removesuffix("행"))]
                    assert i != j
                    branch = direction.split("-")[0] if len(branches) > 1 else "main"
                    indices = branches[branch]
                    src, dst = indices.index(names[i]), indices.index(names[j])
                    express = int("급행" in tags or "rapid" in direction)
                    groups[branch][mask, dst, src < dst, express][src].append(t)
    assert len(seen) == len(names)
    return [(key, stops, groups[b]) for b, stops in branches.items()]


def align(old, new, hops, max_minutes):
    """Order-preserving minimum-cost assignment with gaps for additional starts."""
    lo, hi = max(1, hops // 2), max(max_minutes, 5 * hops)
    if len(old) == len(new) and all(0 <= b - a <= hi for a, b in zip(old, new)):
        return dict(enumerate(range(len(old))))
    # Never trade an actual through service for several shorter hops in a dense schedule.
    penalty = (len(old) + len(new) + 1) * (hi + 1)
    costs = [[j * penalty for j in range(len(new) + 1)]]
    for i, a in enumerate(old):
        row = [(i + 1) * penalty]
        prev = costs[-1]
        for j, b in enumerate(new):
            error = abs(b - a - 2 * hops) if lo <= b - a <= hi else 3 * penalty
            row.append(min(prev[j] + error, prev[j + 1] + penalty, row[j] + penalty))
        costs.append(row)
    i, j = len(old), len(new)
    links = {}
    while i and j:
        if costs[i][j] == costs[i - 1][j] + penalty:
            i -= 1
        elif costs[i][j] == costs[i][j - 1] + penalty:
            j -= 1
        else:
            i -= 1
            j -= 1
            links[j] = i
    return links


def append_runs(key, names, groups, rows, broken):
    for (mask, dest, forward, express), boards in groups.items():
        prev = None
        active = []
        for i in sorted(boards, reverse=not forward):
            times = sorted(boards[i])
            hops = abs(i - prev) if prev is not None else 1
            if hops > 1 and not express:
                raise ValueError((names[i], names[prev]))
            # A subset of Gyeongui-Jungang rapid trains skip the western or eastern
            # local stops. The three services in each direction are separated in time.
            sparse = express and key == "S경의중앙선" and len(active) > len(times)
            max_minutes = (
                22
                if key == "D대경선"
                else 16
                if key in ("S경춘선", "S경의중앙선")
                else 11
            )
            links = align([r[-1][1] for r in active], times, hops, max_minutes)
            if sparse and len(links) == len(times):
                for k, idx in links.items():
                    active[idx].append((i, times[k]))
                prev = i
                continue
            if len(links) != len(active):
                broken.append((names[prev], names[i], len(active) - len(links)))
            active = [
                (active[links[k]] if k in links else []) + [(i, t)]
                for k, t in enumerate(times)
            ]
            prev = i
        if abs(prev - dest) != 1 and not express:
            raise ValueError((names[prev], names[dest]))
        for run in active:
            if any(
                abs(b - a) > 5 or v < u or v - u > 22
                for (a, u), (b, v) in itertools.pairwise(run)
            ):
                raise ValueError(("invalid connection", run))
            stops = ",".join([names[i] for i, _ in run] + [names[dest]])
            minutes = ",".join([str(t) for _, t in run] + ["-1"])
            rows[run[0][1], express, names[dest], stops, minutes] |= mask


def convert(folder, line, write, reader=load, assets: Path = ASSETS):
    rows = defaultdict(int)
    broken = []
    tables = reader(folder, line) if reader is load else [reader(folder, line)]
    for key, names, groups in tables:
        append_runs(key, names, groups, rows, broken)
    print(line, len(rows), "unmatched", sum(x[-1] for x in broken), broken[:3])
    if not broken:
        original = Counter(
            (day, names[i], names[dest], express, t)
            for _, names, groups in tables
            for (mask, dest, _, express), board in groups.items()
            for i, times in board.items()
            for t in times
            for day in (1, 2, 4)
            if mask & day
        )
        converted = Counter(
            (day, name, dest, express, int(t))
            for (_, express, dest, stops, times), mask in rows.items()
            for name, t in zip(stops.split(","), times.split(","), strict=True)
            if int(t) >= 0
            for day in (1, 2, 4)
            if mask & day
        )
        if (
            not original
            or original != converted
            or {x[0] for x in converted} != {1, 2, 4}
        ):
            raise ValueError("Station, day, destination, class or departure mismatch")
    if write:
        if broken:
            raise ValueError("Incomplete routes")
        body = "".join(
            f"{days}\t{e}\t{d}\t{s}\t{m}\n"
            for (_, e, d, s, m), days in sorted(rows.items())
        )
        key = tables[-1][0]
        path = assets / "trains" / (key + ".tsv.gz")
        with (
            path.open("wb") as f,
            gzip.GzipFile(filename="", fileobj=f, mode="wb", mtime=0) as gz,
        ):
            gz.write(body.encode("utf8"))


def estimate_terminals(key, hops, assets: Path = ASSETS):
    """Append a recorded last-hop duration (seconds) to runs that end without a time.

    hops maps (stop before the terminus, terminus) to seconds. Runs ending on another
    hop keep an unknown arrival.
    """
    path = assets / "trains" / (key + ".tsv.gz")
    rows = []
    with gzip.open(path, "rt", encoding="utf8") as f:
        for row in f:
            fields = row.rstrip("\n").split("\t")
            names = fields[3].split(",")
            if len(fields) != 5 or not fields[4].endswith(",-1"):
                raise ValueError(f"unexpected run {row!r}")
            seconds = hops.get((names[-2], names[-1]))
            rows.append("\t".join(fields + ([f"~{seconds}"] if seconds else [])) + "\n")
    with (
        path.open("wb") as raw,
        gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz,
    ):
        gz.write("".join(rows).encode("utf8"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("lines", nargs="*")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    if args.write and not args.lines:
        parser.error("specify reviewed lines to write")
    for line in args.lines or LINES:
        try:
            convert(args.folder, line, args.write)
        except (ValueError, KeyError) as error:
            if args.write:
                raise
            print(line, error)
