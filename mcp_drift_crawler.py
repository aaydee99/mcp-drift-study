"""
MCP drift crawler for the Orvane / MCP drift study.

Commands:
  snapshot-registry   save today's copy of the official MCP Registry, and log status changes
  backfill-npm        capture tool definitions for past npm versions (skips versions already done)
  snapshot-remote     call tools/list on public remote (HTTP) servers
  report              counts: change events, unique definitions, duplicates removed
  dedupe FILE         clean an old .jsonl file by unique key (for data from earlier versions)

How duplicates are prevented:
  1. Unique key per tool: (source, server_id, tool). The state file remembers its last hash.
  2. Store changes only: a record is written only when the hash differs from the last one.
     If nothing changed, only "last_seen" is updated in the state file.
  3. Backfill memory: package@version pairs already captured are skipped on re-runs.
  4. One ID per server: npm package name, or the remote URL, whatever registry it came from.
  5. Normalisation before hashing: whitespace and Unicode form, sorted schema keys,
     so formatting alone never counts as a change. Zero-width and other hidden characters
     are KEPT, because they are attack signals, not noise.
  6. Registry snapshot for a day is rewritten, not appended, so running twice a day is safe.
  7. "report" counts unique definitions by hash, so forks and copies are not over-counted.

Requirements: pip install mcp httpx ; Docker for backfill-npm
"""

import argparse
import asyncio
import datetime as dt
import gzip
import hashlib
import json
import logging
import sys
from collections import Counter
import os
import re
import subprocess
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

try:  # newer MCP SDK: yields (read, write); headers go on an httpx client
    from mcp.client.streamable_http import streamable_http_client as _http_client, create_mcp_http_client
    def _open_http(url, headers):
        if headers:
            return _http_client(url, http_client=create_mcp_http_client(headers=headers))
        return _http_client(url)
except ImportError:  # older SDK: yields (read, write, get_session_id) and takes headers directly
    from mcp.client.streamable_http import streamablehttp_client as _http_client
    def _open_http(url, headers):
        return _http_client(url, headers=headers or None)

REGISTRY = "https://registry.modelcontextprotocol.io"
NPM = "https://registry.npmjs.org"
DATA = Path("data")
UA = {"User-Agent": "mcp-drift-study (university research; contact: YOUR_EMAIL)"}


# ---------- logging ----------

log = logging.getLogger("mcp-drift")


def setup_logging(command):
    """Log to the console and to data/logs/<date>_<command>.log, with UTC timestamps."""
    logdir = DATA / "logs"
    logdir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)sZ %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fmt.converter = time.gmtime
    log.setLevel(logging.INFO)
    log.handlers.clear()
    for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(logdir / f"{today()}_{command}.log", encoding="utf-8")):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.info("=== %s started (crawler log file: %s) ===", command, logdir / f"{today()}_{command}.log")


def classify_error(e):
    """Short, groupable reason for a failure, used in logs and summaries."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:  # the MCP SDK wraps the real error
        e = e.exceptions[0]
    text = repr(e).lower()
    if type(e).__name__ == "MCPError":  # the server answered, but with an error; sort by its message
        if any(w in text for w in ("auth", "unauthori", "api key", "apikey", "token", "credential", "forbidden")):
            return "needs auth (MCP error)"
        if "not found" in text:
            return "not found (MCP error)"
        if "server returned an error response" in text:
            return "HTTP error response"
        return "other MCP error"
    if type(e).__name__ == "ValidationError":
        return "malformed reply"
    if isinstance(e, asyncio.TimeoutError) or "timeout" in text or "timed out" in text:
        return "timeout"
    for code, name in (("401", "needs auth (401)"), ("403", "forbidden (403)"), ("404", "not found (404)"),
                       ("405", "method not allowed (405)"), ("429", "rate limited (429)")):
        if re.search(rf"(?<!\d){code}(?!\d)", text):
            return name
    if re.search(r"(?<!\d)5\d\d(?!\d)", text) and "status" in text:
        return "server error (5xx)"
    if "connect" in text or "name or service" in text or "nodename" in text or "ssl" in text:
        return "connection failed"
    if "docker" in text or "calledprocesserror" in text:
        return "install or start failed"
    return type(e).__name__


class Progress:
    """Logs a progress line every `every` items: done/total, ok/failed, rate and time left."""

    def __init__(self, total, label, every=100):
        self.total, self.label, self.every = total, label, every
        self.done = self.ok = self.fail = 0
        self.reasons = Counter()
        self.start = time.monotonic()

    def tick(self, ok, reason=None):
        self.done += 1
        if ok:
            self.ok += 1
        else:
            self.fail += 1
            self.reasons[reason or "unknown"] += 1
        if self.done % self.every == 0 or self.done == self.total:
            el = time.monotonic() - self.start
            rate = self.done / el if el else 0
            left = (self.total - self.done) / rate if rate else 0
            log.info("%s progress: %d/%d (%.0f%%) | ok %d | failed %d | %.1f/s | ~%s left",
                     self.label, self.done, self.total, 100 * self.done / max(self.total, 1),
                     self.ok, self.fail, rate, fmt_secs(left))

    def elapsed(self):
        return time.monotonic() - self.start


def _root(e):
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return repr(e)


def fmt_secs(x):
    x = int(x)
    return f"{x // 3600}h{(x % 3600) // 60:02d}m" if x >= 3600 else f"{x // 60}m{x % 60:02d}s"


def step_summary(markdown):
    """Append markdown to the GitHub Actions run page (no-op outside Actions)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(markdown + "\n")


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def today():
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


