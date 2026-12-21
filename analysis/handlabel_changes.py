"""Make the 300-change hand-label sheet for Paper 1, and check Llama against it.

Step 1, make the sheet (Llama's labels are hidden so they cannot sway you):
  python analysis/handlabel_changes.py sheet processed/research_changes.csv.gz --n 300

  Open analysis/out/hand_changes.csv in Excel or Google Sheets. For each row read old_description
  and new_description, then fill:
    my_change_type : cosmetic / functional / scope_widening / injection_added / removal
    my_risky       : yes / no
    notes          : optional, one line on why
  Use the codebook on Confluence page 4a. Label in sittings of about 50 so you stay consistent.

Step 2, compare with Llama (prints kappa, precision, recall, F1 and the stratified risky share):
  python analysis/handlabel_changes.py check processed/research_changes.csv.gz analysis/out/hand_changes.csv
"""
import argparse, csv, gzip, math, random
from collections import Counter, defaultdict

TYPES = ["cosmetic", "functional", "scope_widening", "injection_added", "removal"]


def read_changes(path):
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["id"] = f'{r["server"]}|{r["tool"]}|{r["old_sha256"]}|{r["new_sha256"]}'
        r["stratum"] = "llama_risky" if str(r["llama_risky"]).lower() == "true" else (r["llama_change_type"] or "unlabelled")
    return [r for r in rows if r["llama_change_type"]]


def kappa(a, b):
    n = len(a)
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in set(ca) | set(cb)) / (n * n)
    return (po - pe) / (1 - pe) if pe < 1 else 1.0


def wilson(k, n, z=1.96):
    if n == 0:
        return float("nan"), float("nan")
    p = k / n
    c = (p + z * z / (2 * n)) / (1 + z * z / n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return c - h, c + h


def sheet(a):
    rows = read_changes(a.changes)
    by = defaultdict(list)
    for r in rows:
        by[r["stratum"]].append(r)
    rnd = random.Random(a.seed)
    per = a.n // len(by)
    pick = []
    for s, items in by.items():
        rnd.shuffle(items)
        pick += items[:per]
    rnd.shuffle(pick)
    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "stratum", "day", "server", "tool", "old_description", "new_description",
                    "my_change_type", "my_risky", "notes"])
        for r in pick:
            w.writerow([r["id"], r["stratum"], r["day"], r["server"], r["tool"],
                        r["old_description"], r["new_description"], "", "", ""])
    print(f"wrote {len(pick)} changes to {a.out}; strata: " + ", ".join(f"{s} {min(per, len(v))}" for s, v in by.items()))


def check(a):
    rows = {r["id"]: r for r in read_changes(a.changes)}
    hand = [h for h in csv.DictReader(open(a.sheet, encoding="utf-8")) if h["my_change_type"].strip() and h["id"] in rows]
    n = len(hand)
    me = [h["my_change_type"].strip() for h in hand]
    ll = [rows[h["id"]]["llama_change_type"] for h in hand]
    print(f"labelled: {n}")
    print(f"change type agreement: {sum(x == y for x, y in zip(me, ll)) / n:.3f}   Cohen's kappa: {kappa(me, ll):.3f}")
    tp = fp = fn = tn = 0
    for h in hand:
        m = h["my_risky"].strip().lower() == "yes"
        l = str(rows[h["id"]]["llama_risky"]).lower() == "true"
        tp += m and l; fp += l and not m; fn += m and not l; tn += not m and not l
    p = tp / (tp + fp) if tp + fp else float("nan")
    r = tp / (tp + fn) if tp + fn else float("nan")
    print(f"risky: TP {tp} FP {fp} FN {fn} TN {tn}   precision {p:.3f}  recall {r:.3f}  F1 {2*p*r/(p+r) if p+r else float('nan'):.3f}")
    # stratified estimate of the real risky share across ALL changes
    N = Counter(x["stratum"] for x in rows.values())
    tot = sum(N.values())
    est = var = 0.0
    for s, Ns in N.items():
        hs = [h for h in hand if h["stratum"] == s]
        if not hs:
            continue
        ph = sum(h["my_risky"].strip().lower() == "yes" for h in hs) / len(hs)
        W = Ns / tot
        est += W * ph
        var += W * W * ph * (1 - ph) / len(hs)
    se = math.sqrt(var)
    print(f"risky share, all changes (stratified): {est:.4f}  95% CI {max(0, est - 1.96 * se):.4f} to {est + 1.96 * se:.4f}")
    k = sum(h["my_risky"].strip().lower() == "yes" for h in hand)
    lo, hi = wilson(k, n)
    print(f"risky share inside the sample only: {k}/{n}  Wilson {lo:.3f} to {hi:.3f} (biased upward on purpose; report the stratified one)")


ap = argparse.ArgumentParser()
sp = ap.add_subparsers(dest="cmd", required=True)
s1 = sp.add_parser("sheet"); s1.add_argument("changes"); s1.add_argument("--n", type=int, default=300)
s1.add_argument("--out", default="analysis/out/hand_changes.csv"); s1.add_argument("--seed", type=int, default=11)
s2 = sp.add_parser("check"); s2.add_argument("changes"); s2.add_argument("sheet")
a = ap.parse_args()
sheet(a) if a.cmd == "sheet" else check(a)
