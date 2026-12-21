"""Noise filter for tool changes.

Many servers put live numbers in tool text: prices, counts, dates, version stamps. Each such edit
changes the hash, so hash pinning would still prompt (it stays in RQ1), but it cannot add an
instruction, new access or a new destination. Those changes skip Llama and get the label
'numeric_only' (risky = false).

A change counts as numeric_only when, after replacing every run of digits with '#', the old and new
description and input schema are identical, AND no URL, domain, IP address or e-mail address changed,
AND no numeric schema limit (maxItems, maximum, maxLength ...) changed.
The last two rules keep edits like a new port or IP (a new destination) or a raised limit going to Llama.
"""
import json, re

DIGITS = re.compile(r"\d+")
TARGETS = re.compile(r"(?:[a-z][a-z0-9+.-]*://[^\s\"'<>)]+)|\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b|[\w.+-]+@[\w-]+\.[\w.-]+"
                     r"|\b(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?\b", re.I)


def _text(desc, schema):
    if not isinstance(schema, str):
        schema = json.dumps(schema, sort_keys=True, ensure_ascii=False)
    return (desc or "") + "\n" + schema


def _limits(schema, out=None, path=""):
    """Numeric schema constraints (maximum, maxLength, maxItems, minimum ...) by path."""
    out = {} if out is None else out
    if isinstance(schema, str):
        try:
            schema = json.loads(schema)
        except Exception:
            return out
    if isinstance(schema, dict):
        for k, v in schema.items():
            if k.startswith(("max", "min", "exclusiveM", "multipleOf")) and isinstance(v, (int, float)):
                out[path + "/" + k] = v
            else:
                _limits(v, out, path + "/" + k)
    elif isinstance(schema, list):
        for i, v in enumerate(schema):
            _limits(v, out, f"{path}/{i}")
    return out


def classify(old_desc, old_schema, new_desc, new_schema):
    """Returns 'numeric_only' or 'needs_review'."""
    a, b = _text(old_desc, old_schema), _text(new_desc, new_schema)
    if DIGITS.sub("#", a) != DIGITS.sub("#", b):
        return "needs_review"
    if sorted(TARGETS.findall(a)) != sorted(TARGETS.findall(b)):
        return "needs_review"
    if _limits(old_schema) != _limits(new_schema):  # e.g. maxItems 10 -> 1000 can widen scope
        return "needs_review"
    return "numeric_only"
