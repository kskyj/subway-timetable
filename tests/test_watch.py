"""Tests of the change check without network access.

Run from the repository root: python -m unittest discover -s tests -t .

The tests in LocalSources need the saved source pages of the app repository
(set SUBWAY_FIXTURES to its .tools folder); they are skipped otherwise.
"""

import datetime
import gzip
import json
import os
import re
import shutil
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

import requests

import express
import korail
import metro9
import pack
import seoulmetro
import watch
import yangsan

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
MAGLEV = FIXTURES / "incheonmaglev"
TODAY = datetime.date(2026, 12, 23)
EDITION = 2026122204  # older than TODAY, whatever edition the repository has now


def copy_pack(root: Path):
    """Copy the published files, with the manifest dated EDITION."""
    shutil.copytree(REPO / "trains", root / "trains")
    shutil.copyfile(REPO / "express.gz", root / "express.gz")
    text = (REPO / "manifest.tsv").read_text(encoding="utf8")
    text = re.sub(r"(?m)^version\t\d+$", f"version\t{EDITION}", text)
    (root / "manifest.tsv").write_text(text, encoding="utf8", newline="\n")


def board_html(groups: list) -> bytes:
    """An allnosun-like station page holding the given boards."""
    parts = ["<html><head><title>역 시간표</title></head><body><table>"]
    for day, directions in groups:
        parts.append(f'<tbody data-day-type="{day}"><tr>')
        for direction, entries in directions.items():
            for entry in entries:
                clock, *rest = entry.split("|")
                spans = "".join(f"<span>{x}</span>" for x in rest)
                parts.append(
                    f'<td data-direction-cell="{direction}">'
                    f'<span class="tt-time">{clock}</span>{spans}</td>'
                )
        parts.append("</tr></tbody>")
    parts.append("</table></body></html>")
    return "".join(parts).encode("utf-8")


def station(folder: Path, name: str) -> dict:
    return json.loads((folder / name).read_text(encoding="utf8"))


