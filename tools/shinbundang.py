"""Extract SBL4021 weekday and holiday departures from the operator's 20261106 zip (pdfplumber)."""

import re
import sys
import zipfile
from collections import defaultdict
from io import BytesIO
from pathlib import Path

import pdfplumber

from station_boards import NETWORK, convert, normalize


def source(archive, line):
    names = [
        row.split("\t")[4]
        for row in NETWORK.read_text(encoding="utf8").splitlines()
        if "\tSM-SBD-main\t" in row
    ]
    groups = defaultdict(lambda: defaultdict(list))
    with zipfile.ZipFile(archive) as z:
        for period, mask in (("평일", 1), ("휴일", 6)):
            (file,) = [n for n in z.namelist() if n.endswith(period + ".pdf")]
            with pdfplumber.open(BytesIO(z.read(file))) as pdf:
                assert len(pdf.pages) == len(names) == 16
                for i, page in enumerate(pdf.pages):
                    text = page.extract_text()
                    assert "2026-11-06" in text and normalize(
                        text.split()[0]
                    ) == normalize(names[i]), text[:70]
                    words = page.extract_words()
                    hours = [
                        w for w in words if 410 < w["x0"] < 430 and w["text"].isdigit()
                    ]
                    assert [int(w["text"]) for w in hours] in (
                        list(range(5, 24)),
                        [*range(5, 24), 0],
                    )
                    for hour in hours:
                        for word in words:
                            if word == hour or abs(word["top"] - hour["top"]) > 5:
                                continue
                            right = word["x0"] > hour["x0"]
                            m = re.fullmatch(r"(\d\d)(\(정자\))?", word["text"])
                            assert m, word["text"]
                            dest = names.index("정자") if m[2] else (15 if right else 0)
                            assert (dest > i) == right and i != dest
                            groups[mask, dest, right, 0][i].append(
                                60 * (int(hour["text"]) or 24) + int(m[1])
                            )
    return "S신분당선", names, groups


if __name__ == "__main__":
    convert(Path(sys.argv[1]), "shinbundang", "--write" in sys.argv, source)
