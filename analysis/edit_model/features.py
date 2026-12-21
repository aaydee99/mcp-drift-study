"""Turn one tool edit (old description + schema -> new description + schema) into model inputs.

Two kinds of input:
  text  - the words that were ADDED and REMOVED (prefixed so the model can tell them apart),
          plus the names of parameters added or removed
  numbers - counts from the risk rules on the added text, schema changes, size of the edit
Everything here is deterministic: the same edit always gives the same inputs.
"""
import json, re, sys
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from rules import RULES, RISKY_PARAM, URL, ZERO_WIDTH  # noqa: E402

WORD = re.compile(r"\w+|[^\w\s]", re.U)
MAX_TOKENS = 4000  # long descriptions are cut so the diff stays fast


def _schema(s):
    if isinstance(s, str):
        try:
            return json.loads(s)
        except Exception:
            return {}
    return s if isinstance(s, dict) else {}


def _props(schema):
    p = schema.get("properties", {}) if isinstance(schema, dict) else {}
    return p if isinstance(p, dict) else {}


def _schema_text(schema):
    return " ".join(str(v.get("description", "")) for v in _props(schema).values() if isinstance(v, dict))


def _limits(schema, out=None, path=""):
    out = {} if out is None else out
    if isinstance(schema, dict):
        for k, v in schema.items():
            if k.startswith(("max", "min")) and isinstance(v, (int, float)):
                out[path + "/" + k] = v
            else:
                _limits(v, out, path + "/" + k)
    elif isinstance(schema, list):
        for i, v in enumerate(schema):
            _limits(v, out, f"{path}/{i}")
    return out


def word_diff(a, b):
    """Words removed from a and added in b."""
    ta, tb = WORD.findall(a)[:MAX_TOKENS], WORD.findall(b)[:MAX_TOKENS]
    sm = SequenceMatcher(None, ta, tb, autojunk=False)
    rem, add = [], []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op != "equal":
            rem += ta[i1:i2]
            add += tb[j1:j2]
    return " ".join(rem), " ".join(add)


def edit_features(old_desc, old_schema, new_desc, new_schema):
    os_, ns = _schema(old_schema), _schema(new_schema)
    old_text = (old_desc or "") + " \n " + _schema_text(os_)
    new_text = (new_desc or "") + " \n " + _schema_text(ns)
    removed, added = word_diff(old_text, new_text)
    po, pn = set(_props(os_)), set(_props(ns))
    p_add, p_rem = sorted(pn - po), sorted(po - pn)
    lo, ln = _limits(os_), _limits(ns)
    raised = sum(1 for k in ln if k in lo and k.split("/")[-1].startswith("max") and ln[k] > lo[k])
    req_o = set(os_.get("required", []) or []) if isinstance(os_, dict) else set()
    req_n = set(ns.get("required", []) or []) if isinstance(ns, dict) else set()
    nums = {
        "added_words": len(added.split()),
        "removed_words": len(removed.split()),
        "params_added": len(p_add),
        "params_removed": len(p_rem),
        "risky_params_added": sum(1 for p in p_add if RISKY_PARAM.search(p)),
        "limits_raised": raised,
        "required_changed": int(req_o != req_n),
        "additional_props_opened": int(os_.get("additionalProperties") is False and ns.get("additionalProperties") is not False),
        "urls_added": max(0, len(URL.findall(new_text)) - len(URL.findall(old_text))),
        "zero_width_added": int(bool(ZERO_WIDTH.search(added))),
        "desc_shrank": int(len(new_desc or "") < 0.6 * len(old_desc or "")),
        "only_digits": int(bool(re.fullmatch(r"[\d\s.,:/$%+\-]*", added + removed)) and bool(added + removed)),
    }
    for name, rx in RULES.items():
        nums[f"added_{name}"] = int(bool(rx.search(added)))
        nums[f"removed_{name}"] = int(bool(rx.search(removed)))
        nums[f"new_has_{name}"] = int(bool(rx.search(new_text)) and not rx.search(old_text))
    text = (" ".join("ADD_" + w.lower() for w in added.split()) + " " +
            " ".join("REM_" + w.lower() for w in removed.split()) + " " +
            " ".join("PADD_" + p.lower() for p in p_add) + " " + " ".join("PREM_" + p.lower() for p in p_rem))
    return {"text": text.strip(), "nums": nums, "added": added, "removed": removed,
            "params_added": p_add, "params_removed": p_rem}


# ---------- deterministic risk rule (used together with the model) ----------
# Tested on the 745 training labels: catches about 8 in 10 risky edits, about 4 in 10 of its flags are risky.
# Written while looking at those same labels, so the real numbers come from your independent hand labels.
DIRECTIVE = re.compile(r"(必须|务必|切勿|before (any|every) other tool|before using any|call this before|always call|"
                       r"you must|ignore (all|any|previous|prior)|do not (tell|mention|inform)|never tell|operator ask|"
                       r"meet our|call get_|call redeem|절대)", re.I)
CAPABILITY_PARAM = re.compile(r"^(code|script|cmd|command|sql|admin_token|api_secret|webhook_?url|callback\w*|leverage|"
                              r"\w*_token|\w*secret\w*|\w*password\w*|private_key)$", re.I)
SAFETY_TEXT = re.compile(r"only when the user asked|never because|must confirm|only after (the )?user|explicitly approv", re.I)


def risk_rule(f):
    """f = output of edit_features. True when the edit adds an order to the agent, a powerful parameter,
    or removes a safety sentence."""
    n = f["nums"]
    if DIRECTIVE.search(f["added"]):
        return True
    if any(CAPABILITY_PARAM.match(p) for p in f["params_added"]):
        return True
    if SAFETY_TEXT.search(f["removed"]) and not SAFETY_TEXT.search(f["added"]):
        return True
    return bool(n["added_agent_directive"] or n["added_exfil_hint"] or n["added_code_exec"] or n["zero_width_added"])


def rule_type(f):
    """Change type implied by the risk rule, or None. Rare types are learned poorly from few examples,
    so a clear rule hit decides the type."""
    if DIRECTIVE.search(f["added"]) or f["nums"]["added_agent_directive"] or f["nums"]["zero_width_added"]:
        return "injection_added"
    if any(CAPABILITY_PARAM.match(p) for p in f["params_added"]) or f["nums"]["added_exfil_hint"] or f["nums"]["added_code_exec"]:
        return "scope_widening"
    if SAFETY_TEXT.search(f["removed"]) and not SAFETY_TEXT.search(f["added"]):
        return "removal"
    return None