class Case(unittest.TestCase):
    """A copy of the published data in a temporary root, the maglev line watched."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "repo"
        self.root.mkdir()
        copy_pack(self.root)
        self.state = self.root / "state" / "watch.json"
        self.reports = self.tmp / "report"
        self.source = self.tmp / "source"
        shutil.copytree(MAGLEV, self.source)
        self.page = station(MAGLEV, "MTRIAM10104.json")["groups"]
        start = {
            "S자기부상": {"hash": watch.digest(watch.dumps(self.page)), "fails": 0},
            "D1": {"hash": "0" * 64, "fails": 0},
        }
        watch.save_state(self.state, start)
        self.pages: dict[str, bytes | Exception] = {"S자기부상": board_html(self.page)}
        self.collected = 0
        self.collect_error: Exception | None = None
        patches = [
            mock.patch.object(watch, "ROOT", self.root),
            mock.patch.object(watch, "GAP", 0),
            mock.patch.object(watch, "download", self.download),
            mock.patch.dict(watch.COLLECT, {"allnosun": self.collect}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.before = self.snapshot()

    def download(self, w):
        page = self.pages[w.name]
        if isinstance(page, Exception):
            raise page
        return page

    def collect(self, w, folder):
        self.collected += 1
        if self.collect_error is not None:
            raise self.collect_error
        shutil.copytree(self.source, folder)

    def snapshot(self) -> dict[str, bytes]:
        files = [*self.root.glob("trains/*"), self.root / "express.gz"]
        files.append(self.root / "manifest.tsv")
        return {p.name: p.read_bytes() for p in files}

    def run_watch(self, *names: str, today: datetime.date = TODAY) -> int:
        shutil.rmtree(self.reports, ignore_errors=True)
        return watch.run(list(names), False, self.reports, today, self.state)

    def issues(self) -> dict[str, str]:
        out = {}
        for p in sorted(self.reports.glob("issue-*.md")):
            title, _, body = p.read_text(encoding="utf-8").partition("\n")
            out[title] = body
        return out

    def st(self, name: str) -> dict:
        return json.loads(self.state.read_text(encoding="utf-8"))[name]

    def drop_last_run(self):
        """Remove the last 용유-bound departure at every station of the source."""
        for p in self.source.glob("MTR*.json"):
            record = json.loads(p.read_text(encoding="utf8"))
            for _, directions in record["groups"]:
                for direction, entries in directions.items():
                    if entries and entries[-1].endswith("|용유"):
                        directions[direction] = entries[:-1]
            p.write_text(json.dumps(record, ensure_ascii=False), encoding="utf8")
        self.page = station(self.source, "MTRIAM10104.json")["groups"]
        self.pages["S자기부상"] = board_html(self.page)


class WatchTest(Case):
    def test_page_content_round_trip(self):
        w = next(w for w in watch.WATCHES if w.name == "S자기부상")
        self.assertEqual(
            watch.content(w, board_html(self.page)), watch.dumps(self.page)
        )

    def test_no_change(self):
        self.assertEqual(self.run_watch("S자기부상"), 0)
        self.assertEqual(self.collected, 0)
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(self.issues(), {})

    def test_change_refreshes_line_and_version(self):
        self.drop_last_run()
        self.assertEqual(self.run_watch("S자기부상"), 0)
        self.assertEqual(self.collected, 1)
        after = self.snapshot()
        changed = {k for k in after if after[k] != self.before[k]}
        self.assertEqual(changed, {"S자기부상.tsv.gz", "manifest.tsv"})
        self.assertEqual(
            watch.runs(after["S자기부상.tsv.gz"]), Counter({1: 23, 2: 23, 4: 23})
        )
        self.assertEqual(pack.check(self.root), [])
        manifest = after["manifest.tsv"].decode()
        self.assertIn("version\t2026122301\n", manifest)
        commit = (self.reports / "commit.txt").read_text(encoding="utf-8")
        self.assertIn("S자기부상", commit)
        self.assertEqual(
            self.st("S자기부상")["hash"], watch.digest(watch.dumps(self.page))
        )
        # The next hour sees the same page: nothing to do, same version.
        self.assertEqual(self.run_watch("S자기부상"), 0)
        self.assertEqual(self.collected, 1)
        self.assertEqual(self.snapshot(), after)

    def test_unreachable_page_is_not_a_change(self):
        self.pages["S자기부상"] = watch.Unreachable("HTTP 403")
        for hour in range(1, 5):
            code = self.run_watch("S자기부상")
            self.assertEqual(self.st("S자기부상")["fails"], hour)
            if hour == watch.UNREACHABLE_REPORT:
                self.assertEqual(code, 2)
                self.assertIn(watch.TITLE_UNREACHABLE, self.issues())
            else:
                self.assertEqual(code, 0)
                self.assertEqual(self.issues(), {})
        self.assertEqual(self.collected, 0)
        self.assertEqual(self.snapshot(), self.before)
        self.pages["S자기부상"] = board_html(self.page)
        self.assertEqual(self.run_watch("S자기부상"), 0)
        self.assertEqual(self.st("S자기부상")["fails"], 0)

    def test_collection_failure_keeps_data_and_retries(self):
        self.drop_last_run()
        self.collect_error = requests.ConnectionError("connection reset")
        self.assertEqual(self.run_watch("S자기부상"), 0)
        self.assertEqual(self.snapshot(), self.before)
        state = self.st("S자기부상")
        self.assertEqual((state["fails"], state["refresh_fails"]), (0, 1))
        self.assertNotIn("rejected", state)
        self.assertNotEqual(state["hash"], watch.digest(watch.dumps(self.page)))
        # Retried every hour; reported once at the limit.
        self.assertEqual(self.run_watch("S자기부상"), 0)
        self.assertEqual(self.run_watch("S자기부상"), 2)
        self.assertIn(watch.TITLE_UNREACHABLE, self.issues())
        self.assertEqual(self.collected, 3)
        self.collect_error = None
        self.assertEqual(self.run_watch("S자기부상"), 0)
        self.assertNotIn("refresh_fails", self.st("S자기부상"))
        self.assertNotEqual(self.snapshot(), self.before)

    def test_validation_failure_keeps_data(self):
        self.drop_last_run()
        names = json.loads((self.source / "incheonmaglev.json").read_text())
        (self.source / "incheonmaglev.json").write_text(json.dumps(names[:-1]))
        self.assertEqual(self.run_watch("S자기부상"), 2)
        self.assertIn(watch.TITLE_FAILED, self.issues())
        self.assertEqual(self.snapshot(), self.before)
        self.assertFalse((self.reports / "commit.txt").exists())
        state = self.st("S자기부상")
        self.assertEqual(state["rejected"], watch.digest(watch.dumps(self.page)))
        # Same page next hour: no new collection and no new report.
        self.assertEqual(self.run_watch("S자기부상"), 0)
        self.assertEqual(self.collected, 1)
        self.assertEqual(self.snapshot(), self.before)

    def test_mismatch_with_source_keeps_data(self):
        """A departure that cannot be linked into a run fails convert's checks."""
        self.drop_last_run()
        p = self.source / "MTRIAM10103.json"
        record = json.loads(p.read_text(encoding="utf8"))
        entries = record["groups"][0][1]["rail-D"]
        entries.append("17:59|용유")
        p.write_text(json.dumps(record, ensure_ascii=False), encoding="utf8")
        self.assertEqual(self.run_watch("S자기부상"), 2)
        self.assertIn(watch.TITLE_FAILED, self.issues())
        self.assertEqual(self.snapshot(), self.before)

    def test_structure_change_reported_once(self):
        self.pages["S자기부상"] = b"<html><body>maintenance</body></html>"
        self.assertEqual(self.run_watch("S자기부상"), 2)
        self.assertIn(watch.TITLE_STRUCTURE, self.issues())
        self.assertEqual(self.run_watch("S자기부상"), 0)
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(self.collected, 0)

    def test_watched_line_change_needs_review(self):
        self.pages["D1"] = board_html(self.page)
        self.assertEqual(self.run_watch("D1"), 2)
        self.assertIn(watch.TITLE_REVIEW, self.issues())
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(self.collected, 0)
        self.assertEqual(self.run_watch("D1"), 0)

    def test_large_change_is_held(self):
        old = Counter({1: 100, 2: 80, 4: 80})
        self.assertIsNone(watch.compare(old, Counter({1: 90, 2: 80, 4: 70})))
        self.assertIsNotNone(watch.compare(old, Counter({1: 60, 2: 80, 4: 80})))
        self.assertIsNotNone(watch.compare(old, Counter({1: 100, 2: 80})))

    def test_malformed_rows(self):
        def gz(text: str) -> bytes:
            return gzip.compress(text.encode())

        self.assertEqual(
            watch.runs(gz("3\t0\tB\tA,B\t300,-1\n")), Counter({1: 1, 2: 1})
        )
        for bad in (
            "8\t0\tB\tA,B\t300,-1\n",
            "1\t0\tB\tA,B\t300\n",
            "1\t0\tB\tA,B,C\t300,290,-1\n",
            "1\t0\tB\tA,B\t300,-1\t~x\n",
        ):
            with self.assertRaises(ValueError, msg=bad):
                watch.runs(gz(bad))


