import sys, gzip, json, joblib, collections as C
sys.path.insert(0, "/home/claude/mcp-drift-study/analysis/edit_model")
from model import jl, predict_rows
pool = list(jl("/home/claude/processed/pool.jsonl.gz"))
m = joblib.load("/home/claude/mcp-drift-study/analysis/edit_model/model.joblib")
out = {}
real = [r for r in pool if r["noise"] != "numeric_only"]
for i in range(0, len(real), 5000):
    part = real[i:i + 5000]
    for r, (t, p, k, pk, auto, level) in zip(part, predict_rows(m, part)):
        out[r["pair"]] = {"type": t, "auto": auto, "level": level}
for r in pool:
    if r["noise"] == "numeric_only":
        out[r["pair"]] = {"type": "numeric_only", "auto": True, "level": "no"}
with gzip.open("/home/claude/analysis/labels_v4.jsonl.gz", "wt") as f:
    for p, v in out.items(): f.write(json.dumps({"pair": p, **v}) + "\n")
print(len(out), C.Counter(v["type"] for v in out.values()), C.Counter(v["level"] for v in out.values()),
      "auto", sum(v["auto"] for v in out.values()))
