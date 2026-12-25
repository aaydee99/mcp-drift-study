"""The edit-labelling model: build the pool of edits, train, evaluate, predict.

  # 1. collect every unique edit (old -> new definition) from the processed store
  python analysis/edit_model/model.py pool --store processed --out analysis/edit_model/pool.jsonl.gz

  # 2. train on labelled edits (CSV: id, change_type, risky [, source]); prints 5-fold cross-validation
  python analysis/edit_model/model.py train --pool analysis/edit_model/pool.jsonl.gz \
      --labels analysis/edit_model/labels_train.csv --out analysis/edit_model/model.joblib

  # 3. check against your independent hand labels (never used for training)
  python analysis/edit_model/model.py test --model analysis/edit_model/model.joblib \
      --pool analysis/edit_model/pool.jsonl.gz --labels analysis/out/hand_changes.csv

  # 4. pick the next edits for you to label (the ones the model is least sure about)
  python analysis/edit_model/model.py batch --pool analysis/edit_model/pool.jsonl.gz --n 100
     then open analysis/edit_model/label_tool.html, load to_label.csv, label, download, and add the rows to labels_train.csv

  # 5. label edits (writes the same label file Llama used to write)
  python analysis/edit_model/model.py predict --model analysis/edit_model/model.joblib --store processed

Two models are trained: one for the change type (cosmetic, functional, scope_widening,
injection_added, removal) and one for risky yes/no. Both are logistic regression on
TF-IDF of the added/removed words plus the rule counts. An edit is called risky when the
deterministic risk rule fires OR the risky model is at least 70% sure (risky edits are rare,
so the rule carries most of the recall; see features.risk_rule). Logistic regression is used on purpose:
fast on a normal CPU, deterministic, and its weights can be read and reported.
"""
import argparse, csv, gzip, hashlib, json, sys, time
from collections import Counter
from pathlib import Path

import joblib
import numpy as np
from scipy.sparse import hstack, csr_matrix
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import classification_report, cohen_kappa_score, precision_recall_fscore_support
from sklearn.model_selection import StratifiedKFold, GroupKFold
from sklearn.preprocessing import StandardScaler

sys.path.insert(0, str(Path(__file__).resolve().parent))
from features import edit_features, risk_rule, rule_type  # noqa: E402

TYPES = ["cosmetic", "functional", "scope_widening", "injection_added", "removal"]
VERSION = "edit-model-v3"
# Risky = the rule alone. On the 745 labels the model's own risky calls above 0.7 added 13 flags and 0 real
# risky edits, so they now only send an edit to hand review (needs_review) instead of labelling it risky.
RISKY_P = 1.01
REVIEW_P = 0.4


