# MCP drift study

Research instrument for the FYP "How often do AI agent tools change after approval? A longitudinal study of MCP tool drift, with Orvane as the defense" (Abdullah Akhtar, BSCS, MYU).

The crawler records MCP tool definitions over time and stores a row only when a tool's definition really changes.

## Data sources
- Official MCP Registry (public read-only API, queried once a day)
- npm version history of registry servers (backfill of past versions)
- Live remote MCP servers that need no login

## How it runs
A GitHub Actions workflow (`.github/workflows/mcp-drift.yml`) runs every day and commits the results to `data/`.
The npm backfill is started by hand: Actions tab, "MCP drift crawler", Run workflow, mode `backfill`.

`data/state.json` remembers the last hash of every tool and every package version already captured. It is what stops duplicates across runs, so never delete it.

## Commands
```
pip install mcp httpx
python mcp_drift_crawler.py snapshot-registry
python mcp_drift_crawler.py snapshot-remote
python mcp_drift_crawler.py backfill-npm --max-servers 20 --max-versions 10
python mcp_drift_crawler.py report
```

## Ethics
- Only `tools/list` is called; no tool is ever executed.
- Packaged servers run in Docker with networking off and install scripts disabled.
- Servers that need a login are skipped, never bypassed.
- Malicious servers found are reported to their registry before publication.

## Where the data is

The data files are too big for git (GitHub refuses files over 100 MB), so each run uploads them to a GitHub Release named `data-YYYY-MM-DD`:

- `registry/YYYY-MM-DD.jsonl.gz`: the full registry listing for that day
- `tools/remote_YYYY-MM-DD.jsonl.gz`: tool events found that day (new, changed, removed, re-added)
- `errors/remote_YYYY-MM-DD.jsonl.gz`: servers that failed, with the reason
- `registry/status_changes_YYYY-MM-DD.jsonl.gz`: registry status changes

The release `state` holds `state.json.gz`, the last hash of every tool, which the next run downloads. Only the logs in `data/logs/` are committed to git.

To download everything: `gh release list -R aaydee99/mcp-drift-study` and then `gh release download data-YYYY-MM-DD -R aaydee99/mcp-drift-study`.
