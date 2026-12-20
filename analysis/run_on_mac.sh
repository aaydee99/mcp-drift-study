#!/bin/bash
# Label the queued tool definitions on your Mac (Apple chips run Llama on the GPU, far faster than GitHub's CPU),
# then upload the results back to the "processed" release so the daily run and the email include them.
#
#   brew install ollama gh && gh auth login && ollama pull llama3.2:3b
#   bash analysis/run_on_mac.sh 480        # minutes to run (default 480 = 8 hours; leave it overnight, plugged in)
#
# Safe to stop with Ctrl+C at any time: everything labelled so far is kept. Run it again to continue.
# Do not run it while the daily GitHub run is processing (around 08:00-12:00 Pakistan time), or the two may overwrite each other.
set -e
MIN=${1:-480}
REPO=aaydee99/mcp-drift-study
cd "$(dirname "$0")/.."
pip3 install -q httpx
mkdir -p processed
echo "Downloading the processed data..."
gh release download processed -R $REPO -D processed --clobber
pgrep -x ollama >/dev/null || (ollama serve >/tmp/ollama.log 2>&1 &) ; sleep 3
caffeinate -i python3 analysis/process_daily.py --store processed --model llama3.2:3b --minutes "$MIN" || true
echo "Uploading the results..."
gh release upload processed processed/* --clobber -R $REPO
echo "Done. Results: https://github.com/$REPO/releases/tag/processed"
