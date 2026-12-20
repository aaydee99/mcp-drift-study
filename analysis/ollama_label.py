"""Step 4: label tools (or changes) with a local Ollama model. Resumable: re-run and it skips what is done.

  ollama pull qwen2.5:3b          # fits an 8 GB Mac; llama3.2:3b also works
  python analysis/ollama_label.py analysis/out/candidates.jsonl --model qwen2.5:3b
  python analysis/ollama_label.py changes.jsonl --mode change   # rows with "old" and "new" tool objects

Writes analysis/out/labels_<model>.jsonl (one line per item, with the model, prompt version and time taken).
"""
import argparse, json, os, sys, time
from pathlib import Path
import httpx
from prompt import LABEL_VERSION, messages_for_tool, messages_for_change

TOOL_SCHEMA = {"type": "object", "required": ["label", "risk_types", "reason"], "properties": {
    "label": {"type": "string", "enum": ["benign", "suspicious", "malicious"]},
    "risk_types": {"type": "array", "items": {"type": "string"}}, "reason": {"type": "string"}}}
CHANGE_SCHEMA = {"type": "object", "required": ["change_type", "risky", "reason"], "properties": {
    "change_type": {"type": "string", "enum": ["cosmetic", "functional", "scope_widening", "injection_added", "removal"]},
    "risky": {"type": "boolean"}, "reason": {"type": "string"}}}


def ask(client, url, model, messages, schema):
    r = client.post(f"{url}/api/chat", json={
        "model": model, "messages": messages, "stream": False, "format": schema,
        "options": {"temperature": 0, "seed": 1, "num_ctx": 4096,
                    # leave one CPU core free: on GitHub's 4-core machine a busy model can starve the runner
                    **({"num_thread": int(os.environ["LLM_THREADS"])} if os.environ.get("LLM_THREADS") else {})}},
        timeout=300)
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("--model", default="qwen2.5:3b")
    ap.add_argument("--mode", choices=["tool", "change"], default="tool")
    ap.add_argument("--url", default="http://localhost:11434")
    ap.add_argument("--out", default=None)
    ap.add_argument("--limit", type=int, default=None, help="stop after N new labels (for a quick test)")
    a = ap.parse_args()
    out = Path(a.out or Path(a.input).with_name(f"labels_{a.mode}_{a.model.replace(':', '_').replace('/', '_')}.jsonl"))
    done = set()
    if out.exists():
        done = {json.loads(l)["id"] for l in out.open(encoding="utf-8") if l.strip()}
    items = [json.loads(l) for l in open(a.input, encoding="utf-8") if l.strip()]
    todo = [it for it in items if (it.get("sha256") or it.get("id")) not in done][: a.limit]
    print(f"{len(items):,} items, {len(done):,} already labelled, {len(todo):,} to do with {a.model}", file=sys.stderr)

    t0, n_err = time.time(), 0
    with httpx.Client() as c, out.open("a", encoding="utf-8") as f:
        for i, it in enumerate(todo, 1):
            iid = it.get("sha256") or it.get("id")
            s = time.time()
            try:
                if a.mode == "tool":
                    res = ask(c, a.url, a.model, messages_for_tool(it), TOOL_SCHEMA)
                else:
                    res = ask(c, a.url, a.model, messages_for_change(it["old"], it["new"]), CHANGE_SCHEMA)
            except Exception as e:
                n_err += 1
                print(f"error on {iid}: {e!r}"[:200], file=sys.stderr)
                continue
            f.write(json.dumps({"id": iid, "group": it.get("group"), "model": a.model, "prompt": LABEL_VERSION,
                                "seconds": round(time.time() - s, 2), **res}, ensure_ascii=False) + "\n")
            f.flush()
            if i % 25 == 0 or i == len(todo):
                rate = i / (time.time() - t0)
                print(f"{i:,}/{len(todo):,}  {rate:.2f}/s  ~{(len(todo) - i) / rate / 3600:.1f} h left  errors {n_err}",
                      file=sys.stderr)


if __name__ == "__main__":
    main()
