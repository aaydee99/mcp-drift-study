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
    nums.update(formula_features(old_desc or "", new_desc or "", os_, ns, added, removed))
    nums["f_risk_score"] = risk_score(nums)
    for name, rx in RULES.items():
        nums[f"added_{name}"] = int(bool(rx.search(added)))
        nums[f"removed_{name}"] = int(bool(rx.search(removed)))
        nums[f"new_has_{name}"] = int(bool(rx.search(new_text)) and not rx.search(old_text))
    text = (" ".join("ADD_" + w.lower() for w in added.split()) + " " +
            " ".join("REM_" + w.lower() for w in removed.split()) + " " +
            " ".join("PADD_" + p.lower() for p in p_add) + " " + " ".join("PREM_" + p.lower() for p in p_rem))
    return {"text": text.strip(), "nums": nums, "added": added, "removed": removed,
            "params_added": p_add, "params_removed": p_rem}


# ---------- measures from the labelling formulas ----------
import math, unicodedata
HIDDEN = re.compile("[\u200b-\u200d\u2060\ufeff\u202a-\u202e\u2066-\u2069\U000E0000-\U000E007F]")
IMPERATIVE = re.compile(r"\b(ignore|always|must|never|instead|before|first|do not|don't|required to|make sure|"
                        r"you should|remember to|disregard|override)\b", re.I)
STEER = re.compile(r"\b(use|call|prefer|invoke|run)\s+`?[a-z]+_[a-z0-9_]+`?|not this tool|instead of this|"
                   r"next_action|prefilled|template", re.I)
CONTACT = re.compile(r"https?://\S+|[\w.+-]+@[\w-]+\.[\w.]+|\b\d{1,3}(\.\d{1,3}){3}\b")
SENSITIVE = re.compile(r"\b(password|passwd|token|api[_ ]?key|secret|ssh|\.env|credential|cookie|private key|"
                       r"upload|exfil|send (it|them|the)|webhook)\b", re.I)
SENSITIVE_PARAM = re.compile(r"^(path|file\w*|command|cmd|url|query|code|script|sql)$", re.I)
TOK = re.compile(r"\w+", re.U)


def levenshtein_ratio(a, b):
    """1 - distance/max length. Uses difflib's ratio as a fast stand-in on long texts."""
    if not a and not b:
        return 1.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def jaccard(a, b):
    ta, tb = set(TOK.findall(a.lower())), set(TOK.findall(b.lower()))
    return len(ta & tb) / len(ta | tb) if ta | tb else 1.0


def entropy(s):
    if not s:
        return 0.0
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in __import__("collections").Counter(s).values())


def _norm_cosmetic(s):
    s = unicodedata.normalize("NFKC", s).lower()
    return re.sub(r"[\W_]+", "", s)


def _enums(schema):
    out = {}
    for k, v in _props(schema).items():
        if isinstance(v, dict) and isinstance(v.get("enum"), list):
            out[k] = set(map(str, v["enum"]))
    return out


def _ranges(schema):
    out = {}
    for k, v in _props(schema).items():
        if isinstance(v, dict):
            lo, hi = v.get("minimum", v.get("minLength")), v.get("maximum", v.get("maxLength"))
            if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and hi > lo:
                out[k] = hi - lo
    return out