Boards = dict[str, dict[str, list[list[tuple[int, int, str]]]]]


def published_rows(root: Path, key: str) -> list[list[str]]:
    """Rows of a published boarding table without the terminal hop column."""
    text = gzip.decompress((root / "trains" / f"{key}.tsv.gz").read_bytes()).decode()
    return [row.split("\t")[:5] for row in text.splitlines()]


def metro9_boards(rows: list[list[str]]) -> Boards:
    """Station departures (minute, express, destination) the runs stop with."""
    boards: Boards = {
        tab: {name: [[], []] for name in metro9.STATIONS} for tab in metro9.FOLDERS
    }
    for mask, express_, dest, stops, minutes in rows:
        for stop, minute in zip(stops.split(","), minutes.split(","), strict=True):
            if int(minute) < 0:
                continue
            direction = int(metro9.POS[dest] < metro9.POS[stop])
            for tab, bits in metro9.MASKS.items():
                if int(mask) & bits:
                    entry = (int(minute), int(express_), dest)
                    boards[tab][stop][direction].append(entry)
    return boards


def metro9_html(boards: Boards, tab: str, name: str, date: str) -> str:
    """A metro9 station page in the layout of the operator site."""
    code = metro9.CODE[name]
    tabs = "".join(
        f'<li role="presentation" class="js-tab {"on" if t == tab else ""}" '
        f'data-tab-se="{t}" data-adptn-strt-dt="{date}"><a>{t}</a></li>'
        for t in ("DT", "HD", "SRCH")
    )
    hours: dict[int, list[list[str]]] = {}
    for direction, deps in enumerate(boards[tab][name]):
        for minute, express_, dest in sorted(deps):
            default = metro9.STATIONS[express_] if direction else metro9.STATIONS[-1]
            text = f"{'*' if express_ else ''}{minute % 60:02d}분"
            text += "" if dest == default else f"({dest})"
            cls = ' class="rapid"' if express_ else ""
            hours.setdefault(minute // 60, [[], []])[direction].append(
                f"<span{cls}>{text}</span>"
            )
    body = "".join(
        f"<tr><th>{hour % 24:02d}시</th>"
        + "".join(f"<td>{''.join(cell)}</td>" for cell in cells)
        + "</tr>"
        for hour, cells in sorted(hours.items())
    )
    table = (
        "<table><thead><tr><th>시각</th></tr><tr><th>중앙보훈병원 방면</th>\n"
        f"<th>개화 방면</th></tr></thead><tbody>{body}</tbody></table>"
    )
    return (
        f'<input type="hidden" id="adptnStrtDt" name="adptnStrtDt" value="{date}"/>'
        f'<input type="hidden" id="tmTabSe" name="tmTabSe" value="{tab}"/>'
        f"<ul>{tabs}</ul>{table}{table}"
        f"<script>var params = {{\"outsdStnCd\": '{code}'}};</script>"
    )


