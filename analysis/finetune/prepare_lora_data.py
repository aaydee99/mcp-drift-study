"""OPTIONAL: only if validate.py shows the model is not accurate enough (e.g. kappa below about 0.6).
Turns your hand labels into training files for a LoRA fine-tune with Apple's MLX on a Mac.

  python analysis/finetune/prepare_lora_data.py analysis/out/hand_labels.csv analysis/out/candidates.jsonl

Writes analysis/finetune/data/train.jsonl and valid.jsonl (80/20 split). Keep a separate test set of
hand labels that the model never trains on, or your accuracy numbers will be inflated.
"""
import csv, json, random, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from prompt import messages_for_tool

hand = [r for r in csv.DictReader(open(sys.argv[1], encoding="utf-8")) if r["label"].strip()]
cand = {json.loads(l)["sha256"]: json.loads(l) for l in open(sys.argv[2], encoding="utf-8")}
ex = []
for r in hand:
    t = cand.get(r["sha256"])
    if not t:
        continue
    answer = {"label": r["label"].strip(),
              "risk_types": [x.strip() for x in r.get("risk_types", "").split(";") if x.strip()] or ["none"],
              "reason": (r.get("notes") or "").strip() or "Labelled by hand."}
    msgs = messages_for_tool(t) + [{"role": "assistant", "content": json.dumps(answer)}]
    ex.append({"messages": msgs})
random.Random(3).shuffle(ex)
cut = int(len(ex) * 0.8)
out = Path(__file__).parent / "data"
out.mkdir(exist_ok=True)
for name, part in (("train", ex[:cut]), ("valid", ex[cut:])):
    with open(out / f"{name}.jsonl", "w", encoding="utf-8") as f:
        for e in part:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
print(f"train={cut} valid={len(ex) - cut} -> {out}")