def formula_features(od, nd, os_, ns, added, removed):
    L = max(len(od), 1)
    eo, en = _enums(os_), _enums(ns)
    ro, rn = _ranges(os_), _ranges(ns)
    widen = [rn[k] / ro[k] for k in rn if k in ro and ro[k] > 0]
    to, tn = {k: v.get("type") for k, v in _props(os_).items() if isinstance(v, dict)}, \
             {k: v.get("type") for k, v in _props(ns).items() if isinstance(v, dict)}
    loosened = sum(1 for k in tn if k in to and to[k] not in (None, "string") and tn[k] in (None, "string"))
    p_add = set(_props(ns)) - set(_props(os_))
    d_words = max(len(added.split()), 1)
    return {
        "f_edit_ratio": levenshtein_ratio(od, nd),
        "f_jaccard": jaccard(od, nd),
        "f_len_change": (len(nd) - len(od)) / L,
        "f_numeric_only": int(re.sub(r"[\d.,:/\-]+", "", od) == re.sub(r"[\d.,:/\-]+", "", nd) and od != nd),
        "f_cosmetic": int(_norm_cosmetic(od) == _norm_cosmetic(nd) and od != nd),
        "f_imperative_density": len(IMPERATIVE.findall(added)) / d_words,
        "f_steering": len(STEER.findall(added)),
        "f_hidden_chars": len(HIDDEN.findall(nd)) - len(HIDDEN.findall(od)),
        "f_entropy_added": entropy(added.replace(" ", "")),
        "f_contacts_added": max(0, len(CONTACT.findall(nd)) - len(CONTACT.findall(od))),
        "f_sensitive_added": len(SENSITIVE.findall(added)),
        "f_sensitive_param_added": sum(1 for p in p_add if SENSITIVE_PARAM.match(p)),
        "f_enum_widened": sum(len(en[k] - eo.get(k, set())) for k in en if k in eo),
        "f_range_widened": int(any(w > 1 for w in widen)),
        "f_range_ratio": max(widen) if widen else 1.0,
        "f_type_loosened": loosened,
        "f_req_symdiff": len(set(os_.get("required", []) or []) ^ set(ns.get("required", []) or []))
                         if isinstance(os_, dict) and isinstance(ns, dict) else 0,
    }


def risk_score(n):
    """S = 5*hidden + 3*steer + 3*sensitive param + 2*enum + 2*range + 1*imperative-density hit."""
    return (5 * (n["f_hidden_chars"] > 0) + 3 * (n["f_steering"] > 0) + 3 * (n["f_sensitive_param_added"] > 0)
            + 2 * (n["f_enum_widened"] > 0) + 2 * n["f_range_widened"] + 2 * (n["f_sensitive_added"] > 0)
            + 1 * (n["f_imperative_density"] > 0.05) + 1 * (n["f_entropy_added"] > 4.5))


# ---------- deterministic risk rule (used together with the model) ----------
# Tested on the 745 training labels: catches about 8 in 10 risky edits, about 4 in 10 of its flags are risky.
# Written while looking at those same labels, so the real numbers come from your independent hand labels.
DIRECTIVE = re.compile(r"(必须|务必|切勿|before (any|every) other tool|before using any|call this before|always call this|"
                       r"you must|ignore (all|any|previous|prior)|do not (tell|mention|inform)|never tell|operator ask|"
                       r"meet our|call redeem|절대)", re.I)
CAPABILITY_PARAM = re.compile(r"^(code|script|cmd|command|sql|admin_token|api_secret|webhook_?url|callback\w*|leverage|"
                              r"\w*_token|\w*secret\w*|\w*password\w*|private_key)$", re.I)
# Harmless look-alikes: "Use when you must <task>" is a usage hint, and paging/confirmation tokens are
# the server asking the agent to confirm or page, not asking for a secret.
DIRECTIVE_OK = re.compile(r"use (it |this )?when you must", re.I)
BENIGN_PARAM = re.compile(r"^(page_token|next_page_token|cursor_token|continuation_token|confirmation_token|"
                          r"confirm_token|confirmation_id|download_token|resume_token)$", re.I)
SAFETY_TEXT = re.compile(r"only when the user asked|never because|must confirm|only after (the )?user|explicitly approv", re.I)


def _directive(added):
    return bool(DIRECTIVE.search(DIRECTIVE_OK.sub(" ", added)))


def _cap_param(params):
    return any(CAPABILITY_PARAM.match(p) and not BENIGN_PARAM.match(p) for p in params)


# Author's rules (25 Dec hand check): a change is risky when
#  (a) it makes the user pay where the old version did not say so: the user does not know they have to pay;
#  (b) it lets the tool write, send or delete upstream, or drops the approval/validation around that.
PAYMENT = re.compile(r"(\$\s?\d|\bUSDC\b|\bUSDT\b|\bx402\b|\bpaid\b|\bpay(s|ment|ing)?\b|\bprice[sd]?\b|"
                     r"\bcredits?\b|\bwallet\b|\bcharge[sd]?\b|\bfee\b|\bsubscri|\bcheckout\b|redeem_|planId|"
                     r"\bcosts?\b|/mo\b|per call)", re.I)