def write_metro9(folder: Path, boards: Boards, date: str, dates=None) -> None:
    """All 76 pages; dates maps (tab, station) to another effective date."""
    for tab, sub in metro9.FOLDERS.items():
        (folder / sub).mkdir(parents=True, exist_ok=True)
        for name in metro9.STATIONS:
            day = (dates or {}).get((tab, name), date)
            path = folder / sub / f"{metro9.CODE[name]}.html"
            path.write_text(metro9_html(boards, tab, name, day), encoding="utf-8")


def metro9_watched(folder: Path, code: str = "4115") -> bytes:
    weekday = (folder / "line9" / f"{code}.html").read_bytes()
    return watch.metro9_pages(
        weekday, (folder / "holiday9" / f"{code}.html").read_bytes()
    )


def express_blocks(data: bytes) -> dict[str, str]:
    blocks: dict[str, str] = {}
    name = ""
    for row in gzip.decompress(data).decode().splitlines(keepends=True):
        if row.startswith("L\t"):
            name = row[2:].rstrip("\n")
        blocks[name] = blocks.get(name, "") + row
    return blocks


class Metro9Test(Case):
    """Line 9 operator pages built from the published table, edition 2026-11-15."""

    def setUp(self):
        super().setUp()
        self.rows = published_rows(REPO, "S9")
        self.nine = self.tmp / "nine"
        write_metro9(self.nine, metro9_boards(self.rows), "20261115")
        body = metro9_watched(self.nine)
        w = next(w for w in watch.WATCHES if w.name == "S9")
        state = watch.load_state(self.state)
        state["S9"] = {
            "hash": watch.digest(watch.content(w, body)),
            "fails": 0,
            "effective": "20261115",
        }
        watch.save_state(self.state, state)
        self.pages["S9"] = body
        self.collected9 = 0
        p = mock.patch.dict(watch.COLLECT, {"metro9": self.collect9})
        p.start()
        self.addCleanup(p.stop)

    def collect9(self, w, folder):
        self.collected9 += 1
        shutil.copytree(self.nine, folder)

    def new_edition(self, date: str, dates=None, watched: str | None = None) -> None:
        """Pages without the last weekday local run to 중앙보훈병원, on date.

        watched: another date for the watched pages only.
        """
        last = max(
            (r for r in self.rows if r[:3] == ["1", "0", "중앙보훈병원"]),
            key=lambda r: int(r[4].split(",")[0]),
        )
        boards = metro9_boards([r for r in self.rows if r is not last])
        shutil.rmtree(self.nine)
        write_metro9(self.nine, boards, date, dates)
        self.pages["S9"] = metro9_watched(self.nine)
        if watched is not None:
            seen = self.tmp / "seen"
            write_metro9(seen, boards, watched)
            self.pages["S9"] = metro9_watched(seen)

    def test_pages_reproduce_published_files(self):
        hops = express.load_hops()
        w = next(w for w in watch.WATCHES if w.name == "S9")
        out = self.tmp / "out"
        (out / "trains").mkdir(parents=True)
        shutil.copyfile(REPO / "express.gz", out / "express.gz")
        watch.convert(w, self.nine, out)
        patterns = express.station_patterns("S9", hops["9호선"], out)
        assert patterns is not None
        express.replace_lines(out / "express.gz", {"9호선": patterns})
        for name in ("trains/S9.tsv.gz", "express.gz"):
            self.assertEqual((out / name).read_bytes(), (REPO / name).read_bytes())

    def test_no_change(self):
        self.assertEqual(self.run_watch("S9"), 0)
        self.assertEqual(self.collected9, 0)
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(self.issues(), {})

    def test_new_edition_replaces_line_and_express(self):
        self.new_edition("20261220")
        self.assertEqual(self.run_watch("S9"), 0)
        self.assertEqual(self.issues(), {})
        self.assertEqual(self.collected9, 1)
        after = self.snapshot()
        changed = {k for k in after if after[k] != self.before[k]}
        self.assertEqual(changed, {"S9.tsv.gz", "express.gz", "manifest.tsv"})
        old, new = (watch.runs(x["S9.tsv.gz"]) for x in (self.before, after))
        self.assertEqual((old[1] - new[1], old[2] - new[2]), (1, 0))
        blocks = express_blocks(after["express.gz"])
        published = express_blocks(self.before["express.gz"])
        self.assertNotEqual(blocks.pop("9호선"), published.pop("9호선"))
        self.assertEqual(blocks, published)
        self.assertEqual(pack.check(self.root), [])
        self.assertIn("version\t2026122301\n", after["manifest.tsv"].decode())
        self.assertIn("S9", (self.reports / "commit.txt").read_text(encoding="utf-8"))
        state = self.st("S9")
        self.assertEqual(state["effective"], "20261220")
        self.assertNotIn("held", state)
        # Same pages next hour: nothing to do.
        self.assertEqual(self.run_watch("S9"), 0)
        self.assertEqual(self.collected9, 1)
        self.assertEqual(self.snapshot(), after)

    def test_future_edition_is_held_until_its_date(self):
        self.new_edition("20261224")
        for _ in range(2):
            self.assertEqual(self.run_watch("S9"), 0)
            self.assertEqual(self.issues(), {})
            self.assertFalse((self.reports / "commit.txt").exists())
            self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(self.collected9, 0)  # the watched pages carry the date
        state = self.st("S9")
        self.assertEqual(state["held_until"], "20261224")
        self.assertEqual(state["effective"], "20261115")
        # Applied on its date.
        self.assertEqual(self.run_watch("S9", today=datetime.date(2026, 12, 24)), 0)
        self.assertEqual(self.issues(), {})
        self.assertEqual(self.collected9, 1)
        after = self.snapshot()
        self.assertNotEqual(after["S9.tsv.gz"], self.before["S9.tsv.gz"])
        self.assertIn("version\t2026122401\n", after["manifest.tsv"].decode())
        state = self.st("S9")
        self.assertEqual(state["effective"], "20261224")
        self.assertFalse({"held", "held_until", "rejected"} & set(state))

    def test_future_date_found_in_collection_is_held(self):
        self.new_edition("20261224", watched="20261223")
        self.assertEqual(self.run_watch("S9"), 0)
        self.assertEqual(self.issues(), {})
        self.assertEqual(self.collected9, 1)
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(self.st("S9")["held_until"], "20261224")
        # Not collected again before the date.
        self.assertEqual(self.run_watch("S9"), 0)
        self.assertEqual(self.collected9, 1)
        self.assertEqual(self.run_watch("S9", today=datetime.date(2026, 12, 24)), 0)
        self.assertEqual(self.collected9, 2)
        self.assertNotEqual(self.snapshot()["S9.tsv.gz"], self.before["S9.tsv.gz"])

    def test_pages_on_different_dates_keep_data(self):
        self.new_edition("20261220", {("HD", "흑석"): "20261221"})
        self.assertEqual(self.run_watch("S9"), 2)
        self.assertIn("different effective dates", self.issues()[watch.TITLE_FAILED])
        self.assertEqual(self.snapshot(), self.before)
        state = self.st("S9")
        self.assertIn("rejected", state)
        self.assertEqual(state["effective"], "20261115")
        # Same pages next hour: no new collection and no new report.
        self.assertEqual(self.run_watch("S9"), 0)
        self.assertEqual(self.collected9, 1)

    def test_older_edition_keeps_data(self):
        self.new_edition("20261101")
        self.assertEqual(self.run_watch("S9"), 2)
        self.assertIn(watch.TITLE_FAILED, self.issues())
        self.assertEqual(self.snapshot(), self.before)

    def test_missing_service_keeps_data(self):
        """A collection without the holiday express trains fails the coverage check."""
        boards = metro9_boards(self.rows)
        for board in boards["HD"].values():
            for direction in (0, 1):
                board[direction] = [d for d in board[direction] if not d[1]]
        shutil.rmtree(self.nine)
        write_metro9(self.nine, boards, "20261220")
        self.pages["S9"] = metro9_watched(self.nine)
        self.assertEqual(self.run_watch("S9"), 2)
        self.assertIn("no express", self.issues()[watch.TITLE_FAILED])
        self.assertEqual(self.snapshot(), self.before)

    def test_page_checks(self):
        boards = metro9_boards(self.rows)
        page = metro9_html(boards, "HD", "여의도", "20261115")
        date, table = metro9.read_page(page, "t", 4115, "HD")
        self.assertEqual(date, "20261115")
        self.assertEqual(len(table[0]) + len(table[1]), 377)
        for bad, tab in (
            (page, "DT"),  # holiday page read as weekday
            (page.replace('value="HD"', 'value="DT"'), "DT"),  # tab marks disagree
            (metro9_html(boards, "HD", "여의도", "20261131"), "HD"),  # no such day
            (page.replace("*", "+", 1), "HD"),  # unknown entry
            (
                page.replace("</tbody>", "<tr><th>05시</th><td></td></tr></tbody>", 1),
                "HD",
            ),
        ):
            with self.assertRaises(ValueError):
                metro9.read_page(bad, "t", 4115, tab)