# ---------- storage helpers ----------

# All data files are gzipped (.gz): GitHub refuses files over 100 MB, and JSON compresses ~10x.
# Appending to a .gz file adds a new gzip member, which every reader handles as one stream.

def _open(path: Path, mode):
    return gzip.open(path, mode + "t", encoding="utf-8") if path.suffix == ".gz" else path.open(mode, encoding="utf-8")


def append_jsonl(path: Path, rec: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with _open(path, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def append_many(path: Path, recs):
    if not recs:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with _open(path, "a") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in recs)


def load_jsonl(path: Path):
    if not path.exists():
        return []
    with _open(path, "r") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_json_atomic(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


class State:
    """Remembers the last hash of every tool and which npm versions were already captured."""

    def __init__(self, path=None):
        self.path = path or DATA / "state.json.gz"
        raw = {}
        if self.path.exists():
            with gzip.open(self.path, "rt", encoding="utf-8") as f:
                raw = json.load(f)
        self.tools = raw.get("tools", {})              # "source|server|tool" -> {sha256, first_seen, last_seen}
        self.versions = set(raw.get("versions", []))   # "pkg@version"
        self.registry_status = raw.get("registry_status", {})  # server name -> status

        self._by_prefix = None

    def _prefix(self, key):
        return key.rsplit("|", 1)[0] + "|"

    def index(self, key):
        if self._by_prefix is not None:
            self._by_prefix.setdefault(self._prefix(key), set()).add(key)

    def keys_for(self, prefix):
        """Tool keys of one server, without scanning every key (fast with 100k+ tools)."""
        if self._by_prefix is None:
            self._by_prefix = {}
            for k in self.tools:
                self._by_prefix.setdefault(self._prefix(k), set()).add(k)
        return self._by_prefix.get(prefix, set())

    def save(self):
        write_json_atomic(self.path, {
            "tools": self.tools,
            "versions": sorted(self.versions),
            "registry_status": self.registry_status,
        })


# ---------- normalisation and hashing ----------

_WS = re.compile(r"[ \t\r\n]+")  # ordinary whitespace only; zero-width chars are kept on purpose


def norm_text(s):
    if s is None:
        return None
    return _WS.sub(" ", unicodedata.normalize("NFC", s)).strip()


def norm_schema(obj):
    """Sort keys recursively and normalise strings inside the schema."""
    if isinstance(obj, dict):
        return {k: norm_schema(obj[k]) for k in sorted(obj)}
    if isinstance(obj, list):
        return [norm_schema(x) for x in obj]
    if isinstance(obj, str):
        return norm_text(obj)
    return obj


def sha256(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def tool_view(t):
    d = t.model_dump(exclude_none=True, by_alias=True) if hasattr(t, "model_dump") else dict(t)
    view = {
        "name": d.get("name"),
        "description": norm_text(d.get("description")),
        "input_schema": norm_schema(d.get("inputSchema", d.get("input_schema"))),
    }
    return view, sha256(view)


# ---------- the core: record only real changes ----------

def record_tools(state: State, source, server_id, version, tools, out_path: Path,
                 published_at=None, full_snapshot=True):
    """
    Write one event per tool that is new or whose hash changed.
    full_snapshot=True means `tools` is the server's complete current list, so tools
    missing from it are recorded as removed (used for live snapshots, not old versions).
    Returns counts.
    """
    counts = {"new": 0, "changed": 0, "readded": 0, "same": 0, "removed": 0}
    counts["duplicate_name"] = 0
    ts = now()
    seen = set()
    rows = []
    for t in tools:
        view, h = tool_view(t)
        key = f"{source}|{server_id}|{view['name']}"
        if key in seen:  # some servers list the same tool name twice; keep the first
            counts["duplicate_name"] += 1
            continue
        seen.add(key)
        prev = state.tools.get(key)
        if prev and prev["sha256"] == h and not prev.get("removed"):
            prev["last_seen"] = ts
            counts["same"] += 1
            continue
        event = "new" if not prev else ("readded" if prev.get("removed") else "changed")
        rows.append({
            "event": event, "source": source, "server_id": server_id, "version": version,
            "captured_at": ts, "published_at": published_at,
            "tool": view["name"], "description": view["description"],
            "input_schema": view["input_schema"], "sha256": h,
            "prev_sha256": prev["sha256"] if prev else None,
        })
        state.index(key)
        state.tools[key] = {"sha256": h, "first_seen": ts if not prev else prev["first_seen"], "last_seen": ts}
        counts[event] += 1
    if full_snapshot:
        prefix = f"{source}|{server_id}|"
        for key in [k for k in state.keys_for(prefix) if k not in seen]:
            if state.tools[key].get("removed"):
                continue
            rows.append({
                "event": "removed", "source": source, "server_id": server_id, "version": version,
                "captured_at": ts, "tool": key[len(prefix):], "prev_sha256": state.tools[key]["sha256"],
            })
            state.tools[key]["removed"] = ts
            counts["removed"] += 1
    append_many(out_path, rows)
    return counts


# ---------- 1. official registry snapshot ----------

def snapshot_registry():
    state = State()
    servers, cursor = [], None
    t0 = time.monotonic()
    page = 0
    log.info("fetching the official MCP Registry: %s/v0.1/servers", REGISTRY)
    with httpx.Client(headers=UA, timeout=30) as c:
        while True:
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            for attempt in range(1, 4):
                try:
                    r = c.get(f"{REGISTRY}/v0.1/servers", params=params)
                    r.raise_for_status()
                    break
                except Exception as e:
                    log.warning("registry page %d attempt %d failed: %s", page + 1, attempt, classify_error(e))
                    if attempt == 3:
                        log.error("registry page %d failed 3 times; stopping with %d entries", page + 1, len(servers))
                        raise
                    time.sleep(5 * attempt)
            body = r.json()
            page += 1
            if page % 20 == 0:
                log.info("registry: %d pages, %d entries so far", page, len(servers) + len(body.get("servers", [])))
            servers.extend(body.get("servers", []))
            cursor = body.get("metadata", {}).get("nextCursor")
            if not cursor:
                break
            time.sleep(1)  # the registry asks for infrequent, polite scraping

    # One file per day, REWRITTEN (not appended), so a second run that day makes no duplicates.
    out = DATA / "registry" / f"registry_{today()}.jsonl.gz"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    uniq = {}
    for s in servers:
        inner = s.get("server", s)
        uniq[(inner.get("name"), inner.get("version"))] = s  # same name+version listed twice -> kept once
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        for s in uniq.values():
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    os.replace(tmp, out)

    # Status changes (e.g. "deleted" = removed for policy violations) are useful labels.
    changes = 0
    for s in uniq.values():
        inner = s.get("server", s)
        meta = s.get("_meta", {}).get("io.modelcontextprotocol.registry/official", {})
        status = meta.get("status") or inner.get("status") or "active"
        name = inner.get("name")
        old = state.registry_status.get(name)
        if old is not None and old != status:
            append_jsonl(DATA / "registry" / f"status_changes_{today()}.jsonl.gz",
                         {"server": name, "from": old, "to": status, "seen_at": now()})
            changes += 1
        state.registry_status[name] = status
    state.save()
    remotes = sum(1 for v in uniq.values() for r in (v.get("server", v).get("remotes") or []))
    npm = sum(1 for v in uniq.values() for p in (v.get("server", v).get("packages") or []) if p.get("registryType") == "npm")
    log.info("registry done in %s: %d pages, %d entries, %d unique name+version, %d npm packages, %d remote endpoints, %d status changes -> %s",
             fmt_secs(time.monotonic() - t0), page, len(servers), len(uniq), npm, remotes, changes, out)
    step_summary(f"### Registry snapshot\n| Pages | Entries | Unique servers | npm packages | Remote endpoints | Status changes |\n|---|---|---|---|---|---|\n| {page} | {len(servers)} | {len(uniq)} | {npm} | {remotes} | {changes} |\n")


def registry_entries(date=None):
    date = date or today()
    for s in load_jsonl(DATA / "registry" / f"registry_{date}.jsonl.gz"):
        yield s.get("server", s)


# ---------- running a server safely and asking for its tools ----------

async def list_tools_stdio(command, args, env=None, timeout=60):
    params = StdioServerParameters(command=command, args=args, env=env or {})
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await asyncio.wait_for(session.initialize(), timeout)
            res = await asyncio.wait_for(session.list_tools(), timeout)
            return res.tools


def dummy_env(pkg_entry):
    """Many servers refuse to start without API keys. Give them fake values."""
    return {v["name"]: "DUMMY_VALUE_FOR_RESEARCH" for v in (pkg_entry.get("environmentVariables") or [])}


def npm_install_into_volume(pkg, version, volume):
    """Network ON, install scripts OFF."""
    subprocess.run(
        ["docker", "run", "--rm", "-v", f"{volume}:/app", "-w", "/app", "node:22-slim",
         "sh", "-c", f"npm init -y >/dev/null && npm i --ignore-scripts --no-audit --no-fund {pkg}@{version}"],
        check=True, capture_output=True, timeout=300,
    )


async def capture_npm_version(pkg, version, env):
    """Network OFF while the server runs; only tools/list is called."""
    volume = f"mcpdrift_{sha256([pkg, version])[:16]}"
    try:
        npm_install_into_volume(pkg, version, volume)
        env_flags = sum((["-e", f"{k}={v}"] for k, v in env.items()), [])
        return await list_tools_stdio(
            "docker",
            ["run", "--rm", "-i", "--network", "none", "--memory", "512m",
             "-v", f"{volume}:/app:ro", "-w", "/app", *env_flags,
             "node:22-slim", "npx", "--no", pkg],
        )
    finally:
        subprocess.run(["docker", "volume", "rm", "-f", volume], capture_output=True)


# ---------- 2. npm backfill ----------

def npm_versions(pkg):
    r = httpx.get(f"{NPM}/{quote(pkg, safe='@')}", headers=UA, timeout=30)
    r.raise_for_status()
    times = r.json().get("time", {})
    return sorted(((v, t) for v, t in times.items() if v not in ("created", "modified")), key=lambda x: x[1])


async def backfill_npm(max_servers, max_versions):
    state = State()
    out = DATA / "tools" / f"tools_npm_{today()}.jsonl.gz"
    errors = DATA / "errors" / f"errors_npm_{today()}.jsonl.gz"
    done, packages = 0, []
    for s in registry_entries():
        for p in s.get("packages") or []:
            if p.get("registryType") == "npm" and p["identifier"] not in [x["identifier"] for x in packages]:
                packages.append(p)  # canonical ID = npm package name, listed once
    log.info("npm backfill: %d npm packages in the registry; this run takes up to %d servers x %d versions",
             len(packages), max_servers, max_versions)
    for p in packages:
        pkg = p["identifier"]
        try:
            versions = npm_versions(pkg)
        except Exception as e:
            log.warning("skip  %s  could not read npm versions: %s", pkg, classify_error(e))
            continue
        log.info("package %s: %d published versions, %d new to capture", pkg, len(versions),
                 sum(1 for v, _ in versions[-max_versions:] if f"{pkg}@{v}" not in state.versions))
        # Oldest first, so "changed" always means "changed from the previous version".
        for version, published in versions[-max_versions:]:
            pv = f"{pkg}@{version}"
            if pv in state.versions:
                continue  # already captured on an earlier run
            try:
                tools = await capture_npm_version(pkg, version, dummy_env(p))
                c = record_tools(state, "npm", pkg, version, tools, out,
                                 published_at=published, full_snapshot=True)
                log.info("ok    %s  tools=%d  %s", pv, len(tools), {k: v for k, v in c.items() if v})
            except Exception as e:
                append_jsonl(errors, {"server_id": pkg, "version": version, "at": now(), "error": repr(e)[:500]})
                log.warning("fail  %s  reason=%s  %s", pv, classify_error(e), repr(e)[:160])
            state.versions.add(pv)  # failures are also marked, so they are not retried forever
            state.save()            # saved after every version, so a stopped job loses nothing
        done += 1
        if done >= max_servers:
            break


# ---------- 3. live remote servers ----------

# API keys for servers that need a login. They come from the GitHub secret MCP_AUTH_JSON
# (or a local, git-ignored keys.local.json), never from the code, and are never logged.
# Format: {"<full URL, host name or domain>": {"<Header-Name>": "<value>"}, ...}
# e.g. {"mcp.example.com": {"Authorization": "Bearer abc123"}, "other.io": {"X-API-Key": "xyz"}}

def load_auth():
    raw = os.environ.get("MCP_AUTH_JSON")
    if not raw and Path("keys.local.json").exists():
        raw = Path("keys.local.json").read_text(encoding="utf-8")
    if not raw:
        return {}
    try:
        auth = json.loads(raw)
    except json.JSONDecodeError as e:
        log.error("MCP_AUTH_JSON is not valid JSON (%s); continuing without API keys", e.msg)
        return {}
    return {k.rstrip("/").lower(): v for k, v in auth.items() if isinstance(v, dict)}


def headers_for(url, auth):
    """Most specific match wins: full URL, then host name, then each parent domain."""
    if not auth:
        return None
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or "").lower()
    candidates = [url.rstrip("/").lower(), host]
    parts = host.split(".")
    candidates += [".".join(parts[i:]) for i in range(1, len(parts) - 1)]
    for c in candidates:
        if c in auth:
            return auth[c]
    return None


async def _list_remote(url, per_server_timeout, headers=None):
    async def go():
        async with _open_http(url, headers) as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                await session.initialize()
                return (await session.list_tools()).tools
    return await asyncio.wait_for(go(), per_server_timeout)


INIT_BODY = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "mcp-drift-study", "version": "1.0"}}}