def jl(p):
    p = Path(p)
    if not p.exists():
        return []
    with gzip.open(p, "rt", encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def pair_id(old, new):
    return f"{old}>{new}"


# ---------- pool ----------
def cmd_pool(a):
    S = Path(a.store)
    changes = jl(S / "changes.jsonl.gz")
    need = {c["old_sha256"] for c in changes} | {c["new_sha256"] for c in changes}
    defs = {}
    with gzip.open(S / "definitions.jsonl.gz", "rt", encoding="utf-8") as f:
        for line in f:
            i = line.find('"sha256": "')
            if line[i + 11:i + 75] in need:
                d = json.loads(line)
                defs[d["sha256"]] = d
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from noise import classify
    seen, n_copies, rows = set(), Counter(), []
    for c in changes:
        n_copies[pair_id(c["old_sha256"], c["new_sha256"])] += 1
    for c in changes:
        pid = pair_id(c["old_sha256"], c["new_sha256"])
        if pid in seen or c["old_sha256"] not in defs or c["new_sha256"] not in defs:
            continue
        seen.add(pid)
        o, n = defs[c["old_sha256"]], defs[c["new_sha256"]]
        noise = classify(o["description"], o["input_schema"], n["description"], n["input_schema"])
        f = edit_features(o["description"], o["input_schema"], n["description"], n["input_schema"])
        rows.append({"pair": pid, "server": c["server"], "tool": c["tool"], "day": c["day"], "copies": n_copies[pid],
                     "noise": noise, "old_description": o["description"], "new_description": n["description"],
                     "old_schema": o["input_schema"], "new_schema": n["input_schema"], **f})
    with gzip.open(a.out, "wt", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"{len(rows):,} unique edits ({sum(r['noise'] == 'numeric_only' for r in rows):,} numeric-only) -> {a.out}")


# ---------- shared ----------
def load_labels(path):
    out = {}
    for r in csv.DictReader(open(path, encoding="utf-8")):
        t = (r.get("change_type") or r.get("my_change_type") or "").strip().lower()
        k = (r.get("risky") or r.get("my_risky") or "").strip().lower()
        pid = r.get("pair") or r.get("id")
        if t in TYPES and k in ("yes", "no", "true", "false"):
            out[pid] = (t, k in ("yes", "true"))
    return out


def matrices(rows, vec=None, scaler=None, keys=None):
    texts = [r["text"] for r in rows]
    keys = keys or sorted(rows[0]["nums"])
    nums = np.array([[r["nums"][k] for k in keys] for r in rows], dtype=float)
    nums = np.log1p(np.clip(nums, 0, None))
    if vec is None:
        vec = TfidfVectorizer(token_pattern=r"\S+", ngram_range=(1, 2), min_df=2, max_features=50000, sublinear_tf=True)
        scaler = StandardScaler()
        X = hstack([vec.fit_transform(texts), csr_matrix(scaler.fit_transform(nums))]).tocsr()
    else:
        X = hstack([vec.transform(texts), csr_matrix(scaler.transform(nums))]).tocsr()
    return X, vec, scaler, keys


def new_clf():
    return LogisticRegression(max_iter=3000, class_weight="balanced", C=2.0, random_state=0)


def report(y_true_t, y_pred_t, y_true_r, y_pred_r, title):
    print(f"\n=== {title} ===")
    print(f"change type: accuracy {np.mean(np.array(y_true_t) == np.array(y_pred_t)):.3f}  "
          f"Cohen's kappa {cohen_kappa_score(y_true_t, y_pred_t):.3f}")
    print(classification_report(y_true_t, y_pred_t, labels=TYPES, zero_division=0))
    p, r, f, _ = precision_recall_fscore_support(y_true_r, y_pred_r, average="binary", zero_division=0)
    print(f"risky: precision {p:.3f}  recall {r:.3f}  F1 {f:.3f}  "
          f"(risky in data: {sum(y_true_r)} of {len(y_true_r)})")
    return {"kappa": cohen_kappa_score(y_true_t, y_pred_t), "risky_precision": p, "risky_recall": r, "risky_f1": f}


def policy_report(rows, yt, yr, ptp, pp):
    d = [decide(r, q, p) for r, q, p in zip(rows, ptp, pp)]
    print("\n=== labelling policy (auto labels only; the rest go to hand review) ===")
    out = {}
    for t in TYPES:
        m = [(lab == t and auto) for lab, auto, _ in d]
        n = sum(m); tp = sum(1 for mm, y in zip(m, yt) if mm and y == t); tot = sum(1 for y in yt if y == t)
        out[t] = {"precision": tp / n if n else None, "recall": tp / tot if tot else None, "auto": n}
        print(f"  {t:16s} precision {tp / n if n else float('nan'):.2f}  recall {tp / tot:.2f}  auto-labelled {n}")
    for lvl in ("risky", "candidate"):
        m = [x[2] == lvl for x in d]; n = sum(m); tp = sum(1 for mm, y in zip(m, yr) if mm and y)
        out[lvl] = {"precision": tp / n if n else None, "recall": tp / sum(yr), "n": n}
        print(f"  {lvl:16s} precision {tp / n if n else float('nan'):.2f}  recall {tp / sum(yr):.2f}  n {n}")
    auto = sum(1 for x in d if x[1])
    print(f"  coverage: {auto} of {len(d)} edits labelled automatically ({auto / len(d):.0%}), the rest to review")
    out["coverage"] = auto / len(d)
    return out


# ---------- train ----------
def cmd_train(a):
    pool = {r["pair"]: r for r in jl(a.pool)}
    labels = load_labels(a.labels)
    rows = [pool[p] for p in labels if p in pool]
    yt = np.array([labels[r["pair"]][0] for r in rows]); yr = np.array([labels[r["pair"]][1] for r in rows])
    print(f"training examples: {len(rows)}  types: {dict(Counter(yt))}  risky: {int(yr.sum())}")
    # 5-fold cross-validation (estimate only; the final test is your hand labels)
    # Folds are split by SERVER, so the model is always scored on servers it never saw. Splitting at random
    # lets copies of the same template land on both sides and makes the scores look far too good.
    # Extra examples (exact-test and synthetic) go into training folds only, never into the scored folds.
    ex_rows, ex_t, ex_r = [], [], []
    expool = {}
    for ep in (a.extra_pool or []):
        expool.update({r["pair"]: r for r in jl(ep)})
    for el in (a.extra_labels or []):
        for pid, (t, k) in load_labels(el).items():
            r = pool.get(pid) or expool.get(pid)
            if r is not None and pid not in labels:
                ex_rows.append(r); ex_t.append(t); ex_r.append(k)
    ex_t, ex_r = np.array(ex_t, dtype=object), np.array(ex_r, dtype=bool)
    if ex_rows:
        print(f"extra training-only examples: {len(ex_rows)}  types: {dict(Counter(ex_t))}")
    groups = [r["server"] for r in rows]
    k = min(5, len(set(groups)))
    if k >= 2:
        pt, pp = np.empty(len(rows), dtype=object), np.zeros(len(rows))
        ptp = [None] * len(rows)
        for tr, te in GroupKFold(k).split(rows, yt, groups):
            X, vec, sc, keys = matrices([rows[i] for i in tr] + ex_rows)
            Xte, *_ = matrices([rows[i] for i in te], vec, sc, keys)
            ytt = np.concatenate([yt[tr].astype(object), ex_t]); yrr = np.concatenate([yr[tr], ex_r])
            tc = new_clf().fit(X, ytt); q = tc.predict_proba(Xte)
            for i, qi in zip(te, q):
                ptp[i] = dict(zip(tc.classes_, map(float, qi)))
            pt[te] = [rule_type(rows[i]) or p for i, p in zip(te, tc.predict(Xte))]
            if len(set(yrr)) > 1:
                clf = new_clf().fit(X, yrr)
                pp[te] = clf.predict_proba(Xte)[:, list(clf.classes_).index(True)]
        pr = np.array([risk_rule(r) or p >= RISKY_P for r, p in zip(rows, pp)])
        cv = report(list(yt), list(pt), list(yr), list(pr), f"{k}-fold cross-validation by server (rule + model for risky)")
        cv["policy"] = policy_report(rows, yt, yr, ptp, pp)
    else:
        cv = {}
        print("too few examples of some type for cross-validation")
    X, vec, sc, keys = matrices(rows + ex_rows)
    yt_all = np.concatenate([yt.astype(object), ex_t]); yr_all = np.concatenate([yr, ex_r])
    m = {"version": VERSION, "vec": vec, "scaler": sc, "keys": keys,
         "type_clf": new_clf().fit(X, yt_all), "risky_clf": new_clf().fit(X, yr_all), "extra_examples": len(ex_rows),
         "trained_on": len(rows), "labels_sha256": hashlib.sha256(open(a.labels, "rb").read()).hexdigest()[:16],
         "trained_at": time.strftime("%Y-%m-%d %H:%M"), "cv": cv}
    joblib.dump(m, a.out)
    # the words that push most towards "risky", for the paper and for sanity
    names = list(vec.get_feature_names_out()) + keys
    w = m["risky_clf"].coef_[0]
    top = [names[i] for i in np.argsort(w)[-25:][::-1]]
    print("\nstrongest signs of risky:", ", ".join(top))
    json.dump({k: v for k, v in m.items() if k in ("version", "trained_on", "labels_sha256", "trained_at", "cv")} |
              {"top_risky_features": top}, open(Path(a.out).with_suffix(".card.json"), "w"), indent=2, default=float)
    print(f"\nsaved {a.out}")


# ---------- predict ----------
# ---------- labelling policy: give a label only where it is reliable ----------
# Gates chosen in cross-validation by server so each auto label is at least 75% precise (a margin above 70%).
# Anything outside a gate keeps its best guess but is sent to hand review instead of being counted as labelled.
def decide(row, probs, p_risky):
    """probs: {type: probability}. Returns (label, auto, risky_level) with risky_level in risky/candidate/no."""
    n = row["nums"]; rt = rule_type(row); S = n["f_risk_score"]
    guess = rt or max(probs, key=probs.get)
    if guess == "injection_added":
        auto = rt == "injection_added" and S >= 2
    elif guess == "cosmetic":
        auto = (probs.get("cosmetic", 0) >= 0.6 and n["f_edit_ratio"] >= 0.85 and n["f_jaccard"] >= 0.8
                and not n["params_added"] and not n["params_removed"]) or bool(n.get("f_cosmetic"))
    elif guess == "scope_widening":
        auto = False          # too few labelled examples for a reliable automatic label yet
    elif guess == "removal":
        auto = probs.get("removal", 0) >= 0.6
    else:                     # functional
        auto = probs.get(guess, 0) >= 0.5 or rt == guess
    if risk_rule(row):
        level = "risky" if S >= 3 else "candidate"
    else:
        level = "no"
    return guess, bool(auto), level


def predict_rows(m, rows):
    X, *_ = matrices(rows, m["vec"], m["scaler"], m["keys"])
    pt = m["type_clf"].predict_proba(X); cls = m["type_clf"].classes_
    pr = m["risky_clf"].predict_proba(X)[:, list(m["risky_clf"].classes_).index(True)]
    out = []
    for i in range(len(rows)):
        probs = dict(zip(cls, map(float, pt[i])))
        lab, auto, level = decide(rows[i], probs, float(pr[i]))
        out.append((lab, probs.get(lab, 1.0), level != "no", float(pr[i]), auto, level))
    return out


def cmd_test(a):
    m = joblib.load(a.model)
    pool = {r["pair"]: r for r in jl(a.pool)}
    sheet = list(csv.DictReader(open(a.labels, encoding="utf-8")))
    labels = {}
    for r in sheet:  # hand sheets use 'id' = server|tool|old|new
        pid = r.get("pair") or (pair_id(*r["id"].split("|")[2:4]) if r.get("id", "").count("|") >= 3 else r.get("id"))
        t, k = (r.get("my_change_type") or r.get("change_type") or "").strip().lower(), (r.get("my_risky") or r.get("risky") or "").strip().lower()
        if pid in pool and t in TYPES and k in ("yes", "no", "true", "false"):
            labels[pid] = (t, k in ("yes", "true"))
    rows = [pool[p] for p in labels]
    pred = predict_rows(m, rows)
    report([labels[r["pair"]][0] for r in rows], [p[0] for p in pred],
           [labels[r["pair"]][1] for r in rows], [p[2] for p in pred], f"test on {len(rows)} independent labels")


def cmd_predict(a):
    """Labels every unlabelled, non-numeric edit in the store; writes labels_changes.jsonl.gz like Llama did."""
    S = Path(a.store)
    m = joblib.load(a.model)
    pool_rows = jl(a.pool) if a.pool else None
    if pool_rows is None:
        tmp = S / "_pool.jsonl.gz"
        cmd_pool(argparse.Namespace(store=a.store, out=tmp)); pool_rows = jl(tmp); tmp.unlink()
    done = {r["id"] for r in jl(S / "labels_changes.jsonl.gz")}
    changes = [c for c in jl(S / "changes.jsonl.gz") if c["id"] not in done]
    by_pair = {}
    for c in changes:
        by_pair.setdefault(pair_id(c["old_sha256"], c["new_sha256"]), []).append(c)
    rows = [r for r in pool_rows if r["pair"] in by_pair and r["noise"] != "numeric_only"]
    out, review = [], 0
    if rows:
        for r, (t, pt, k, pk, auto, level) in zip(rows, predict_rows(m, rows)):
            unsure = (not auto) or level == "candidate"
            review += unsure
            for c in by_pair[r["pair"]]:
                out.append({"id": c["id"], "model": m["version"], "prompt": m["labels_sha256"], "change_type": t,
                            "risky": level == "risky", "risky_level": level, "p_type": round(pt, 4), "p_risky": round(pk, 4), "needs_review": unsure,
                            "reason": "model"})
    with gzip.open(S / "labels_changes.jsonl.gz", "at", encoding="utf-8") as f:
        for r in out:
            f.write(json.dumps(r) + "\n")
    print(f"labelled {len(out):,} changes ({len(rows):,} unique edits); {review:,} edits marked needs_review")


def cmd_batch(a):
    """A batch of edits for YOU to label next (active learning): the ones the model is least sure about,
    at most 3 per server, never ones already labelled. Open the CSV in label_tool.html."""
    pool = [r for r in jl(a.pool) if r["noise"] != "numeric_only"]
    done = set(load_labels(a.labels)) if Path(a.labels).exists() else set()
    rows = [r for r in pool if r["pair"] not in done]
    if Path(a.model).exists():
        m = joblib.load(a.model)
        pred = predict_rows(m, rows)
        score = [min(p[1], abs(p[3] - 0.5) * 2) for p in pred]  # low = unsure
        order = np.argsort(score)
    else:
        order = np.random.RandomState(0).permutation(len(rows))
    per, out = Counter(), []
    for i in order:
        r = rows[i]
        if per[r["server"]] < 3:
            per[r["server"]] += 1
            out.append(r)
        if len(out) >= a.n:
            break
    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["pair", "server", "tool", "old_description", "new_description", "removed_words", "added_words",
                    "params_added", "params_removed", "change_type", "risky", "notes"])
        for r in out:
            w.writerow([r["pair"], r["server"], r["tool"], r["old_description"], r["new_description"], r["removed"],
                        r["added"], ";".join(r["params_added"]), ";".join(r["params_removed"]), "", "", ""])
    print(f"wrote {len(out)} edits to label -> {a.out}")


