"""Step 5a: make a sheet of tools for YOU (and a second person) to label by hand.
Stratified: equal numbers from the strong, weak and control groups, so rare risky tools are not missed.

  python analysis/handlabel_sheet.py analysis/out/candidates.jsonl --n 300

Open hand_labels.csv in Excel/Sheets, fill the 'label' column with benign / suspicious / malicious
(and 'risk_types' if you like). A second labeller fills 'label_2' on the same rows without looking at yours.
"""
import argparse, csv, json, random
from collections import defaultdict

ap = argparse.ArgumentParser()
ap.add_argument("candidates")
ap.add_argument("--n", type=int, default=300)
ap.add_argument("--out", default="analysis/out/hand_labels.csv")
ap.add_argument("--seed", type=int, default=11)
a = ap.parse_args()
by = defaultdict(list)
for l in open(a.candidates, encoding="utf-8"):
    it = json.loads(l); by[it["group"]].append(it)
rnd = random.Random(a.seed)
rows = []
for g, items in by.items():
    rnd.shuffle(items)
    rows += items[: a.n // len(by)]
rnd.shuffle(rows)
with open(a.out, "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["sha256", "group", "tool", "server", "description", "input_schema", "label", "risk_types", "label_2", "notes"])
    for r in rows:
        w.writerow([r["sha256"], r["group"], r["tool"], r["server"], r["description"][:3000],
                    json.dumps(r["input_schema"])[:3000], "", "", "", ""])
print(f"wrote {len(rows)} rows to {a.out}")