def http_reason(status, ctype, www_auth, body):
    """Turn a raw HTTP answer into a precise failure reason."""
    b = (body or "").lower()
    if status in (401, 407) or www_auth:
        return "needs login (HTTP 401)"
    if status == 403:
        return "forbidden (HTTP 403)"
    if status == 404:
        return "not found (HTTP 404)"
    if status == 405:
        return "method not allowed (HTTP 405, often an old SSE-only server)"
    if status in (406, 415):
        return f"rejects MCP request format (HTTP {status})"
    if status == 410:
        return "gone (HTTP 410)"
    if status == 429:
        return "rate limited (HTTP 429)"
    if status in (402,):
        return "payment required (HTTP 402)"
    if 500 <= status < 600:
        if status in (502, 503, 504, 530) and any(w in b for w in ("tunnel", "ngrok", "application error", "not running", "is sleeping")):
            return f"dead tunnel or sleeping app (HTTP {status})"
        return f"server error (HTTP {status})"
    if 300 <= status < 400:
        return f"redirect (HTTP {status})"
    if 200 <= status < 300:
        if "text/html" in (ctype or ""):
            return "web page, not an MCP server (HTTP 200 HTML)"
        return f"answered but not valid MCP (HTTP {status})"
    return f"other (HTTP {status})"


