"""Cache the public allnosun.com station boards in a new directory for review."""

import json
import re
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

base = "https://allnosun.com/metro/"


def get(s, url):
    time.sleep(1.0)
    r = s.get(url, timeout=16)
    r.raise_for_status()
    return BeautifulSoup(r.content, "html.parser")


def fetch(root: Path, names: list[str]):
    root.mkdir(parents=True, exist_ok=True)
    s = requests.Session()
    for name in names:
        p = root / (name + ".json")
        if p.exists():
            raise FileExistsError(p)
        line = get(s, base + name)
        urls = list(
            dict.fromkeys(
                str(x["href"])
                for x in line.select('a[href^="/metro/' + name + '/station/"]')
                if re.fullmatch("/metro/" + name + "/station/[^/?#]+", str(x["href"]))
            )
        )
        print(name, len(urls), flush=True)
        records = []
        for url in urls:
            f = root / (url.split("/")[-1] + ".json")
            if not f.exists():
                page = get(s, "https://allnosun.com" + url)
                if page.title is None:
                    raise ValueError(f"{url}: no title")
                f.write_text(
                    json.dumps(
                        {
                            "url": url,
                            "station": page.title.get_text(strip=True)[:60],
                            "groups": groups(page),
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf8",
                )
            records.append(f.name)
        if not records:
            raise ValueError(name)
        p.write_text(json.dumps(records))


def groups(page: BeautifulSoup) -> list:
    """[day type, {direction: ["HH:MM|tag|...|destination", ...]}] per table."""
    out = []
    for tb in page.select("tbody[data-day-type]"):
        ds = {}
        for td in tb.select("[data-direction-cell]"):
            times = td.select_one(".tt-time")
            if not times:
                continue
            ds.setdefault(td["data-direction-cell"], []).append(
                td.get_text("|", strip=True)
            )
        out.append([tb.get("data-day-type"), ds])
    return out


if __name__ == "__main__":
    fetch(Path(sys.argv[1]), sys.argv[2:])