PAGE = """<b>서울교통공사_서울 도시철도 열차운행시각표_{}</b>
<a onclick="fn_fileDataDown('15098251', 'uddi:{}', '','1', '15')">"""


def dataset_page(date: str, file: str = "0a-1") -> bytes:
    return PAGE.format(date, file).encode("utf-8")


class SeoulTest(Case):
    """The 1~8호선 file: one watch, eight tables."""

    def setUp(self):
        super().setUp()
        first = watch.dumps({"effective": "20260901", "file": "uddi:0a-1"})
        st = {"hash": watch.digest(first), "effective": "20260901", "fails": 0}
        watch.save_state(self.state, {"SEOUL": st})
        self.date = "20260901"
        for p in (
            mock.patch.dict(watch.COLLECT, {"seoulmetro": self.collect_file}),
            mock.patch.object(watch, "convert", self.convert),
        ):
            p.start()
            self.addCleanup(p.stop)

    def collect_file(self, _w, folder):
        self.collected += 1
        folder.mkdir()
        (folder / "effective.txt").write_text(self.date, encoding="utf-8")

    def convert(self, w, _folder, out):
        """Every table without its last run."""
        for key in w.keys:
            rows = gzip.decompress(self.before[f"{key}.tsv.gz"]).decode().splitlines()
            body = "".join(row + "\n" for row in rows[:-1])
            express.write_gz(out / "trains" / f"{key}.tsv.gz", [body])
        return {}

    def changed(self) -> set[str]:
        after = self.snapshot()
        return {k for k in after if after[k] != self.before[k]}

    def test_same_page(self):
        self.pages["SEOUL"] = dataset_page("20260901")
        self.assertEqual(self.run_watch("SEOUL"), 0)
        self.assertEqual((self.collected, self.changed()), (0, set()))

    def test_file_older_than_the_notices(self):
        self.date = "20261130"
        self.pages["SEOUL"] = dataset_page(self.date, "0b-2")
        self.assertEqual(self.run_watch("SEOUL"), 0)
        lines = {f"S{n}.tsv.gz" for n in (1, 2, 3, 6, 7, 8)}
        self.assertEqual(self.changed(), lines | {"manifest.tsv"})
        self.assertEqual(self.st("SEOUL")["effective"], self.date)

    def test_file_between_the_notices_replaces_line_4_only(self):
        self.date = "20261215"
        self.pages["SEOUL"] = dataset_page(self.date, "0b-2")
        self.assertEqual(self.run_watch("SEOUL"), 0)
        self.assertIn("S4.tsv.gz", self.changed())
        self.assertNotIn("S5.tsv.gz", self.changed())

    def test_future_file_waits(self):
        self.date = "20270101"
        self.pages["SEOUL"] = dataset_page(self.date, "0b-2")
        self.assertEqual(self.run_watch("SEOUL"), 0)
        self.assertEqual((self.collected, self.changed()), (0, set()))
        day = datetime.date(2027, 1, 1)
        self.assertEqual(self.run_watch("SEOUL", today=day), 0)
        self.assertLessEqual({"S1.tsv.gz", "S5.tsv.gz"}, self.changed())

    def test_one_bad_line_keeps_all(self):
        self.date = "20261215"
        self.pages["SEOUL"] = dataset_page(self.date, "0b-2")
        with mock.patch.object(watch, "compare", side_effect=[None, "운행 없음"]):
            self.assertEqual(self.run_watch("SEOUL"), 2)
        self.assertEqual(self.changed(), set())
        self.assertIn(watch.TITLE_FAILED, self.issues())

    def test_page_without_a_file(self):
        self.pages["SEOUL"] = b"<html></html>"
        self.assertEqual(self.run_watch("SEOUL"), 2)
        self.assertIn(watch.TITLE_STRUCTURE, self.issues())


