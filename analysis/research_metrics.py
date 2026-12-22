"""One workbook with every number Paper 1 needs, recomputed after each daily crawl.

Each sheet matches a formula on Confluence page 4a (Paper 1 statistics plan and formula reference):
inputs (k, n, T, durations, tables) sit next to the result, so you can see exactly how each number was made.

Kept between days in the processed store (all small):
  presence.json.gz         server -> first day, last day, days answered          (exposure time T for RQ1)
  tool_life.json.gz        server|tool -> start, last seen, first change, changes (Kaplan-Meier for RQ1)
  prev_snapshot.json.gz    yesterday's server -> {tool: sha256}                   (finding copies for RQ2)
  propagation.jsonl.gz     one row per A->B change and its copies                 (follow rate for RQ2)
  daily_counts.csv         one row per day                                        (trend sheet)

  python analysis/research_metrics.py --day 2026-12-22 --store processed \
      --answered data/tools/answered_remote_2026-12-22.jsonl.gz --state data/state.json.gz \
      --errors data/errors/errors_remote_2026-12-22.jsonl.gz --hand analysis/hand_changes.csv
"""
import argparse, csv, gzip, json, math, random, statistics
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from scipy import stats
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter

Z = 1.96
HARMLESS = {"cosmetic", "functional", "numeric_only"}