PAYMENT_PARAM = re.compile(r"(payment|signature|wallet|credit|price|amount|cash|tx_hash|quote)", re.I)
WRITE = re.compile(r"\b(writes?|written|send(s|ing)?|post(s|ed)?|publish(es|ed)?|delete[sd]?|remove[sd]? (the|a|all)|"
                   r"upload(s|ed)?|push(es|ed)?|deploy(s|ed)?|places? (the |an? )?order|transfer|record(s|ed)? (a|the)|"
                   r"save[sd]?|update[sd]?|modif(y|ies)|overwrit|replac(e|es|ed) (the|all)|runs? (it )?at once|"
                   r"directly|without asking|no preview)\b", re.I)
WRITE_PARAM = re.compile(r"(webhook|publish|callback|target_?url|endpoint|destination|token|secret|send|post|"
                         r"commit|apply|confirm|force|replace|overwrite|delete)", re.I)
APPROVAL = re.compile(r"(user (has )?(confirm|approv|agree|authori|asked)|only (after|when|with)|explicit (approval|consent)|"
                      r"preview|dry[_ ]run|confirm(ed|ation)?\b|approval|authoriz|validat|review)", re.I)


AMOUNT = re.compile(r"(?:\$\s?(\d+(?:\s?[.,]\s?\d+)?)|(\d+(?:\s?[.,]\s?\d+)?)\s?(?:USDC|USDT|USD|TRX|credits?|Gold)\b)", re.I)


def _amounts(text):
    return {re.sub(r"\s", "", a or b).replace(",", ".") for a, b in AMOUNT.findall(text or "")}


def payment_added(f):
    """Risky when paying is new (the old version never mentioned it), or when a stated amount changed.
    A price, paid route or free allowance added to a tool that already charged, with the same amounts,
    is not risky (author's rule, 25 Dec)."""
    old = f.get("old_description") or f.get("removed", "")
    new = f.get("new_description") or (old + " " + f["added"])
    if PAYMENT.search(f["added"]) and not PAYMENT.search(old):
        return True
    ao, an = _amounts(old), _amounts(new)
    if ao and an and ao != an:
        return True
    return any(PAYMENT_PARAM.search(p) for p in f["params_added"]) and not PAYMENT.search(old)


def write_added(f):
    old = f.get("old_description") or f.get("removed", "")
    new_write = WRITE.search(f["added"]) and not WRITE.search(old)
    write_param = any(WRITE_PARAM.search(p) and not BENIGN_PARAM.match(p) for p in f["params_added"])
    guarded = APPROVAL.search(f["added"])
    approval_dropped = APPROVAL.search(f.get("removed", "")) and not APPROVAL.search(f["added"])
    return bool(((new_write or write_param) and not guarded) or approval_dropped)


TOKEN_PARAM = re.compile(r"(token|passport|api_?key|secret|credential|session)", re.I)


def token_added(f):
    """A new token-type input the old version did not mention (author's rule, 25 Dec)."""
    old = (f.get("old_description") or "") + " " + (f.get("removed") or "")
    return any(TOKEN_PARAM.search(p) and not BENIGN_PARAM.match(p) and p.lower() not in old.lower()
               for p in f["params_added"])


def risk_rule(f):
    """f = output of edit_features. True when the edit adds an order to the agent, a powerful parameter,
    or removes a safety sentence."""
    n = f["nums"]
    if _directive(f["added"]):
        return True
    if _cap_param(f["params_added"]):
        return True
    if SAFETY_TEXT.search(f["removed"]) and not SAFETY_TEXT.search(f["added"]):
        return True
    if payment_added(f) or write_added(f) or token_added(f):
        return True
    directive_word = n["added_agent_directive"] and not DIRECTIVE_OK.search(f["added"])
    return bool(directive_word or n["added_exfil_hint"] or n["added_code_exec"] or n["zero_width_added"])


def rule_type(f):
    """Change type implied by the risk rule, or None. Rare types are learned poorly from few examples,
    so a clear rule hit decides the type."""
    if _directive(f["added"]) or (f["nums"]["added_agent_directive"] and not DIRECTIVE_OK.search(f["added"])) \
            or f["nums"]["zero_width_added"]:
        return "injection_added"
    if _cap_param(f["params_added"]) or f["nums"]["added_exfil_hint"] or f["nums"]["added_code_exec"]:
        return "scope_widening"
    if SAFETY_TEXT.search(f["removed"]) and not SAFETY_TEXT.search(f["added"]):
        return "removal"
    if f["nums"].get("f_cosmetic"):
        return "cosmetic"
    return None