def cmd_add(a):
    """Add the rows you labelled in label_tool.html to the training labels (later rows win)."""
    have = {}
    if Path(a.labels).exists():
        for r in csv.DictReader(open(a.labels, encoding="utf-8")):
            have[r["pair"]] = r
    n = 0
    for r in csv.DictReader(open(a.src, encoding="utf-8")):
        t, k = (r.get("change_type") or "").strip(), (r.get("risky") or "").strip().lower()
        if r.get("pair") and t in TYPES and k in ("yes", "no"):
            have[r["pair"]] = {"pair": r["pair"], "change_type": t, "risky": k, "source": a.source}
            n += 1
    with open(a.labels, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["pair", "change_type", "risky", "source"])
        w.writeheader(); w.writerows(have.values())
    print(f"added {n} labels; {len(have)} training labels in total -> {a.labels}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("pool"); p.add_argument("--store", default="processed"); p.add_argument("--out", default="analysis/edit_model/pool.jsonl.gz")
    p = sp.add_parser("train"); p.add_argument("--pool", required=True); p.add_argument("--labels", required=True)
    p.add_argument("--out", default="analysis/edit_model/model.joblib")
    p.add_argument("--extra-pool", action="append"); p.add_argument("--extra-labels", action="append")
    p = sp.add_parser("test"); p.add_argument("--model", required=True); p.add_argument("--pool", required=True); p.add_argument("--labels", required=True)
    p = sp.add_parser("predict"); p.add_argument("--model", default="analysis/edit_model/model.joblib")
    p.add_argument("--store", default="processed"); p.add_argument("--pool", default=None)
    p.add_argument("--min-conf", type=float, default=0.6)
    p = sp.add_parser("batch"); p.add_argument("--pool", required=True); p.add_argument("--n", type=int, default=100)
    p.add_argument("--model", default="analysis/edit_model/model.joblib")
    p.add_argument("--labels", default="analysis/edit_model/labels_train.csv")
    p.add_argument("--out", default="analysis/edit_model/to_label.csv")
    p = sp.add_parser("add"); p.add_argument("src"); p.add_argument("--labels", default="analysis/edit_model/labels_train.csv")
    p.add_argument("--source", default="human")
    a = ap.parse_args()
    {"add": cmd_add, "pool": cmd_pool, "train": cmd_train, "test": cmd_test, "predict": cmd_predict, "batch": cmd_batch}[a.cmd](a)
