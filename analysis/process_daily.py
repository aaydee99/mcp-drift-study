"""Daily processing with Llama (via Ollama). Runs after each crawl, in GitHub Actions or on a laptop.

What it does, in order:
 1. Adds the day's tool definitions to a store of every definition ever seen (by hash), so a changed
    tool can be compared with its old version.
 2. Adds rule-based risk features for each new definition.
 3. Labels with Llama: first every CHANGE seen today (old vs new), then a queue of tool definitions
    (all strongly flagged ones, a sample of weakly flagged ones, a random control sample).
    Stops at the time budget; what is left stays queued for the next day.
 4. Writes research-ready files to the output folder:
      research_tools.csv.gz     one row per unique tool definition: features + Llama label (blank if not yet labelled)
      research_changes.csv.gz   one row per tool change: server, tool, dates, old/new text, Llama change type
      research_summary.csv      headline numbers
    plus the working files that carry over between days (definitions, queue, labels).

  python analysis/process_daily.py --tools data/tools/tools_remote_2026-12-20.jsonl.gz --store processed \
      --model llama3.2:3b --minutes 150
"""
import argparse, csv, gzip, json, random, sys, time
from collections import Counter
from pathlib import Path
import httpx

sys.path.insert(0, str(Path(__file__).parent))
from rules import features
from extract import parse_schema
from prompt import LABEL_VERSION, messages_for_tool, messages_for_change
from ollama_label import ask, TOOL_SCHEMA, CHANGE_SCHEMA
from noise import classify