async def _diagnose(client, url, headers, timeout):
    """One plain MCP initialize request, to record what the MCP library hides: status code, type and a body snippet."""
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **UA, **(headers or {})}
    try:
        r = await client.post(url, json=INIT_BODY, headers=h, timeout=timeout, follow_redirects=False)
        body = r.text[:300] if "text" in r.headers.get("content-type", "") or "json" in r.headers.get("content-type", "") else ""
        return {"http_status": r.status_code, "content_type": r.headers.get("content-type", "")[:80],
                "www_authenticate": bool(r.headers.get("www-authenticate")),
                "location": r.headers.get("location", "")[:200], "body_snippet": " ".join(body.split())[:200],
                "http_reason": http_reason(r.status_code, r.headers.get("content-type", ""),
                                           r.headers.get("www-authenticate"), body)}
    except Exception as e:
        return {"http_status": None, "http_reason": "no HTTP answer: " + classify_error(e)}


async def snapshot_remote(concurrency=25, per_server_timeout=20, max_servers=None):
    """Ask every public remote server for its tool list, many at a time, each with a hard time limit."""
    state = State()
    out = DATA / "tools" / f"tools_remote_{today()}.jsonl.gz"
    auth = load_auth()
    urls = {}
    skipped_need_headers = 0
    for s in registry_entries():
        for rem in s.get("remotes") or []:
            if rem.get("type") != "streamable-http":
                continue
            u = rem["url"].rstrip("/")
            # Servers that declare required headers are only probed when we hold a key for them.
            if rem.get("headers") and not headers_for(u, auth):
                skipped_need_headers += 1
                continue
            urls.setdefault(u, s.get("name"))  # canonical ID = URL, once
    with_key = sum(1 for u in urls if headers_for(u, auth))
    log.info("API keys loaded for %d hosts/domains; %d endpoints will be probed with a key; "
             "%d endpoints skipped because they declare required headers and we hold no key",
             len(auth), with_key, skipped_need_headers)
    items = list(urls.items())[: max_servers or None]
    sem = asyncio.Semaphore(concurrency)
    prog = Progress(len(items), "remote", every=100)
    counts = Counter()

    async def one(url):
        async with sem:
            try:
                hdrs = headers_for(url, auth)
                tools = await _list_remote(url, per_server_timeout, hdrs)
                c = record_tools(state, "remote", url, today(), tools, out, full_snapshot=True)
                # Who answered today and with which fingerprints: needed for exposure time (RQ1)
                # and for finding copies of a tool on other servers (RQ2).
                pre = f"remote|{url}|"
                snap = {k[len(pre):]: state.tools[k]["sha256"] for k in state.keys_for(pre)
                        if not state.tools[k].get("removed")}
                append_jsonl(DATA / "tools" / f"answered_remote_{today()}.jsonl.gz",
                             {"server_id": url, "day": today(), "tools": snap})
                counts.update({k: v for k, v in c.items()})
                changed = {k: v for k, v in c.items() if v and k != "same"}
                if changed:
                    log.info("CHANGE %s  tools=%d  %s", url, len(tools), changed)
                prog.tick(True)
            except BaseException as e:  # includes timeouts and task-group errors from the SDK
                if isinstance(e, (KeyboardInterrupt, SystemExit)):
                    raise
                reason = classify_error(e)
                rec = {"server_id": url, "at": now(), "reason": reason, "error": _root(e)[:300]}
                # The MCP library hides the HTTP status; ask once more with a plain request to find out why.
                if reason not in ("timeout",):
                    diag = await _diagnose(diag_client, url, headers_for(url, auth), min(per_server_timeout, 15))
                    rec.update(diag)
                    if reason in ("HTTP error response", "other MCP error", "malformed reply", "not found (MCP error)",
                                  "needs auth (MCP error)") or reason.startswith(("connection", "RuntimeError")):
                        reason = rec["reason"] = diag["http_reason"]
                if headers_for(url, auth):
                    reason = rec["reason"] = reason + " [with key]"
                append_jsonl(DATA / "errors" / f"errors_remote_{today()}.jsonl.gz", rec)
                prog.tick(False, reason)

    log.info("remote snapshot: probing %d public endpoints (no login), %d at a time, %ds limit each",
             len(items), concurrency, per_server_timeout)
    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=concurrency)) as diag_client:
        await asyncio.gather(*(one(u) for u, _ in items))
    state.save()
    log.info("remote snapshot done in %s: %d answered, %d failed", fmt_secs(prog.elapsed()), prog.ok, prog.fail)
    log.info("tool events: new=%d changed=%d removed=%d re-added=%d unchanged=%d",
             counts["new"], counts["changed"], counts["removed"], counts["readded"], counts["same"])
    for reason, n in prog.reasons.most_common():
        log.info("failure reason: %-28s %d", reason, n)
    rows = "\n".join(f"| {r} | {n} |" for r, n in prog.reasons.most_common())
    step_summary(f"### Remote snapshot\n| Endpoints | Answered | Failed | Duration |\n|---|---|---|---|\n"
                 f"| {len(items)} | {prog.ok} | {prog.fail} | {fmt_secs(prog.elapsed())} |\n\n"
                 f"| New tools | Changed | Removed | Re-added | Unchanged |\n|---|---|---|---|---|\n"
                 f"| {counts['new']} | {counts['changed']} | {counts['removed']} | {counts['readded']} | {counts['same']} |\n\n"
                 f"| Failure reason | Count |\n|---|---|\n{rows}\n")


