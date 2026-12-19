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
import hashlib
import json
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

try:  # newer MCP SDK: yields (read, write)
    from mcp.client.streamable_http import streamable_http_client as _http_client
except ImportError:  # older SDK: yields (read, write, get_session_id)
    from mcp.client.streamable_http import streamablehttp_client as _http_client

REGISTRY = "https://registry.modelcontextprotocol.io"
NPM = "https://registry.npmjs.org"
DATA = Path("data")
UA = {"User-Agent": "mcp-drift-study (university research; contact: YOUR_EMAIL)"}


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def today():
    return dt.date.today().isoformat()


# ---------- storage helpers ----------

def append_jsonl(path: Path, rec: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def load_jsonl(path: Path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_json_atomic(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


class State:
    """Remembers the last hash of every tool and which npm versions were already captured."""

    def __init__(self, path=None):
        self.path = path or DATA / "state.json"
        raw = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        self.tools = raw.get("tools", {})              # "source|server|tool" -> {sha256, first_seen, last_seen}
        self.versions = set(raw.get("versions", []))   # "pkg@version"
        self.registry_status = raw.get("registry_status", {})  # server name -> status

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
    ts = now()
    seen = set()
    for t in tools:
        view, h = tool_view(t)
        key = f"{source}|{server_id}|{view['name']}"
        seen.add(key)
        prev = state.tools.get(key)
        if prev and prev["sha256"] == h and not prev.get("removed"):
            prev["last_seen"] = ts
            counts["same"] += 1
            continue
        event = "new" if not prev else ("readded" if prev.get("removed") else "changed")
        append_jsonl(out_path, {
            "event": event, "source": source, "server_id": server_id, "version": version,
            "captured_at": ts, "published_at": published_at,
            "tool": view["name"], "description": view["description"],
            "input_schema": view["input_schema"], "sha256": h,
            "prev_sha256": prev["sha256"] if prev else None,
        })
        state.tools[key] = {"sha256": h, "first_seen": ts if not prev else prev["first_seen"], "last_seen": ts}
        counts[event] += 1
    if full_snapshot:
        prefix = f"{source}|{server_id}|"
        for key in [k for k in state.tools if k.startswith(prefix) and k not in seen]:
            if state.tools[key].get("removed"):
                continue
            append_jsonl(out_path, {
                "event": "removed", "source": source, "server_id": server_id, "version": version,
                "captured_at": ts, "tool": key[len(prefix):], "prev_sha256": state.tools[key]["sha256"],
            })
            state.tools[key]["removed"] = ts
            counts["removed"] += 1
    return counts


# ---------- 1. official registry snapshot ----------

def snapshot_registry():
    state = State()
    servers, cursor = [], None
    with httpx.Client(headers=UA, timeout=30) as c:
        while True:
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            r = c.get(f"{REGISTRY}/v0.1/servers", params=params)
            r.raise_for_status()
            body = r.json()
            servers.extend(body.get("servers", []))
            cursor = body.get("metadata", {}).get("nextCursor")
            if not cursor:
                break
            time.sleep(1)  # the registry asks for infrequent, polite scraping

    # One file per day, REWRITTEN (not appended), so a second run that day makes no duplicates.
    out = DATA / "registry" / f"{today()}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    uniq = {}
    for s in servers:
        inner = s.get("server", s)
        uniq[(inner.get("name"), inner.get("version"))] = s  # same name+version listed twice -> kept once
    with tmp.open("w", encoding="utf-8") as f:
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
            append_jsonl(DATA / "registry" / "status_changes.jsonl",
                         {"server": name, "from": old, "to": status, "seen_at": now()})
            changes += 1
        state.registry_status[name] = status
    state.save()
    print(f"saved {len(uniq)} unique registry entries to {out}; {changes} status changes")


def registry_entries(date=None):
    date = date or today()
    for s in load_jsonl(DATA / "registry" / f"{date}.jsonl"):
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
    out = DATA / "tools" / "npm.jsonl"
    errors = DATA / "errors" / "npm.jsonl"
    done, packages = 0, []
    for s in registry_entries():
        for p in s.get("packages") or []:
            if p.get("registryType") == "npm" and p["identifier"] not in [x["identifier"] for x in packages]:
                packages.append(p)  # canonical ID = npm package name, listed once
    for p in packages:
        pkg = p["identifier"]
        # Oldest first, so "changed" always means "changed from the previous version".
        for version, published in npm_versions(pkg)[-max_versions:]:
            pv = f"{pkg}@{version}"
            if pv in state.versions:
                continue  # already captured on an earlier run
            try:
                tools = await capture_npm_version(pkg, version, dummy_env(p))
                c = record_tools(state, "npm", pkg, version, tools, out,
                                 published_at=published, full_snapshot=True)
                print(f"ok   {pv}: {c}")
            except Exception as e:
                append_jsonl(errors, {"server_id": pkg, "version": version, "at": now(), "error": repr(e)[:500]})
                print(f"fail {pv}: {e!r}"[:200])
            state.versions.add(pv)  # failures are also marked, so they are not retried forever
            state.save()            # saved after every version, so a stopped job loses nothing
        done += 1
        if done >= max_servers:
            break


# ---------- 3. live remote servers ----------

async def _list_remote(url, per_server_timeout):
    async def go():
        async with _http_client(url) as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                await session.initialize()
                return (await session.list_tools()).tools
    return await asyncio.wait_for(go(), per_server_timeout)


async def snapshot_remote(concurrency=25, per_server_timeout=20, max_servers=None):
    """Ask every public remote server for its tool list, many at a time, each with a hard time limit."""
    state = State()
    out = DATA / "tools" / "remote.jsonl"
    urls = {}
    for s in registry_entries():
        for rem in s.get("remotes") or []:
            if rem.get("type") == "streamable-http" and not rem.get("headers"):
                urls.setdefault(rem["url"].rstrip("/"), s.get("name"))  # canonical ID = URL, once
    items = list(urls.items())[: max_servers or None]
    sem = asyncio.Semaphore(concurrency)
    ok = fail = 0

    async def one(url):
        nonlocal ok, fail
        async with sem:
            try:
                tools = await _list_remote(url, per_server_timeout)
                c = record_tools(state, "remote", url, today(), tools, out, full_snapshot=True)
                ok += 1
                print(f"ok   {url}: {c}", flush=True)
            except BaseException as e:  # includes timeouts and task-group errors from the SDK
                if isinstance(e, (KeyboardInterrupt, SystemExit)):
                    raise
                fail += 1
                append_jsonl(DATA / "errors" / "remote.jsonl",
                             {"server_id": url, "at": now(), "error": repr(e)[:300]})

    print(f"probing {len(items)} remote servers, {concurrency} at a time, {per_server_timeout}s each", flush=True)
    await asyncio.gather(*(one(u) for u, _ in items))
    state.save()
    print(f"remote snapshot done: {ok} answered, {fail} failed or timed out", flush=True)


# ---------- 4. report and dedupe ----------

def report():
    rows = load_jsonl(DATA / "tools" / "npm.jsonl") + load_jsonl(DATA / "tools" / "remote.jsonl")
    events = {}
    for r in rows:
        events[r["event"]] = events.get(r["event"], 0) + 1
    defs = [r["sha256"] for r in rows if r.get("sha256")]
    servers = {r["server_id"] for r in rows}
    print(json.dumps({
        "servers": len(servers),
        "events": events,
        "definition_rows": len(defs),
        "unique_definitions": len(set(defs)),  # forks/copies with identical tools count once
        "duplicate_rows_by_hash": len(defs) - len(set(defs)),
        "status_changes": len(load_jsonl(DATA / "registry" / "status_changes.jsonl")),
    }, indent=2))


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
    tmp = p.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept), encoding="utf-8")
    os.replace(tmp, p)
    print(f"{p}: kept {len(kept)}, removed {len(rows) - len(kept)} duplicates")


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
    d = sub.add_parser("dedupe")
    d.add_argument("file")
    a = ap.parse_args()

    if a.cmd == "snapshot-registry":
        snapshot_registry()
    elif a.cmd == "backfill-npm":
        asyncio.run(backfill_npm(a.max_servers, a.max_versions))
    elif a.cmd == "snapshot-remote":
        asyncio.run(snapshot_remote(a.concurrency, a.timeout, a.max_servers))
    elif a.cmd == "report":
        report()
    elif a.cmd == "dedupe":
        dedupe(a.file)
