# Processing the data with Ollama (Paper 1)

Ollama runs a model; it does not train one. The plan is to give a small model clear labelling instructions and examples,
check its labels against yours, and fine-tune only if the check fails.

Why not send every tool to the model: day 1 has 313,214 unique tool definitions. A 3B model on an 8 GB Mac labels
roughly one tool every 2–4 seconds, which would take about two weeks. Cheap rules go over everything first, and the
model labels about 10,000 tools: every strongly flagged one, a sample of weakly flagged ones, and a random control group.

## 0. Setup (once, on your Mac)

    brew install ollama          # or the app from ollama.com
    ollama pull qwen2.5:3b       # fits 8 GB; llama3.2:3b is an alternative
    pip install httpx pandas
    git clone https://github.com/aaydee99/mcp-drift-study && cd mcp-drift-study

Download the day's tools file from the release `data-YYYY-MM-DD` (asset `tools_remote_YYYY-MM-DD.jsonl.gz`).

## 1–3. Load, de-duplicate, rule features   (~1 minute)

    python analysis/extract.py tools_remote_2026-12-20.jsonl.gz --out analysis/out

Gives `unique_tools.csv.gz` (one row per unique definition, with copy counts and features) and `candidates.jsonl`.

## 4. Label with Ollama   (~6–10 hours for 10,000 tools; leave it overnight, plugged in)

    python analysis/ollama_label.py analysis/out/candidates.jsonl --model qwen2.5:3b --limit 50   # quick test first
    python analysis/ollama_label.py analysis/out/candidates.jsonl --model qwen2.5:3b              # full run

It can be stopped and restarted; finished items are skipped. Close other apps so the model has memory.

## 5. Check the model against your own labels   (most important step for the paper)

    python analysis/handlabel_sheet.py analysis/out/candidates.jsonl --n 300

Fill `label` in `analysis/out/hand_labels.csv` yourself (benign / suspicious / malicious). Ask a classmate to fill
`label_2` on the same rows without seeing yours. Then:

    python analysis/validate.py analysis/out/hand_labels.csv analysis/out/labels_tool_qwen2.5_3b.jsonl

Report both numbers: human-vs-human kappa (shows the labels themselves are reliable) and model-vs-you
accuracy, kappa, precision and recall. Rough guide: kappa 0.6+ is usable, 0.8+ is strong.

## 6. Tables for the paper

    python analysis/summarize.py analysis/out/unique_tools.csv.gz analysis/out/labels_tool_qwen2.5_3b.jsonl

Prints prevalence of each risk feature with 95% Wilson confidence intervals, and model labels by group.

## From day 2: label the changes

The daily email's `tool_changes` CSV and the release's `tools_remote_*` files hold every changed tool with old and new
hashes. Build a file with one line per change, `{"id": ..., "old": {tool, description, input_schema}, "new": {...}}`,
and run:

    python analysis/ollama_label.py changes.jsonl --mode change --model qwen2.5:3b

Each change gets cosmetic / functional / scope_widening / injection_added / removal. There are few changes per day,
so this part is fast.

## Optional: fine-tune (only if step 5 shows the model is not good enough)

Label more by hand first (about 600–1,000 tools), keep 200 of them aside as a test set the model never sees, then:

    python analysis/finetune/prepare_lora_data.py analysis/out/hand_labels.csv analysis/out/candidates.jsonl
    pip install mlx-lm
    mlx_lm.lora --model Qwen/Qwen2.5-1.5B-Instruct --train --data analysis/finetune/data \
        --batch-size 1 --num-layers 8 --iters 600 --adapter-path analysis/finetune/adapters
    mlx_lm.fuse --model Qwen/Qwen2.5-1.5B-Instruct --adapter-path analysis/finetune/adapters \
        --save-path analysis/finetune/fused

Then convert `fused` to GGUF with llama.cpp's `convert_hf_to_gguf.py`, create a `Modelfile` with
`FROM ./model.gguf`, and run `ollama create mcp-labeller -f Modelfile`. Use `--model mcp-labeller` in step 4 and
re-run step 5 on the held-out test set. On 8 GB use the 1.5B model for training; 3B may run out of memory.

## What to write in the method section

- Model name and size, `prompt.py`'s LABEL_VERSION, temperature 0 and seed 1 (so the labels can be reproduced).
- Rules decide which tools the model sees; the control group estimates what the rules miss.
- Human agreement (kappa), then model agreement with humans, on a stratified sample.