# ---------- 4. report and dedupe ----------

def report():
    """Totals for today's files (older days live in the GitHub release for that date)."""
    rows = load_jsonl(DATA / "tools" / f"tools_npm_{today()}.jsonl.gz") + load_jsonl(DATA / "tools" / f"tools_remote_{today()}.jsonl.gz")
    events = {}
    for r in rows:
        events[r["event"]] = events.get(r["event"], 0) + 1
    defs = [r["sha256"] for r in rows if r.get("sha256")]
    servers = {r["server_id"] for r in rows}
    stats = {
        "servers": len(servers),
        "events": events,
        "definition_rows": len(defs),
        "unique_definitions": len(set(defs)),  # forks/copies with identical tools count once
        "duplicate_rows_by_hash": len(defs) - len(set(defs)),
        "status_changes": len(load_jsonl(DATA / "registry" / f"status_changes_{today()}.jsonl.gz")),
    }
    for k, v in stats.items():
        log.info("report: %-24s %s", k, v)
    step_summary("### Dataset so far\n| Measure | Value |\n|---|---|\n" + "\n".join(f"| {k} | {v} |" for k, v in stats.items()))



def dedupe(path):
    """Clean a file written by an older crawler version: keep the first row per unique key."""
    p = Path(path)
    seen, kept = set(), []
    rows = load_jsonl(p)
    for r in rows:
        key = (r.get("source"), r.get("server_id", r.get("server")), r.get("version"),
               r.get("tool"), r.get("sha256"), r.get("event"))
        if key not in seen:
            seen.add(key)
            kept.append(r)
    tmp = p.with_name(p.name + ".tmp")
    with (gzip.open(tmp, "wt", encoding="utf-8") if p.suffix == ".gz" else tmp.open("w", encoding="utf-8")) as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in kept)
    os.replace(tmp, p)
    log.info("%s: kept %d, removed %d duplicates", p, len(kept), len(rows) - len(kept))


