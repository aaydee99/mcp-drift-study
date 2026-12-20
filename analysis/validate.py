"""Step 5b: check the model's labels against your hand labels. Run this before trusting the model on the rest.

  python analysis/validate.py analysis/out/hand_labels.csv analysis/out/labels_tool_qwen2.5_3b.jsonl

Prints: agreement between you and the second labeller (Cohen's kappa), and how well the model matches
you (accuracy, kappa, and precision/recall for "risky" = suspicious or malicious)."""
import csv, json, sys
from collections import Counter


def kappa(a, b):
    n = len(a)
    if n == 0:
        return float("nan")
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in set(ca) | set(cb)) / (n * n)
    return (po - pe) / (1 - pe) if pe < 1 else 1.0


hand = {r["sha256"]: r for r in csv.DictReader(open(sys.argv[1], encoding="utf-8")) if r["label"].strip()}
model = {}
for l in open(sys.argv[2], encoding="utf-8"):
    r = json.loads(l); model[r["id"]] = r["label"]

two = [(r["label"].strip(), r["label_2"].strip()) for r in hand.values() if r.get("label_2", "").strip()]
if two:
    print(f"human vs human: n={len(two)}  kappa={kappa(*zip(*two)):.3f}  (0.6+ is acceptable, 0.8+ strong)")

pairs = [(hand[h]["label"].strip(), model[h]) for h in hand if h in model]
if not pairs:
    sys.exit("no overlap: label the hand sheet rows with the model first (they come from candidates.jsonl)")
y, p = zip(*pairs)
print(f"model vs you:   n={len(pairs)}  accuracy={sum(a == b for a, b in pairs) / len(pairs):.3f}  kappa={kappa(y, p):.3f}")
risky = lambda x: x in ("suspicious", "malicious")
tp = sum(risky(a) and risky(b) for a, b in pairs); fp = sum(not risky(a) and risky(b) for a, b in pairs)
fn = sum(risky(a) and not risky(b) for a, b in pairs)
print(f"risky: precision={tp / max(tp + fp, 1):.3f}  recall={tp / max(tp + fn, 1):.3f}  (tp={tp} fp={fp} fn={fn})")
print("confusion (you -> model):")
for (a, b), n in sorted(Counter(pairs).items()):
    print(f"  {a:>10} -> {b:<10} {n}")