# ---------- small helpers ----------
def jl(p):
    if not p:
        return []
    p = Path(p)
    if not p.exists():
        return []
    with gzip.open(p, "rt", encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def jget(p, default):
    p = Path(p)
    if not p.exists():
        return default
    with gzip.open(p, "rt", encoding="utf-8") as f:
        return json.load(f)


def jput(p, obj):
    tmp = Path(str(p) + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(obj, f)
    tmp.replace(p)


def dd(a, b):  # days between two ISO dates
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def wilson(k, n):
    if not n:
        return None, None, None
    p = k / n
    c = (p + Z * Z / (2 * n)) / (1 + Z * Z / n)
    h = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / (1 + Z * Z / n)
    return p, max(0, c - h), min(1, c + h)


def garwood(k, T):
    if not T:
        return None, None, None
    lo = stats.chi2.ppf(0.025, 2 * k) / (2 * T) if k else 0.0
    hi = stats.chi2.ppf(0.975, 2 * k + 2) / (2 * T)
    return k / T, lo, hi


def kaplan_meier(durations, events):
    """Returns rows (t, at_risk, events, censored, S(t)) and the median survival time."""
    by = defaultdict(lambda: [0, 0])
    for d, e in zip(durations, events):
        by[d][0 if e else 1] += 1
    n, S, rows, median = len(durations), 1.0, [], None
    for t in sorted(by):
        ev, ce = by[t]
        if ev:
            S *= 1 - ev / n
        rows.append((t, n, ev, ce, round(S, 5)))
        if median is None and S <= 0.5:
            median = t
        n -= ev + ce
    return rows, median


def logrank(groups):
    """groups: {name: (durations, events)}. Returns chi2, df, p (k-group log-rank)."""
    names = [g for g in groups if groups[g][0]]
    if len(names) < 2:
        return None, None, None
    times = sorted({d for g in names for d, e in zip(*groups[g]) if e})
    k = len(names)
    O = [0.0] * k; E = [0.0] * k
    V = [[0.0] * k for _ in range(k)]
    for t in times:
        n_i = [sum(1 for d in groups[g][0] if d >= t) for g in names]
        d_i = [sum(1 for d, e in zip(*groups[g]) if d == t and e) for g in names]
        n, d = sum(n_i), sum(d_i)
        if n < 2:
            continue
        for i in range(k):
            O[i] += d_i[i]; E[i] += d * n_i[i] / n
            for j in range(k):
                V[i][j] += d * (n - d) / (n - 1) * (n_i[i] / n) * ((1 if i == j else 0) - n_i[j] / n)
    # use the first k-1 groups
    import numpy as np
    o = np.array(O[:-1]) - np.array(E[:-1]); v = np.array([r[:-1] for r in V[:-1]])
    try:
        chi = float(o @ np.linalg.pinv(v) @ o)
    except Exception:
        return None, None, None
    return chi, k - 1, float(stats.chi2.sf(chi, k - 1))


def table_test(tab):
    """2-D list of counts -> (test name, statistic, p, Cramer's V)."""
    import numpy as np
    a = np.array(tab)
    if a.size == 0 or (a.sum(axis=1) == 0).any() or (a.sum(axis=0) == 0).any():
        return "not enough data", None, None, None
    chi, p, dof, exp = stats.chi2_contingency(a, correction=False)
    v = math.sqrt(chi / (a.sum() * (min(a.shape) - 1))) if min(a.shape) > 1 else None
    if a.shape == (2, 2) and (exp < 5).any():
        _, p = stats.fisher_exact(a)
        return "Fisher's exact", None, p, v
    return f"chi-square (df={dof})", chi, p, v


def kappa(a, b):
    n = len(a)
    if not n:
        return None
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in set(ca) | set(cb)) / (n * n)
    return (po - pe) / (1 - pe) if pe < 1 else 1.0


def tertile(values):
    """Cut points for low / medium / high."""
    s = sorted(values)
    if not s:
        return 1, 1
    return s[len(s) // 3], s[2 * len(s) // 3]


# ---------- 1. update the stores that carry over between days ----------
def update_stores(a, S):
    presence = jget(S / "presence.json.gz", {})
    life = jget(S / "tool_life.json.gz", {})
    prev = jget(S / "prev_snapshot.json.gz", None)
    state = jget(a.state, {}).get("tools", {}) if a.state else {}

    # First run: rebuild from the crawler state (first_seen / last_seen) so earlier days are not lost.
    if not presence and state:
        for key, v in state.items():
            src, server, tool = key.split("|", 2)
            if src != "remote":
                continue
            f, l = v["first_seen"][:10], v["last_seen"][:10]
            p = presence.setdefault(server, {"first": f, "last": l, "days": 0})
            p["first"], p["last"] = min(p["first"], f), max(p["last"], l)
            life.setdefault(f"{server}|{tool}", {"start": f, "last": l, "first_change": None, "changes": 0})
        for p in presence.values():
            p["days"] = dd(p["first"], p["last"]) + 1
            p["days_estimated"] = True

    today = {}
    for r in jl(a.answered):
        today[r["server_id"]] = r["tools"]
    if today:
        for server, tools in today.items():
            p = presence.setdefault(server, {"first": a.day, "last": a.day, "days": 0})
            if p.get("last_counted") != a.day:
                p["days"] = p["days"] + 1 if not p.get("days_estimated") or p["last"] != a.day else p["days"]
                p["last_counted"] = a.day
            p["last"] = max(p["last"], a.day)
            for tool in tools:
                t = life.setdefault(f"{server}|{tool}", {"start": a.day, "last": a.day, "first_change": None, "changes": 0})
                t["last"] = a.day
    elif state:  # no answered file yet (older crawler): fall back to the state's last_seen
        for key, v in state.items():
            src, server, tool = key.split("|", 2)
            if src == "remote" and v["last_seen"][:10] == a.day and not v.get("removed"):
                life.setdefault(f"{server}|{tool}", {"start": a.day, "last": a.day, "first_change": None, "changes": 0})["last"] = a.day

    # today's changes from the cumulative change store written by process_daily.py
    labels = {r["id"]: r for r in jl(S / "labels_changes.jsonl.gz")}
    all_changes = jl(S / "changes.jsonl.gz")
    todays = [c for c in all_changes if c["day"] == a.day]
    for c in todays:
        t = life.setdefault(f"{c['server']}|{c['tool']}", {"start": a.day, "last": a.day, "first_change": None, "changes": 0})
        if t.get("counted_change") != a.day:
            t["changes"] += 1; t["counted_change"] = a.day
            t["first_change"] = t["first_change"] or a.day

    # propagation: who held fingerprint A yesterday (or, on the first run, in the state)
    if prev is None:
        prev = defaultdict(dict)
        for key, v in state.items():
            src, server, tool = key.split("|", 2)
            if src == "remote":
                prev[server][tool] = v["sha256"]
    holders = defaultdict(set)
    for server, tools in prev.items():
        for h in tools.values():
            holders[h].add(server)
    props = {(p["from"], p["to"]): p for p in jl(S / "propagation.jsonl.gz")}
    for c in sorted(todays, key=lambda c: c["captured_at"]):
        key = (c["old_sha256"], c["new_sha256"])
        p = props.get(key)
        if p is None:
            lb = labels.get(c["id"], {})
            props[key] = {"from": key[0], "to": key[1], "origin": c["server"], "tool": c["tool"], "day": a.day,
                          "change_type": lb.get("change_type", ""), "risky": lb.get("risky", ""),
                          "copies": sorted(holders.get(key[0], set()) - {c["server"]}), "followed": {}}
        elif c["server"] in p["copies"] and c["server"] not in p["followed"]:
            p["followed"][c["server"]] = a.day
    # fill labels that arrived later
    by_pair = {(c["old_sha256"], c["new_sha256"]): labels.get(c["id"]) for c in all_changes if labels.get(c["id"])}
    for k, p in props.items():
        if not p["change_type"] and by_pair.get(k):
            p["change_type"], p["risky"] = by_pair[k].get("change_type", ""), by_pair[k].get("risky", "")

    jput(S / "presence.json.gz", presence)
    jput(S / "tool_life.json.gz", life)
    if today:
        jput(S / "prev_snapshot.json.gz", today)
    elif prev:
        jput(S / "prev_snapshot.json.gz", prev)
    with gzip.open(S / "propagation.jsonl.gz", "wt", encoding="utf-8") as f:
        for p in props.values():
            f.write(json.dumps(p) + "\n")

    # daily trend
    dc = S / "daily_counts.csv"
    rows = list(csv.DictReader(open(dc))) if dc.exists() else []
    rows = [r for r in rows if r["day"] != a.day]
    errs = jl(a.errors) if a.errors else []
    ev = Counter(e["event"] for e in jl(a.tools)) if a.tools else Counter()
    D = Path(a.data)
    surf = Counter(r.get("event") for r in jl(D / "tools" / f"surface_remote_{a.day}.jsonl.gz"))
    entries = len(jl(D / "registry" / f"entry_changes_{a.day}.jsonl.gz"))
    src = Counter(r.get("event") for r in jl(D / "source" / f"source_changes_{a.day}.jsonl.gz"))
    rows.append({"day": a.day, "servers_answered": len(today) or "", "servers_failed": len(errs) or "",
                 "tools_new": ev["new"], "tools_changed": ev["changed"], "tools_removed": ev["removed"],
                 "tool_extra_fields_changed": ev["extra_changed"],
                 "server_surface_changed": surf["changed"], "registry_entries_changed": entries,
                 "packages_new_version": src["version_changed"], "packages_baselined": src["baseline"]})
    with open(dc, "w", newline="") as f:
        cols = list(dict.fromkeys(k for r in rows for k in r))
        w = csv.DictWriter(f, fieldnames=cols, restval=""); w.writeheader(); w.writerows(sorted(rows, key=lambda r: r["day"]))
    return presence, life, props, all_changes, labels, today or prev, rows, errs


# ---------- 2. compute and write the workbook ----------
def build(a, S):
    presence, life, props, changes, labels, snap, trend, errs = update_stores(a, S)
    wb = Workbook()
    H = Font(bold=True, color="FFFFFF"); HF = PatternFill("solid", fgColor="1F3864")
    summary = []  # (RQ, measure, formula, inputs, value, ci_low, ci_high, note)

    def sheet(name, header, rows, note=None):
        ws = wb.create_sheet(name[:31])
        r0 = 1
        if note:
            ws.cell(1, 1, note).alignment = Alignment(wrap_text=True)
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max(4, len(header)))
            ws.row_dimensions[1].height = 45
            r0 = 3
        for j, h in enumerate(header, 1):
            c = ws.cell(r0, j, h); c.font = H; c.fill = HF
        for i, row in enumerate(rows, r0 + 1):
            for j, v in enumerate(row, 1):
                ws.cell(i, j, v)
        for j, h in enumerate(header, 1):
            ws.column_dimensions[get_column_letter(j)].width = min(60, max(12, len(str(h)) + 2))
        ws.freeze_panes = ws.cell(r0 + 1, 1)
        return ws

    # popularity = number of servers holding the same fingerprint in the latest snapshot
    holders = Counter(h for tools in snap.values() for h in set(tools.values()))
    tool_pop = {f"{s}|{t}": holders[h] for s, tools in snap.items() for t, h in tools.items()}
    lo_cut, hi_cut = tertile([v for v in tool_pop.values()])

    def pop_group(n):
        return "single" if n <= 1 else "low" if n <= lo_cut else "medium" if n <= hi_cut else "high"

    lab_of = lambda c: labels.get(c["id"], {})
    remote_changes = [c for c in changes if c["server"].startswith("http")]

    # ---- RQ1 burden: Poisson rate per server-month
    T = sum(p["days"] for p in presence.values()) / 30.0
    k = len(remote_changes)
    lam, lo, hi = garwood(k, T)
    summary.append(("RQ1", "Re-approval prompts per server per month (hash pinning)", "lambda = k / T; Garwood interval",
                    f"k = {k} changes; T = {T:,.1f} server-months", lam, lo, hi,
                    "Every change to an approved tool = one prompt under pinning"))
    per_server = Counter(c["server"] for c in remote_changes)
    srows = []
    rates = []
    for s, p in presence.items():
        months = p["days"] / 30.0
        r = per_server[s] / months if months else 0
        rates.append(r)
        srows.append((s, p["first"], p["last"], p["days"], round(months, 3), per_server[s], round(r, 4)))
    srows.sort(key=lambda r: -r[5])
    sheet("RQ1 per server", ["server", "first_day", "last_day", "days_answered", "server_months (T_s)",
                             "changes = prompts (k_s)", "prompts per month (k_s/T_s)"], srows,
          "Inputs for the Poisson rate and the bootstrap. days_answered counts days the server returned a tool list. "
          "The first two days are estimated from the crawler state (first_seen to last_seen).")
    if rates:
        q = statistics.quantiles(rates, n=10)
        summary.append(("RQ1", "Median prompts per server per month", "median of k_s/T_s", f"{len(rates)} servers",
                        statistics.median(rates), None, None, f"90th percentile = {q[-1]:.3f}"))
        summary.append(("RQ1", "Share of servers with at least one change", "k/n with Wilson",
                        f"k = {sum(1 for x in rates if x > 0)}; n = {len(rates)}",
                        *wilson(sum(1 for x in rates if x > 0), len(rates)), ""))

    # ---- RQ1 harmless share (Llama labels; hand-label check on the Labels sheet)
    lab = [lab_of(c) for c in remote_changes if lab_of(c).get("change_type")]
    kh = sum(1 for l in lab if l["change_type"] in HARMLESS and not l.get("risky"))
    summary.append(("RQ1", "Share of prompts for harmless changes (Llama labels)", "k/n with Wilson",
                    f"k = {kh} cosmetic/functional, not risky; n = {len(lab)} labelled changes",
                    *wilson(kh, len(lab)), "H1 is supported if the lower bound is above 0.50"))

    kn = sum(1 for l in lab if l["change_type"] == "numeric_only")
    summary.append(("RQ1", "Share of prompts where only numbers changed (noise filter)", "k/n with Wilson",
                    f"k = {kn} numeric-only; n = {len(lab)} labelled changes", *wilson(kn, len(lab)),
                    "Still prompts under pinning; cannot add instructions, access or destinations"))
    rq = [c for c in remote_changes if lab_of(c).get("change_type") != "numeric_only"]
    lam2, lo2, hi2 = garwood(len(rq), T)
    summary.append(("RQ1", "Prompts per server per month, numeric-only changes removed", "lambda = k / T; Garwood",
                    f"k = {len(rq)}; T = {T:,.1f} server-months", lam2, lo2, hi2, "what a client that ignores number-only edits would ask"))

    # ---- RQ1 bootstrap: a typical user's monthly prompts
    rnd = random.Random(7)
    brows = []
    for m in (5, 10, 20):
        if len(rates) >= m:
            sims = sorted(sum(rnd.choice(rates) for _ in range(m)) for _ in range(10000))
            brows.append((m, 10000, round(statistics.median(sims), 4), round(sims[250], 4), round(sims[9749], 4)))
            summary.append(("RQ1", f"Monthly prompts for a user with {m} servers", "bootstrap, 10,000 resamples",
                            f"per-server rates from {len(rates)} servers", statistics.median(sims), sims[250], sims[9749], ""))
    sheet("RQ1 bootstrap", ["servers per user", "resamples (B)", "median prompts/month", "2.5th percentile", "97.5th percentile"],
          brows, "Each resample draws that many servers at random (with replacement) and adds their monthly prompt rates.")

    # ---- RQ1 Kaplan-Meier: days to first change
    dur, ev, grp, lrows = [], [], [], []
    for key, t in life.items():
        if not key.startswith("http"):
            continue
        end = t["first_change"] or t["last"]
        d = max(0, dd(t["start"], end))
        e = 1 if t["first_change"] else 0
        g = pop_group(tool_pop.get(key, 1))
        dur.append(d); ev.append(e); grp.append(g)
    km, med = kaplan_meier(dur, ev)
    gdata = defaultdict(lambda: ([], []))
    for d, e, g in zip(dur, ev, grp):
        gdata[g][0].append(d); gdata[g][1].append(e)
    chi, df, p = logrank(dict(gdata))
    sheet("RQ1 Kaplan-Meier", ["day t", "at risk n_i", "changed d_i", "censored", "S(t) still unchanged"], km,
          f"Days from a tool's first sighting to its first change. Tools never changed are censored at their last sighting. "
          f"{len(dur):,} tools, {sum(ev):,} changed. Median days to change: {med if med is not None else 'not reached'}.")
    summary.append(("RQ1", "Tools changed at least once (Kaplan-Meier events)", "KM: S(t) = prod(1 - d_i/n_i)",
                    f"{len(dur):,} tools; {sum(ev):,} events", 1 - km[-1][4] if km else None, None, None,
                    f"median days to change: {med if med is not None else 'not reached'}"))
    summary.append(("RQ1", "Log-rank: time to change differs by popularity group", "log-rank chi-square",
                    "groups: " + ", ".join(f"{g} n={len(v[0])}" for g, v in gdata.items()), chi, None, None,
                    f"df={df}, p={p:.4g}" if p is not None else "not enough data"))

    # ---- RQ2 propagation
    prow, fdur, fev, f_risky, f_harm = [], [], [], [0, 0], [0, 0]
    last_day = a.day
    for pr in props.values():
        n = len(pr["copies"]); kf = len(pr["followed"])
        days = [dd(pr["day"], d) for d in pr["followed"].values()]
        prow.append((pr["origin"], pr["tool"], pr["day"], pr["from"][:12], pr["to"][:12], pr["change_type"],
                     str(pr["risky"]), n, kf, round(kf / n, 3) if n else "", statistics.median(days) if days else ""))
        for c in pr["copies"]:
            if c in pr["followed"]:
                fdur.append(dd(pr["day"], pr["followed"][c])); fev.append(1)
            else:
                fdur.append(dd(pr["day"], last_day)); fev.append(0)
        if n and pr["change_type"]:
            tgt = f_risky if str(pr["risky"]).lower() == "true" else f_harm
            tgt[0] += kf; tgt[1] += n - kf
    with_copies = [r for r in prow if r[7]]
    sheet("RQ2 propagation", ["origin server", "tool", "day", "from sha", "to sha", "change type", "risky",
                              "copies holding 'from' (n)", "copies that followed (k)", "follow rate", "median days to follow"],
          sorted(prow, key=lambda r: -r[7]),
          "One row per distinct A->B change. Copies = other servers holding fingerprint A on the day before. "
          "A copy 'follows' when it later makes the same A->B change.")
    K = sum(r[8] for r in with_copies); N = sum(r[7] for r in with_copies)
    summary.append(("RQ2", "Follow rate of copies", "k/n with Wilson",
                    f"k = {K} followers; n = {N} copies over {len(with_copies)} changes with copies", *wilson(K, N), ""))
    tab = [f_risky, f_harm]
    name, st, pv, v = table_test(tab)
    sheet("RQ2 risky vs harmless", ["", "followed", "did not follow"],
          [("risky change", *f_risky), ("harmless change", *f_harm)],
          f"2x2 table for: do risky edits spread like harmless ones? Test: {name}; statistic = {st}; p = {pv}; Cramer's V = {v}")
    summary.append(("RQ2", "Risky vs harmless follow rate", name, f"table {tab}", st, None, None,
                    f"p = {pv:.4g}, Cramer's V = {v:.3f}" if pv is not None and v is not None else "not enough data"))
    km2, med2 = kaplan_meier(fdur, fev)
    sheet("RQ2 Kaplan-Meier", ["day t", "at risk", "followed", "censored", "S(t) not yet followed"], km2,
          f"Days until a copy makes the same change. {len(fdur):,} copies, {sum(fev):,} followed. "
          f"Median: {med2 if med2 is not None else 'not reached'}.")

    # ---- RQ3 change types and popularity
    types = Counter(l["change_type"] for l in lab)
    trows = [(t, n, *[round(x, 4) for x in wilson(n, len(lab))]) for t, n in types.most_common()]
    kr = sum(1 for l in lab if str(l.get("risky")).lower() == "true")
    trows.append(("risky (any type)", kr, *[round(x, 4) for x in wilson(kr, len(lab))]))
    sheet("RQ3 change types", ["change type", "count (k)", "share k/n", "Wilson low", "Wilson high"], trows,
          f"n = {len(lab)} changes labelled by Llama. These are Llama's labels; the corrected share from your hand labels is on the Labels sheet.")
    summary.append(("RQ3", "Share of risky changes (Llama)", "k/n with Wilson", f"k = {kr}; n = {len(lab)}",
                    *wilson(kr, len(lab)), "H2: is the lower bound above 0?"))
    ct = defaultdict(lambda: [0, 0])
    for c in remote_changes:
        l = lab_of(c)
        if not l.get("change_type"):
            continue
        g = pop_group(tool_pop.get(f"{c['server']}|{c['tool']}", 1))
        ct[g][0 if str(l.get("risky")).lower() == "true" else 1] += 1
    order = [g for g in ("single", "low", "medium", "high") if g in ct]
    name, st, pv, v = table_test([ct[g] for g in order])
    sheet("RQ3 by popularity", ["popularity group", "risky", "harmless"], [(g, *ct[g]) for g in order],
          f"Popularity = how many servers share the tool's fingerprint (single = no copies; low/medium/high = thirds, cut at {lo_cut} and {hi_cut}). "
          f"Test: {name}; statistic = {st}; p = {pv}; Cramer's V = {v}")
    summary.append(("RQ3", "Risky share differs by popularity", name, "table on 'RQ3 by popularity'", st, None, None,
                    f"p = {pv:.4g}" if pv is not None else "not enough data"))

    # ---- Label quality (needs your hand labels)
    hp = Path(a.hand) if a.hand else None
    if hp and hp.exists():
        chg = {f'{c["server"]}|{c["tool"]}|{c["old_sha256"]}|{c["new_sha256"]}': c for c in remote_changes}
        hand = [h for h in csv.DictReader(open(hp, encoding="utf-8")) if h.get("my_change_type", "").strip() and h["id"] in chg]
        me = [h["my_change_type"].strip() for h in hand]
        ll = [lab_of(chg[h["id"]]).get("change_type", "") for h in hand]
        kap = kappa(me, ll)
        tp = fp = fn = tn = 0
        for h in hand:
            m = h["my_risky"].strip().lower() == "yes"
            l = str(lab_of(chg[h["id"]]).get("risky")).lower() == "true"
            tp += m and l; fp += l and not m; fn += m and not l; tn += (not m) and (not l)
        P = tp / (tp + fp) if tp + fp else None; R = tp / (tp + fn) if tp + fn else None
        F = 2 * P * R / (P + R) if P and R else None
        # stratified estimate
        strata = Counter("llama_risky" if str(lab_of(c).get("risky")).lower() == "true" else lab_of(c).get("change_type", "")
                         for c in remote_changes if lab_of(c).get("change_type"))
        tot = sum(strata.values()); est = var = 0.0; srows2 = []
        for s, Ns in strata.items():
            hs = [h for h in hand if h["stratum"] == s]
            if not hs:
                continue
            ph = sum(h["my_risky"].strip().lower() == "yes" for h in hs) / len(hs)
            W = Ns / tot; est += W * ph; var += W * W * ph * (1 - ph) / len(hs)
            srows2.append((s, Ns, round(W, 4), len(hs), round(ph, 4), round(W * ph, 5)))
        se = math.sqrt(var)
        sheet("Labels", ["stratum h", "all changes N_h", "W_h = N_h/N", "hand-labelled n_h", "p_h risky", "W_h * p_h"], srows2,
              f"{len(hand)} hand labels. Cohen's kappa (change type) = {kap:.3f}. Risky: TP {tp}, FP {fp}, FN {fn}, TN {tn}; "
              f"precision {P}, recall {R}, F1 {F}. Stratified risky share = {est:.4f} (95% CI {max(0, est - Z * se):.4f} to {est + Z * se:.4f}).")
        summary += [("Labels", "Cohen's kappa, Llama vs hand labels", "(po - pe)/(1 - pe)", f"n = {len(hand)}", kap, None, None, "aim for 0.61 or more"),
                    ("Labels", "Llama precision on risky", "TP/(TP+FP)", f"TP {tp}, FP {fp}", P, None, None, ""),
                    ("Labels", "Llama recall on risky", "TP/(TP+FN)", f"TP {tp}, FN {fn}", R, None, None, ""),
                    ("RQ3", "Risky share, corrected with hand labels (REPORT THIS)", "sum W_h p_h",
                     f"{len(srows2)} strata", est, max(0, est - Z * se), est + Z * se, "")]
    else:
        sheet("Labels", ["status"], [("No hand labels yet. Make the sheet with analysis/handlabel_changes.py, fill it, "
                                       "and commit it as analysis/hand_changes.csv; this sheet then fills itself.",)])

    # ---- failures today
    fr = Counter(e.get("reason", "") for e in errs)
    sheet("Failures today", ["reason", "servers"], fr.most_common(), f"Servers that did not return a tool list on {a.day}.")
    cols = list(dict.fromkeys(k for r in trend for k in r))
    sheet("Daily trend", cols, [tuple(r.get(c, "") for c in cols) for r in trend],
          "One row per day. Tool changes are name/description/schema; extra fields are title, annotations, output schema and _meta; "
          "server surface is name, version, instructions, capabilities, prompts and resources; packages are the source code of npm and PyPI releases.")

    # ---- summary and readme first
    ws = wb.active; ws.title = "Summary"
    ws.cell(1, 1, f"MCP drift study, Paper 1 numbers as of {a.day}. Formulas and explanations: Confluence page 4a.").font = Font(bold=True, size=12)
    hdr = ["RQ", "measure", "formula", "inputs", "value", "95% CI low", "95% CI high", "note"]
    for j, h in enumerate(hdr, 1):
        c = ws.cell(3, j, h); c.font = H; c.fill = HF
    for i, r in enumerate(summary, 4):
        for j, v in enumerate(r, 1):
            ws.cell(i, j, round(v, 5) if isinstance(v, float) else v)
    for j, w in enumerate([8, 52, 32, 50, 12, 12, 12, 50], 1):
        ws.column_dimensions[get_column_letter(j)].width = w
    ws.freeze_panes = "A4"
    rd = wb.create_sheet("How to read", 1)
    guide = [("Sheet", "What it holds", "Formula (page 4a)"),
             ("Summary", "Every headline number with its inputs and interval", "all"),
             ("RQ1 per server", "k_s and T_s for each server", "Poisson rate, Garwood interval"),
             ("RQ1 bootstrap", "Monthly prompts for users with 5, 10, 20 servers", "Bootstrap"),
             ("RQ1 Kaplan-Meier", "Survival table: days until a tool first changes", "Kaplan-Meier, log-rank"),
             ("RQ2 propagation", "Each A->B change, its copies and followers", "Wilson (follow rate)"),
             ("RQ2 risky vs harmless", "2x2 table and test", "Chi-square / Fisher, Cramer's V"),
             ("RQ2 Kaplan-Meier", "Days until a copy follows", "Kaplan-Meier"),
             ("RQ3 change types", "Share of each change type (Llama)", "Wilson"),
             ("RQ3 by popularity", "Risky vs harmless by popularity group", "Chi-square, Cramer's V"),
             ("Labels", "Llama vs your hand labels; corrected risky share", "Cohen's kappa, precision/recall, stratified estimate"),
             ("Failures today", "Why servers failed", "counts"),
             ("Daily trend", "One row per day", "counts")]
    for i, r in enumerate(guide, 1):
        for j, v in enumerate(r, 1):
            c = rd.cell(i, j, v)
            if i == 1:
                c.font = H; c.fill = HF
    for j, w in enumerate([24, 60, 50], 1):
        rd.column_dimensions[get_column_letter(j)].width = w
    out = S / "research_metrics.xlsx"
    wb.save(out)
    print(f"wrote {out} with {len(summary)} summary rows")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", required=True)
    ap.add_argument("--store", default="processed")
    ap.add_argument("--answered", default=None)
    ap.add_argument("--state", default=None)
    ap.add_argument("--tools", default=None)
    ap.add_argument("--errors", default=None)
    ap.add_argument("--hand", default="analysis/hand_changes.csv")
    ap.add_argument("--data", default="data", help="folder with the day's surface, registry and source files")
    a = ap.parse_args()
    build(a, Path(a.store))
