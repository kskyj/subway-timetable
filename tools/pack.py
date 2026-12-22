"""Write manifest.tsv for the timetable pack in this repository.

The pack is the repository root itself: manifest.tsv (kr.jedaero.core.PackManifest)
lists trains/*.tsv.gz and express.gz with their sha256 and size. The version
(yyyymmddNN, Korean date) goes up only when a listed file changed since the
manifest already in the folder.
"""

import argparse
import datetime
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "manifest.tsv"
FORMAT = 1
KST = datetime.timezone(datetime.timedelta(hours=9))


def files(pack: Path) -> dict[str, Path]:
    trains = sorted((pack / "trains").glob("*.tsv.gz"), key=lambda p: p.name)
    if not trains:
        raise ValueError("no timetables in the pack")
    return {f"trains/{p.name}": p for p in trains} | {"express.gz": pack / "express.gz"}


def listing(sources: dict[str, Path]) -> list[str]:
    out = []
    for name, path in sources.items():
        data = path.read_bytes()
        out.append(f"file\t{name}\t{hashlib.sha256(data).hexdigest()}\t{len(data)}\n")
    return out


def previous(path: Path) -> tuple[int, list[str]]:
    """Version and file lines of an existing manifest, or (0, []) when there is none."""
    if not path.exists():
        return 0, []
    lines = path.read_text(encoding="utf8").splitlines(keepends=True)
    version = next(int(x.split("\t")[1]) for x in lines if x.startswith("version\t"))
    return version, [x for x in lines if x.startswith("file\t")]


def next_version(before: int, today: datetime.date) -> int:
    first = int(today.strftime("%Y%m%d")) * 100 + 1
    version = max(first, before + 1)
    if version // 100 != first // 100 and before >= first:
        raise ValueError(f"manifest {before} is dated after today")
    if version % 100 == 0:
        raise ValueError("more than 99 editions in one day")
    return version


def build(pack: Path, today: datetime.date) -> int:
    lines = listing(files(pack))
    published, published_lines = previous(pack / MANIFEST)
    if published and published_lines == lines:
        return published
    version = next_version(published, today)
    text = f"format\t{FORMAT}\nversion\t{version}\n" + "".join(lines)
    (pack / MANIFEST).write_text(text, encoding="utf8", newline="\n")
    return version


def check(pack: Path) -> list[str]:
    """Differences between manifest.tsv and the files it lists, and unlisted files."""
    text = (pack / MANIFEST).read_text(encoding="utf8")
    rows = text.splitlines()
    problems = []
    if rows[:1] != [f"format\t{FORMAT}"]:
        problems.append("first line is not the format")
    if len(rows) < 2 or not rows[1].startswith("version\t"):
        problems.append("second line is not the version")
    listed = set()
    for row in rows[2:]:
        kind, name, digest, size = row.split("\t")
        listed.add(name)
        path = pack / name
        if kind != "file" or not path.is_file():
            problems.append(f"{name}: missing")
            continue
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest or len(data) != int(size):
            problems.append(f"{name}: sha256 or size differs")
    for name in files(pack):
        if name not in listed:
            problems.append(f"{name}: not in the manifest")
    return problems


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("pack", type=Path, nargs="?", default=ROOT)
    parser.add_argument("--check", action="store_true", help="only verify the manifest")
    args = parser.parse_args()
    if args.check:
        problems = check(args.pack)
        print("\n".join(problems) or "manifest ok")
        raise SystemExit(1 if problems else 0)
    print(build(args.pack, datetime.datetime.now(KST).date()))