def jl_read(p):
    p = Path(p)
    if not p.exists():
        return []
    with gzip.open(p, "rt", encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def jl_append(p, rows):
    with gzip.open(p, "at", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def jl_write(p, rows):
    tmp = Path(str(p) + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(p)


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tools", default=None, help="the day's tools_remote_*.jsonl.gz (leave out to only work through the queue)")
    ap.add_argument("--changes-only", action="store_true", help="label today's changes but not the tool queue (for slow CPUs)")
    ap.add_argument("--store", default="processed", help="folder for processed files (kept between days)")
    ap.add_argument("--model", default="llama3.2:3b")
    ap.add_argument("--url", default="http://localhost:11434")
    ap.add_argument("--minutes", type=float, default=150, help="time budget for Llama")
    ap.add_argument("--max-changes", type=int, default=400, help="most unique edits sent to Llama per run")
    ap.add_argument("--weak-share", type=float, default=0.08, help="share of weak-only flagged tools to queue")
    ap.add_argument("--control-share", type=float, default=0.004, help="share of unflagged tools to queue as control")
    a = ap.parse_args()
    S = Path(a.store); S.mkdir(parents=True, exist_ok=True)
    day = Path(a.tools).name.split("_")[-1].split(".")[0] if a.tools else time.strftime("%Y-%m-%d")
    rnd = random.Random(day)

    # ---- 1-2. definitions and features
    defs_p, feat_p = S / "definitions.jsonl.gz", S / "features.jsonl.gz"
    known = {d["sha256"] for d in jl_read(defs_p)}
    events = jl_read(a.tools) if a.tools else []
    new_defs, new_feats, queue_add = [], [], []
    for e in events:
        h = e.get("sha256")
        if not h or h in known:
            continue
        known.add(h)
        schema = parse_schema(e.get("input_schema"))
        d = {"sha256": h, "tool": e["tool"], "server": e["server_id"], "first_seen": e["captured_at"],
             "description": e.get("description") or "", "input_schema": schema,
             "extra": e.get("extra") or {}}  # title, annotations, output schema, _meta
        f = {"sha256": h, **features(d["description"], schema)}
        new_defs.append(d); new_feats.append(f)
        group = "strong" if f["strong_flag"] else "weak" if f["rule_flagged"] else "control"
        if group == "strong" or (group == "weak" and rnd.random() < a.weak_share) or \
                (group == "control" and rnd.random() < a.control_share):
            queue_add.append({"sha256": h, "group": group})
    jl_append(defs_p, new_defs); jl_append(feat_p, new_feats); jl_append(S / "queue.jsonl.gz", queue_add)
    log(f"{len(events):,} events today; {len(new_defs):,} new definitions; {len(queue_add):,} added to the Llama queue")

    # ---- changes seen today
    changes = [{"id": f"{e['server_id']}|{e['tool']}|{e['prev_sha256']}>{e['sha256']}", "day": day,
                "server": e["server_id"], "tool": e["tool"], "event": e["event"],
                "old_sha256": e["prev_sha256"], "new_sha256": e["sha256"], "captured_at": e["captured_at"]}
               for e in events if e["event"] == "changed" and e.get("prev_sha256")]
    removed = [e for e in events if e["event"] == "removed"]
    have = {c["id"] for c in jl_read(S / "changes.jsonl.gz")}
    jl_append(S / "changes.jsonl.gz", [c for c in changes if c["id"] not in have])  # safe to re-run a day
    log(f"{len(changes):,} changed tools and {len(removed):,} removed tools today")

    # ---- 3. Llama: changes first, then the tool queue, within the time budget
    flags = {}
    for f in jl_read(feat_p):
        flags[f["sha256"]] = bool(f.get("rule_flagged"))
    feats_new_flag = lambda h: flags.get(h, False)
    defs = {d["sha256"]: d for d in jl_read(defs_p)}
    tl_p, cl_p = S / "labels_tools.jsonl.gz", S / "labels_changes.jsonl.gz"
    tool_done = {r["id"] for r in jl_read(tl_p)}
    change_done = {r["id"] for r in jl_read(cl_p)}
    todo_changes = [c for c in jl_read(S / "changes.jsonl.gz") if c["id"] not in change_done
                    and c["old_sha256"] in defs and c["new_sha256"] in defs]
    seen_q, todo_tools = set(), []
    for q in jl_read(S / "queue.jsonl.gz"):  # strong first, then the rest, oldest first
        if q["sha256"] not in tool_done and q["sha256"] not in seen_q and q["sha256"] in defs:
            seen_q.add(q["sha256"]); todo_tools.append(q)
    todo_tools.sort(key=lambda q: q["group"] != "strong")
    if a.changes_only:
        todo_tools = []
    log(f"Llama to do: {len(todo_changes):,} changes, {len(todo_tools):,} tools; budget {a.minutes:.0f} min")

    # Noise filter: changes where only numbers moved (prices, counters, dates) skip Llama.
    auto, rest = [], []
    for c in todo_changes:
        o, n = defs[c["old_sha256"]], defs[c["new_sha256"]]
        if classify(o["description"], o["input_schema"], n["description"], n["input_schema"]) == "numeric_only":
            auto.append({"id": c["id"], "model": "noise-filter", "prompt": "numeric_only-v1",
                         "change_type": "numeric_only", "risky": False, "reason": "Only numbers changed (price, count, date)."})
        else:
            rest.append(c)
    jl_append(cl_p, auto)
    # The same old->new edit on many copies is labelled once; rule-flagged edits go first.
    pairs = {}
    for c in rest:
        pairs.setdefault((c["old_sha256"], c["new_sha256"]), []).append(c)
    order = sorted(pairs, key=lambda k: (not feats_new_flag(k[1]), -len(pairs[k])))
    log(f"changes: {len(auto):,} numeric-only (no Llama); {len(rest):,} to label as {len(pairs):,} unique edits; "
        f"cap {a.max_changes} per run, the rest wait for the next run or the Mac")
    order = order[: a.max_changes]

    deadline = time.time() + a.minutes * 60
    n_c = n_t = errs = 0
    with httpx.Client() as cl:
        for k in order:
            if time.time() > deadline:
                break
            try:
                res = ask(cl, a.url, a.model, messages_for_change(defs[k[0]], defs[k[1]]), CHANGE_SCHEMA)
                jl_append(cl_p, [{"id": c["id"], "model": a.model, "prompt": LABEL_VERSION, **res} for c in pairs[k]])
                n_c += len(pairs[k])
            except Exception as e:
                errs += 1; log(f"error on change: {e!r}"[:160])
        t0 = time.time()
        buf = []
        for i, q in enumerate(todo_tools, 1):
            if time.time() > deadline:
                break
            s0 = time.time()
            try:
                res = ask(cl, a.url, a.model, messages_for_tool(defs[q["sha256"]]), TOOL_SCHEMA)
                buf.append({"id": q["sha256"], "group": q["group"], "model": a.model, "prompt": LABEL_VERSION,
                            "seconds": round(time.time() - s0, 2), **res}); n_t += 1
            except Exception as e:
                errs += 1; log(f"error on tool: {e!r}"[:160])
            if len(buf) >= 25:
                jl_append(tl_p, buf); buf = []
            if i % 25 == 0:
                r = i / (time.time() - t0)
                log(f"tools {i:,}/{len(todo_tools):,}  {r:.2f}/s  queue left ~{(len(todo_tools) - i) / r / 3600:.1f} h of Llama time")
        jl_append(tl_p, buf)
    left = len(todo_tools) - n_t
    log(f"labelled {n_c:,} changes and {n_t:,} tools ({errs} errors); {left:,} tools still queued for later days")

    # ---- 4. research-ready files
    tl = {r["id"]: r for r in jl_read(tl_p)}
    feats = {f["sha256"]: f for f in jl_read(feat_p)}
    with gzip.open(S / "research_tools.csv.gz", "wt", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        fcols = [k for k in next(iter(feats.values()), {}) if k != "sha256"]
        w.writerow(["sha256", "tool", "server", "first_seen", *fcols, "llama_group", "llama_label", "llama_risk_types",
                    "llama_reason", "description"])
        for h, d in defs.items():
            fe, lb = feats.get(h, {}), tl.get(h, {})
            w.writerow([h, d["tool"], d["server"], d["first_seen"], *[fe.get(k, "") for k in fcols],
                        lb.get("group", ""), lb.get("label", ""), ";".join(lb.get("risk_types", []) or []),
                        lb.get("reason", ""), d["description"][:3000]])
    cls = {r["id"]: r for r in jl_read(cl_p)}
    all_changes = jl_read(S / "changes.jsonl.gz")
    with gzip.open(S / "research_changes.csv.gz", "wt", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["day", "server", "tool", "captured_at", "old_sha256", "new_sha256", "llama_change_type",
                    "llama_risky", "llama_reason", "old_description", "new_description"])
        for c in all_changes:
            lb = cls.get(c["id"], {})
            w.writerow([c["day"], c["server"], c["tool"], c["captured_at"], c["old_sha256"], c["new_sha256"],
                        lb.get("change_type", ""), lb.get("risky", ""), lb.get("reason", ""),
                        defs.get(c["old_sha256"], {}).get("description", "")[:3000],
                        defs.get(c["new_sha256"], {}).get("description", "")[:3000]])
    lab = Counter(r["label"] for r in tl.values())
    ct = Counter(r["change_type"] for r in cls.values())
    today_ct = Counter(cls[c["id"]]["change_type"] for c in changes if c["id"] in cls)
    summary = [("day", day), ("model", a.model), ("unique_definitions_total", len(defs)),
               ("new_definitions_today", len(new_defs)), ("changes_today", len(changes)), ("removed_today", len(removed)),
               ("changes_total", len(all_changes)), ("tools_labelled_total", len(tl)), ("tools_still_queued", left)]
    summary += [(f"label_{k}", v) for k, v in lab.most_common()]
    summary += [(f"change_type_total_{k}", v) for k, v in ct.most_common()]
    summary += [(f"change_type_today_{k}", v) for k, v in today_ct.most_common()]
    with open(S / "research_summary.csv", "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([("measure", "value"), *summary])
    for k, v in summary:
        log(f"summary  {k}: {v}")


if __name__ == "__main__":
    main()
