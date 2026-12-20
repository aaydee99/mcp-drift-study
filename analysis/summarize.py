"""Step 6: the day-1 tables for the paper, with 95% Wilson confidence intervals.

  python analysis/summarize.py analysis/out/unique_tools.csv.gz [analysis/out/labels_tool_<model>.jsonl]
"""
import csv, gzip, json, math, sys
from collections import Counter


def wilson(k, n, z=1.96):
    if n == 0:
        return (float("nan"),) * 3
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return p, c - h, c + h


rows = list(csv.DictReader(gzip.open(sys.argv[1], "rt", encoding="utf-8")))
n = len(rows)
total = sum(int(r["copies"]) for r in rows)
print(f"Tool rows: {total:,}   unique definitions: {n:,}   copies/forks: {100 * (1 - n / total):.1f}%\n")
print(f"{'feature (share of unique tools)':<34}{'count':>9}{'%':>8}{'95% CI':>18}")
for col in ["agent_directive", "secret_access", "exfil_hint", "code_exec", "cross_tool", "zero_width", "strong_flag", "rule_flagged"]:
    k = sum(r[col] == "True" for r in rows)
    p, lo, hi = wilson(k, n)
    print(f"{col:<34}{k:>9,}{100 * p:>7.2f}%   [{100 * lo:.2f}, {100 * hi:.2f}]")
k = sum(bool(r["risky_params"]) for r in rows)
p, lo, hi = wilson(k, n)
print(f"{'has a risky-named parameter':<34}{k:>9,}{100 * p:>7.2f}%   [{100 * lo:.2f}, {100 * hi:.2f}]")

if len(sys.argv) > 2:
    labs = [json.loads(l) for l in open(sys.argv[2], encoding="utf-8")]
    print("\nModel labels by group (share of that group):")
    by = {}
    for l in labs:
        by.setdefault(l.get("group"), Counter())[l["label"]] += 1
    for g, c in by.items():
        m = sum(c.values())
        print(f"  {g:<8} n={m:<6} " + "  ".join(f"{k}={100 * v / m:.1f}%" for k, v in c.most_common()))
    print("Note: control is a random sample of unflagged tools, so its 'malicious' share estimates what the rules miss.")