class SeoulFileTest(unittest.TestCase):
    HEAD = "고유번호,호선,역사코드,역사명,주중주말,방향,급행여부,열차코드"
    HEAD += ",열차도착시간,열차출발시간,출발역,도착역\n"

    def read(self, runs: list[tuple[str, str, str, list[tuple[str, str, str]]]]):
        """runs: (train, express, "first~last", [(station, arrival, departure)])."""
        rows = [
            f"1,1,0,{name},{day},UP,{fast},{train},{arr},{dep},{','.join(ends.split('~'))}\n"
            for day in seoulmetro.DAYS
            for train, fast, ends, stops in runs
            for name, arr, dep in stops
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "file.csv"
            path.write_text(self.HEAD + "".join(rows), encoding="cp949")
            return seoulmetro.read(path, "S1")

    LOCAL = (
        "K1",
        "0",
        "시청~종로3가",
        [
            ("종로3가", "24:04:00", ""),
            ("종각", "24:01:30", "24:02:00"),
            ("시청", "", "23:59:30"),
        ],
    )

    def test_local_run_in_order(self):
        rows = seoulmetro.table(self.read([self.LOCAL]))
        stops = "시청,종각,종로3가"
        row = (0, "종로3가", stops, "1439,1442,1444", "-1,1441,1444")
        self.assertEqual(rows, {row: 7})

    def test_passed_station_is_left_out(self):
        stops = [
            ("시청", "", "10:00:00"),
            ("종각", "00:00:00", "10:02:00"),
            ("종로3가", "10:04:00", ""),
        ]
        trains = self.read([self.LOCAL, ("K3", "1", "시청~종로3가", stops)])
        fast = next(t for t in trains if t.express)
        self.assertEqual([n for n, _, _ in fast.stops], ["시청", "종로3가"])

    def test_empty_move_is_left_out(self):
        stops = [("시청", "", "10:00:00"), ("종로3가", "10:04:00", "")]
        trains = self.read([self.LOCAL, ("K5", "0", "시청~종로3가", stops)])
        self.assertEqual({t.number for t in trains}, {"K1"})

    def test_broken_run(self):
        stops = [("시청", "", "10:00:00"), ("종각", "10:04:00", "")]
        with self.assertRaises(ValueError):
            self.read([("K7", "0", "시청~종로3가", stops)])


class DataTest(unittest.TestCase):
    def test_published_manifest(self):
        self.assertEqual(pack.check(REPO), [])
        self.assertEqual(len(list((REPO / "trains").glob("*.tsv.gz"))), 38)

    def test_korail_board_ignores_temporary_tables_and_other_posts(self):
        titles = ["동해선 전동열차 시간표", "임시 전동열차 시각표", "KTX 시간표"]
        posts = [{"bdTitle": t, "fileId": ["a.xlsx"]} for t in titles]
        body = json.dumps({"boardList": posts}).encode()
        self.assertEqual(korail.posts(body, "전동열차"), [[titles[0], "a.xlsx"]])
        with self.assertRaises(ValueError):
            korail.posts(b'{"boardList": []}', "전동열차")

    def test_yangsan_trains_starting_on_the_way(self):
        boards = [("양산시청", [100, 107]), ("내송", [101, 107, 114])]
        trains = yangsan.join(boards)
        starts = sorted(t[0] for t in trains if len(t) == 1)
        self.assertEqual(starts, [("내송", 101)])
        self.assertEqual(len(trains), 3)

    def test_every_table_reads(self):
        for p in (REPO / "trains").glob("*.tsv.gz"):
            count = watch.runs(p.read_bytes())
            self.assertTrue(all(count[d] for d in watch.DAYS), p.name)

    def test_express_overlay_reproduces_published_files(self):
        """Boarding tables without their terminal hops give back the published files."""
        hops = express.load_hops()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "trains").mkdir()
            shutil.copyfile(REPO / "express.gz", root / "express.gz")
            lines = {}
            for key, line in express.OVERLAY:
                name = f"{key}.tsv.gz"
                rows = gzip.decompress((REPO / "trains" / name).read_bytes())
                bare = "".join(
                    "\t".join(r.split("\t")[:5]) + "\n"
                    for r in rows.decode().splitlines()
                )
                express.write_gz(root / "trains" / name, [bare])
                patterns = express.station_patterns(key, hops[line], root)
                self.assertIsNotNone(patterns)
                assert patterns is not None
                lines[line] = patterns
                self.assertEqual(
                    (root / "trains" / name).read_bytes(),
                    (REPO / "trains" / name).read_bytes(),
                    key,
                )
            express.replace_lines(root / "express.gz", lines)
            self.assertEqual(
                (root / "express.gz").read_bytes(), (REPO / "express.gz").read_bytes()
            )

    def test_version_rules(self):
        self.assertEqual(pack.next_version(2026122201, TODAY), 2026122301)
        self.assertEqual(pack.next_version(2026122301, TODAY), 2026122302)
        with self.assertRaises(ValueError):
            pack.next_version(2026122401, TODAY)

    def test_every_line_is_watched(self):
        keys = Counter(k for w in watch.WATCHES for k in w.keys)
        published = {p.name.removesuffix(".tsv.gz") for p in REPO.glob("trains/*")}
        self.assertEqual(set(keys), published)
        twice = {k for k, n in keys.items() if n == 2}  # board + KRIC page
        self.assertEqual(twice, set(watch.KRIC_KEYS))