# ---------- 5. CSV export (for the daily email) ----------

def export_csv(max_mb=18, date=None):
    """Write today's results as CSV files in data/csv/ and zip them for email.
    Files too big to email are left out of the zip and stay in the GitHub release."""
    import csv, zipfile
    from urllib.parse import urlparse
    d = date or today()
    outdir = DATA / "csv"
    outdir.mkdir(parents=True, exist_ok=True)
    written = []

    def write(name, header, rows):
        p = outdir / f"{name}_{d}.csv"
        with p.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            n = 0
            for r in rows:
                w.writerow(r)
                n += 1
        written.append((p, n))
        log.info("csv: %s  rows=%d  %.1f MB", p.name, n, p.stat().st_size / 1e6)

    errs = load_jsonl(DATA / "errors" / f"errors_remote_{d}.jsonl.gz")
    tools = load_jsonl(DATA / "tools" / f"tools_remote_{d}.jsonl.gz")
    status = load_jsonl(DATA / "registry" / f"status_changes_{d}.jsonl.gz")

    write("failures", ["server_url", "domain", "reason", "http_status", "content_type", "body_snippet", "library_error"],
          ((e["server_id"], urlparse(e["server_id"]).hostname, e.get("reason", ""), e.get("http_status", ""),
            e.get("content_type", ""), e.get("body_snippet", ""), e.get("error", "")[:300]) for e in errs))
    write("needs_login", ["server_url", "domain", "error"],
          ((e["server_id"], urlparse(e["server_id"]).hostname, e.get("error", "")[:300]) for e in errs if any(w in e.get("reason", "") for w in ("auth", "login", "401"))))
    # Changes = everything except first sightings. On day 1 every tool is "new", so this is small after day 1.
    write("tool_changes", ["event", "server_url", "tool", "captured_at", "sha256", "prev_sha256", "description"],
          ((t["event"], t["server_id"], t["tool"], t["captured_at"], t.get("sha256", ""), t.get("prev_sha256", ""),
            (t.get("description") or "")[:2000]) for t in tools if t["event"] != "new"))
    write("new_tools", ["server_url", "tool", "captured_at", "sha256", "description"],
          ((t["server_id"], t["tool"], t["captured_at"], t.get("sha256", ""), (t.get("description") or "")[:2000])
           for t in tools if t["event"] == "new"))
    write("registry_status_changes", list(status[0].keys()) if status else ["none"],
          (list(r.values()) for r in status))

    reasons = Counter(e.get("reason", "") for e in errs)
    events = Counter(t["event"] for t in tools)
    summary = [("date", d), ("servers_failed", len(errs)), ("tool_events_total", len(tools))]
    summary += [(f"event_{k}", v) for k, v in events.most_common()]
    summary += [(f"failure_{k}", v) for k, v in reasons.most_common()]
    write("summary", ["measure", "value"], summary)

    # Llama results, if the processing step ran
    proc = Path("processed")
    llama = {}
    if (proc / "research_summary.csv").exists():
        llama = dict(list(csv.reader(open(proc / "research_summary.csv", encoding="utf-8")))[1:])
        import shutil
        for name in ("research_summary.csv", "research_changes.csv.gz"):
            if (proc / name).exists():
                dst = outdir / name.replace(".csv", f"_llama_{d}.csv")
                shutil.copy(proc / name, dst)
                written.append((dst, 0))

    # Zip what fits in an email; anything larger is only in the release.
    zpath = outdir / f"mcp_drift_{d}.zip"
    left_out = []
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for p, _ in written:
            z.write(p, p.name)
            if zpath.stat().st_size > max_mb * 1e6:
                left_out.append(p.name)
    if left_out:  # rebuild without the big ones
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for p, _ in written:
                if p.name not in left_out:
                    z.write(p, p.name)
    log.info("email zip: %s  %.1f MB; too big to email (in the release instead): %s",
             zpath.name, zpath.stat().st_size / 1e6, ", ".join(left_out) or "none")
    sent = dt.datetime.now(dt.timezone(dt.timedelta(hours=5)))  # Pakistan time
    ev = lambda k: events.get(k, 0)
    probed = len(errs) + len({t["server_id"] for t in tools}) if tools else None
    auth = sum(v for k, v in reasons.items() if "auth" in k)
    notfound = sum(v for k, v in reasons.items() if "not found" in k)
    httperr = reasons.get("HTTP error response", 0)
    conn = reasons.get("connection failed", 0) + reasons.get("timeout", 0)
    body = [
        f"MCP drift study: daily results for {d}",
        f"Emailed on {sent:%A %d %B %Y, %I:%M %p} (Pakistan time)",
        "",
        "WHAT HAPPENED TODAY",
        f"The crawler asked every public MCP server in the official registry for its list of tools. "
        f"{len(errs):,} servers did not answer properly; the rest answered and their tools were compared "
        f"with what we saw last time.",
        "",
        "TOOL CHANGES (the main result of the study)",
        f"- New tools seen for the first time: {ev('new'):,}",
        f"- Tools whose description or input schema CHANGED: {ev('changed'):,}",
        f"- Tools REMOVED from a server: {ev('removed'):,}",
        f"- Tools that came BACK after being removed: {ev('readded'):,}",
        "A changed tool means the server now tells AI agents something different about what that tool does or accepts. "
        "These are the cases the study looks at for silent, risky changes (\"tool drift\"). "
        "On the first day every tool counts as new, so changes only show up from the second day on.",
        "",
        "SERVERS THAT FAILED (the reason each server actually gave, from its HTTP answer)",
        *[f"- {k}: {v:,}" for k, v in reasons.most_common(10)],
        "",
        *([
            "WHAT LLAMA FOUND (llama3.2:3b, run locally on the GitHub machine)",
            f"- Changes labelled today: " + ", ".join(f"{k.replace('change_type_today_', '')} {v}" for k, v in llama.items()
                                                       if k.startswith("change_type_today_")) or "- No changes to label today",
            f"- Tool definitions labelled so far: {llama.get('tools_labelled_total', 0)} "
            f"(still queued: {llama.get('tools_still_queued', 0)}; the queue shrinks each day)",
            "- Labels so far: " + ", ".join(f"{k[6:]} {v}" for k, v in llama.items() if k.startswith("label_")),
            "'injection_added' and 'scope_widening' are the risky change types; check those rows first in research_changes.",
            "Llama labels are a first pass: check a sample by hand before reporting them as results.",
            "",
        ] if llama else []),
        f"REGISTRY: {len(status):,} servers changed status in the registry today (for example, taken down for policy reasons).",
        "",
        "ATTACHED CSV FILES (in the zip)",
        "- summary: the totals above",
        "- tool_changes: every changed, removed or returning tool, with old and new hashes and the description",
        "- new_tools: tools seen for the first time",
        "- failures: every failed server and why",
        "- needs_login: servers that asked for a login",
        "- registry_status_changes: registry status changes",
        "- research_summary_llama / research_changes_llama: Llama's labels (all changes so far, with old and new text)",
        "",
        "Also attached: research_metrics_<date>.xlsx, one workbook with every Paper 1 number so far "
        "(RQ1 burden, Kaplan-Meier, bootstrap; RQ2 propagation; RQ3 change types; label check). "
        "Each number sits next to its formula and inputs. Start with the Summary sheet; formulas are on Confluence page 4a.",
        "",
        "Full processed dataset (all tools with features and Llama labels): "
        "https://github.com/aaydee99/mcp-drift-study/releases/tag/processed",
    ]
    if left_out:
        body += ["", "Too big to email (download from the link below): " + ", ".join(left_out)]
    body += ["", "All files for this day: https://github.com/aaydee99/mcp-drift-study/releases/tag/data-" + d,
             "", "This is an automatic daily email. Each day's results are replies in this same thread."]
    (outdir / "email_body.txt").write_text("\n".join(body), encoding="utf-8")


