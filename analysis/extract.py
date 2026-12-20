"""Step 1-3: load a day's tools file, keep one row per unique definition, add rule features.

  python analysis/extract.py tools_remote_2026-12-20.jsonl.gz --out analysis/out

Writes:
  unique_tools.csv.gz  one row per unique tool definition (hash), with copy count and features
  candidates.jsonl     tools to label with Ollama: every rule-flagged one + a random sample
"""
import argparse, ast, csv, gzip, json, random, sys
from collections import Counter, defaultdict
from pathlib import Path
from rules import features


def parse_schema(s):
    if isinstance(s, dict):
        return s
    try:
        return json.loads(s)
    except Exception:
        try:
            return ast.literal_eval(s)  # older crawler rows stored the schema as a Python repr
        except Exception:
            return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tools_file")
    ap.add_argument("--out", default="analysis/out")
    ap.add_argument("--weak", type=int, default=2000, help="random tools flagged only by the weak secret_access rule")
    ap.add_argument("--sample", type=int, default=1000, help="random unflagged tools, as a control group")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)

    first, copies, servers = {}, Counter(), defaultdict(set)
    with gzip.open(a.tools_file, "rt", encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            h = r.get("sha256")
            if not h:
                continue  # removal events have no definition
            copies[h] += 1
            servers[h].add(r["server_id"])
            first.setdefault(h, r)
    print(f"{sum(copies.values()):,} rows, {len(first):,} unique definitions", file=sys.stderr)

    strong, weak, plain = [], [], []
    with gzip.open(out / "unique_tools.csv.gz", "wt", newline="", encoding="utf-8") as f:
        w = None
        for h, r in first.items():
            schema = parse_schema(r.get("input_schema"))
            feat = features(r.get("description"), schema)
            row = {"sha256": h, "tool": r["tool"], "example_server": r["server_id"],
                   "copies": copies[h], "n_servers": len(servers[h]), **feat}
            if w is None:
                w = csv.DictWriter(f, fieldnames=list(row)); w.writeheader()
            w.writerow(row)
            item = {"sha256": h, "tool": r["tool"], "server": r["server_id"],
                    "description": r.get("description") or "", "input_schema": schema,
                    "group": "strong" if feat["strong_flag"] else ("weak" if feat["rule_flagged"] else "control")}
            (strong if feat["strong_flag"] else weak if feat["rule_flagged"] else plain).append(item)

    rnd = random.Random(a.seed)
    rnd.shuffle(weak); rnd.shuffle(plain)
    cand = strong + weak[: a.weak] + plain[: a.sample]
    flagged = strong + weak
    with open(out / "candidates.jsonl", "w", encoding="utf-8") as f:
        for c in cand:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    n = len(first)
    print(f"rule-flagged: {len(flagged):,} ({100*len(flagged)/n:.1f}%); strong: {len(strong):,}; candidates for Ollama: {len(cand):,} "
          f"(all strong + {min(a.weak, len(weak)):,} weak + {min(a.sample, len(plain)):,} control)", file=sys.stderr)


if __name__ == "__main__":
    main()
