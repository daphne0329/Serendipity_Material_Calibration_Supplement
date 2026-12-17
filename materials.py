"""Verify the frozen supplement and derive its article targets from the ordered lists."""

import csv
import hashlib
import io
import itertools
import json
import re
from collections import Counter
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
VERSION = "MC_SUPP_v1"
TOPICS = {1: "Politics", 2: "Sports", 3: "Entertainment", 4: "Technology"}
PROFILES = {a[0] + b[0]: (a, b) for a, b in itertools.permutations(TOPICS.values(), 2)}
BYLINES = ("Jamie Ellis", "Taylor Bennett", "Jordan Hayes", "Casey Rowan", "Morgan Reed", "Riley Ashton")
FIELDS = ("ID", "Title", "Date", "Topic", "Text", "Author")
STATUS_FIELDS = (
    "Allocation_Status", "Assignment_ID", "Profile_ID", "Slot_ID",
    "Expires_UTC", "Material_Version", "Returned_Count", "Error_Code",
)
ARTICLE_FIELDS = [f"Read_{i:02}_{f}" for i in range(1, 7) for f in FIELDS]
ARTICLES = ["profile", "id", "side", "title", "text", "date", "publisher", "url"]
LISTS = ["profile", "slot", *(f"id{i}" for i in range(1, 7))]
SIDES = ("High", "Low", "Anchor")


def check(ok, where):
    if not ok:
        raise ValueError(f"Supplement check failed at {where}")


def records(data, name, columns):
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    check(next(reader, None) == columns, name + " header")
    rows = list(reader)
    check(rows, name + " empty")
    for n, row in enumerate(rows, 2):
        check(len(row) == len(columns), f"{name} row {n} columns")
        check(all(value and value.strip() == value and "\x00" not in value for value in row),
              f"{name} row {n} blank/whitespace")
        yield n, row


class Catalog:
    def __init__(self, base=ROOT, *, verify=True):
        self.version = VERSION
        self.items = {}
        self.lists = {}
        files = {f: (base / f).read_bytes() for f in ("articles.csv", "lists.csv")}
        seen = {"title": set(), "text": set(), "url": set(), "id": set()}
        index = Counter()
        for n, row in records(files["articles.csv"], "articles.csv", ARTICLES):
            profile, aid, side, title, body, published, publisher, url = row
            where = f"articles.csv row {n}"
            check(profile in PROFILES and side in SIDES, where + " profile/side")
            check(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}", aid), where + " id")
            check(date.fromisoformat(published).isoformat() == published, where + " date")
            parsed = urlparse(url)
            check(parsed.scheme in ("https", "http") and parsed.hostname and not parsed.username
                  and not parsed.password and not re.search(r"\s", url), where + " URL")
            check(all(not x.startswith("=") and all(t not in x for t in ("<", ">", "$" + "{", "\r", "\n"))
                      for x in (title, body, publisher)), where + " unsafe display")
            for key, value in (("id", aid), ("title", title), ("text", body), ("url", url.rstrip("/"))):
                norm = " ".join(value.casefold().split())
                check(norm not in seen[key], where + " duplicate " + key)
                seen[key].add(norm)
            index[profile, side] += 1
            self.items[aid] = dict(ID=aid, Title=title, Text=body, Date=published,
                                   Topic=PROFILES[profile][1], profile=profile, side=side,
                                   code=f"{side[0]}{index[profile, side]:02}")
        capacities = Counter()
        for n, row in records(files["lists.csv"], "lists.csv", LISTS):
            profile, raw, *ids = row
            where = f"lists.csv row {n}"
            check(profile in PROFILES and re.fullmatch(r"0?[1-9]|[1-9][0-9]", raw),
                  where + " profile or slot")
            slot = int(raw)
            check((profile, slot) not in self.lists, where + " duplicate slot")
            check(len(set(ids)) == 6 and all(i in self.items and self.items[i]["profile"] == profile for i in ids),
                  where + " repeated, unknown or misrouted article")
            self.lists[profile, slot] = tuple(ids)
            capacities[profile] += 1
        self.capacities = {p: capacities[p] for p in PROFILES if capacities[p]}
        for p, cap in self.capacities.items():
            check(all((p, i) in self.lists for i in range(1, cap + 1)), p + " slot gap")
        targets = Counter(itertools.chain.from_iterable(self.lists.values()))
        check(set(targets) == set(self.items), "unscheduled articles")
        for aid, article in self.items.items():
            article["target"] = targets[aid]
        self.counts = dict(profiles=len(capacities), articles=len(self.items),
                           lists=len(self.lists), placements=sum(targets.values()))
        self.manifest = dict(
            release=VERSION, counts=self.counts, capacity=self.capacities,
            article_targets=dict(sorted(targets.items())),
            byline_by_position=list(BYLINES), topic_codes={str(k): v for k, v in TOPICS.items()},
            files={name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        )
        blob = json.dumps(self.manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        self.sha = hashlib.sha256(blob.encode("ascii")).hexdigest()
        self.manifest["sha256"] = self.sha
        if verify:
            check(json.loads((base / "manifest.json").read_text("utf8")) == self.manifest,
                  "material digests, counts or version")

    def fields(self, profile, slot):
        return {
            f"Read_{i:02}_{field}": BYLINES[i - 1] if field == "Author" else self.items[aid][field]
            for i, aid in enumerate(self.lists[profile, slot], 1)
            for field in FIELDS
        }


if __name__ == "__main__":
    pool = Catalog()
    print(pool.version, pool.sha, pool.counts, pool.capacities)