SAVED = os.environ.get("SUBWAY_FIXTURES")


@unittest.skipUnless(SAVED, "SUBWAY_FIXTURES not set")
class LocalSources(unittest.TestCase):
    """Saved pages of 2026-12-20/22 give back the state and the published files."""

    saved = Path(SAVED or ".")

    def test_state_matches_saved_pages(self):
        release = {}
        for p in (self.saved / "release22").glob("*.json"):
            record = json.loads(p.read_text(encoding="utf8"))
            page = record["url"].split("/metro/")[1].replace("/station/", "/")
            release[page] = record["groups"]
        state = watch.load_state(watch.STATE)
        for w in watch.WATCHES:
            if w.kind == "allnosun":
                text = watch.dumps(release[w.page])
            elif w.kind == "metro9":
                text = watch.content(w, metro9_watched(self.saved / "nine22", w.page))
            else:
                path = {
                    "arex": self.saved / "arex22" / f"{w.page}.html",
                    "sillim": self.saved / "sillim22" / f"{int(w.page):02d}.html",
                    "seoulmetro": self.saved / "seoulmetro.html",
                    "kric": self.saved / "kric900.htm",
                }[w.kind]
                text = watch.content(w, path.read_bytes())
            self.assertEqual(state[w.name]["hash"], watch.digest(text), w.name)

    def test_sources_give_published_files(self):
        hops = express.load_hops()
        overlay = dict(express.OVERLAY)
        cases = [
            (w, self.saved / "public20")
            for w in watch.WATCHES
            if w.kind == "allnosun" and w.auto
        ]
        cases += [
            (next(w for w in watch.WATCHES if w.name == name), self.saved / folder)
            for name, folder in (
                ("S공항철도", "arex22"),
                ("S신림선", "sillim22"),
                ("B부산김해", "bglrt22"),
                ("S9", "nine22"),
            )
        ]
        for w, folder in cases:
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)
                (out / "trains").mkdir()
                watch.convert(w, folder, out)
                if w.name in overlay:
                    express.station_patterns(w.name, hops[overlay[w.name]], out)
                name = f"{w.name}.tsv.gz"
                self.assertEqual(
                    (out / "trains" / name).read_bytes(),
                    (REPO / "trains" / name).read_bytes(),
                    w.name,
                )

    def test_saved_metro9_pages_give_published_files(self):
        """A forced refresh from the saved 9호선 pages changes no file."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            copy_pack(root)
            manifest = (root / "manifest.tsv").read_bytes()
            state = root / "state.json"
            watch.save_state(state, {"S9": dict(watch.load_state(watch.STATE)["S9"])})
            nine = self.saved / "nine22"
            self.assertEqual(metro9.edition(nine), "20261115")

            def collect(_w, folder):
                shutil.copytree(nine, folder)

            with (
                mock.patch.object(watch, "ROOT", root),
                mock.patch.object(watch, "download", lambda w: metro9_watched(nine)),
                mock.patch.dict(watch.COLLECT, {"metro9": collect}),
            ):
                code = watch.run(["S9"], True, None, TODAY, state)
            self.assertEqual(code, 0)
            self.assertEqual((root / "manifest.tsv").read_bytes(), manifest)
            for name in ("trains/S9.tsv.gz", "express.gz"):
                self.assertEqual(
                    (root / name).read_bytes(), (REPO / name).read_bytes(), name
                )
            self.assertEqual(
                watch.load_state(state)["S9"], watch.load_state(watch.STATE)["S9"]
            )


if __name__ == "__main__":
    unittest.main()