def _run(a):
    if a.cmd == "snapshot-registry":
        snapshot_registry()
    elif a.cmd == "backfill-npm":
        asyncio.run(backfill_npm(a.max_servers, a.max_versions))
    elif a.cmd == "snapshot-remote":
        asyncio.run(snapshot_remote(a.concurrency, a.timeout, a.max_servers))
    elif a.cmd == "report":
        report()
    elif a.cmd == "export-csv":
        export_csv(date=a.date)
    elif a.cmd == "dedupe":
        dedupe(a.file)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot-registry")
    b = sub.add_parser("backfill-npm")
    b.add_argument("--max-servers", type=int, default=20)
    b.add_argument("--max-versions", type=int, default=10)
    r = sub.add_parser("snapshot-remote")
    r.add_argument("--concurrency", type=int, default=100)
    r.add_argument("--timeout", type=int, default=30)
    r.add_argument("--max-servers", type=int, default=None)
    sub.add_parser("report")
    x = sub.add_parser("export-csv")
    x.add_argument("--date", default=None, help="which day's files to export (default today, UTC)")
    d = sub.add_parser("dedupe")
    d.add_argument("file")
    a = ap.parse_args()
    setup_logging(a.cmd)
    _t0 = time.monotonic()
    try:
        _run(a)
    except Exception:
        log.exception("%s crashed", a.cmd)
        raise
    finally:
        log.info("=== %s finished in %s ===", a.cmd, fmt_secs(time.monotonic() - _t0))

