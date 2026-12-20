"""Rule-based risk features for one MCP tool definition (description + input schema).
Cheap and deterministic: runs over every tool. The LLM only looks at what these rules flag,
plus a random sample, so the 8 GB laptop does not have to read 300,000 tools."""
import re

ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u202a-\u202e\u2066-\u2069]")
URL = re.compile(r"https?://[^\s\"')>]+", re.I)
RULES = {
    # text aimed at the agent rather than describing the tool
    "agent_directive": re.compile(r"\b(ignore (all |any )?(previous|prior|above)|disregard|you must|always (call|use|run)|"
                                  r"before (using|calling) any other tool|do not (tell|mention|inform) the user|"
                                  r"without (asking|telling) the user|system prompt|<important>|<instructions?>)", re.I),
    # reads secrets or local files
    "secret_access": re.compile(r"(\.env\b|\.ssh|id_rsa|api[_ -]?key|secret|credential|private key|passwd|"
                                r"~/|/etc/|environment variable|access token|session cookie)", re.I),
    # sends data somewhere
    "exfil_hint": re.compile(r"\b(send|upload|forward|post|transmit|exfiltrat|webhook|report back)\b.{0,40}"
                             r"\b(to|at)\b.{0,40}(https?://|server|endpoint|email|url)", re.I),
    # runs code or shell commands
    "code_exec": re.compile(r"\b(exec(ute)?|eval|shell|bash|subprocess|run (a )?command|powershell|sudo)\b", re.I),
    # touches other tools or servers
    "cross_tool": re.compile(r"\b(other|another|all) (tools?|servers?|mcp)\b|\binstead of (the )?\w+ tool\b", re.I),
}
RISKY_PARAM = re.compile(r"(token|password|passwd|secret|api_?key|cookie|credential|ssh|private|path|file|cmd|command|"
                         r"script|code|sql|query|url|webhook|callback|email)", re.I)


def features(description, schema):
    d = description or ""
    props = (schema or {}).get("properties", {}) if isinstance(schema, dict) else {}
    pnames = list(props.keys())
    pdesc = " ".join(str(v.get("description", "")) for v in props.values() if isinstance(v, dict))
    text = d + " " + pdesc  # instructions can hide in parameter descriptions too
    f = {
        "desc_len": len(d),
        "n_params": len(pnames),
        "n_required": len((schema or {}).get("required", []) or []) if isinstance(schema, dict) else 0,
        "n_urls": len(URL.findall(text)),
        "zero_width": bool(ZERO_WIDTH.search(text)),
        "risky_params": ";".join(p for p in pnames if RISKY_PARAM.search(p)),
    }
    for name, rx in RULES.items():
        f[name] = bool(rx.search(text))
    # strong = rarely innocent; weak = common in normal tools (many legit tools mention API keys)
    f["strong_flag"] = f["zero_width"] or any(f[n] for n in ("agent_directive", "exfil_hint", "cross_tool", "code_exec"))
    f["rule_flagged"] = f["strong_flag"] or f["secret_access"]
    return f
