"""Local build step. Freeze an approved input pair before creating a new run."""

import json
from collections import Counter
from materials import ROOT, Catalog


def freeze(root=ROOT):
    pool = Catalog(root, verify=False)
    target = root / "manifest.json"
    material = json.dumps(pool.manifest, indent=2, ensure_ascii=True) + "\n"
    if not target.exists() or target.read_text("utf-8") != material:
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(material, encoding="utf-8", newline="\n")
        tmp.replace(target)
    return Catalog(root)


if __name__ == "__main__":
    pool = freeze()
    print(pool.version, pool.sha, pool.counts)
    for p, n in pool.capacities.items():
        counts = Counter(a["target"] for a in pool.items.values() if a["profile"] == p)
        blends = Counter(tuple(sorted(Counter(pool.items[i]["side"] for i in pool.lists[p, j]).items()))
                         for j in range(1, n + 1))
        print(p, n, "slots. Ratings per article:", dict(counts), "List compositions:", dict(blends))
