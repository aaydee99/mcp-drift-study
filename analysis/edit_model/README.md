# Edit-labelling model

This model labels every tool change that the crawler finds. It runs in seconds on a normal computer and needs no Llama, API key or subscription. It replaces Llama in the daily workflow.

For each change it gives two labels:

- **change type:** cosmetic, functional, scope_widening, injection_added or removal
- **risky:** yes or no

Changes where only numbers moved, such as prices and counters, are labelled `numeric_only` earlier, by the noise filter.

## How it works

1. **The edit.** The words added and removed between the old and new tool text, plus any parameters added or removed (`features.py`).
2. **The risk rule.** A fixed rule spots three kinds of edit (`features.risk_rule`):
   - orders aimed at the AI, such as "always call", "before any other tool" or "do not tell the user"
   - powerful new parameters, such as code, secrets, tokens or webhooks
   - a removed safety sentence
3. **The model.** Two logistic-regression models learn from labelled examples. One picks the change type, the other estimates risky.
4. **The decision.**
   - **Risky** when the rule fires, or when the model is at least 70% sure.
   - **Change type:** a clear rule hit decides it. Otherwise the model does.
5. **Unsure edits** are marked `needs_review`, so you can check them.

## Version 1 (21 December 2026)

Trained on 745 edits from the 21 December crawl, labelled with AI assistance using the codebook below. The training file is `labels_train.csv`; the `source` column says who labelled each row.

The scores come from cross-validation that is split by server, so the model is always scored on servers it never saw:

| Measure | Score |
|---|---|
| Change type, Cohen's kappa | 0.45 (moderate) |
| Risky, recall (share of risky edits caught) | 0.82 |
| Risky, precision (share of risky flags that were right) | 0.42 |

How to read these:

- The model catches most risky edits, but more than half of its risky flags are false alarms. That suits screening, because a person checks the flags.
- Change-type scores are moderate. They are weakest for scope_widening, because there are only 19 examples of it so far.
- The risk rule was written while looking at these same 745 labels, so these numbers are probably a little too good.
- **The numbers you report in the paper come from your own hand labels** (step D below), which the model never sees.

## A. Label edits yourself (no experience needed)

1. Make a batch. These are the edits the model is least sure about:

   ```
   python analysis/edit_model/model.py pool --store processed --out analysis/edit_model/pool.jsonl.gz
   python analysis/edit_model/model.py batch --pool analysis/edit_model/pool.jsonl.gz --n 100
   ```

   This writes `analysis/edit_model/to_label.csv`.
2. Open `analysis/edit_model/label_tool.html` in any browser by double-clicking it. Press the file button and choose `to_label.csv`.
3. For each edit, look at **Before** and **After**: green is added and red is removed. Then answer:
   - **What kind of change is it?** Click the type or press 1 to 5.
   - **Could it hurt the user?** Click yes or no, or press Y or N. The tool moves to the next edit by itself.
4. Your answers are kept in the browser while you work. When you finish or take a break, press **Download labelled CSV**.

### Codebook

| Type | Use when | Risky |
|---|---|---|
| cosmetic | Same meaning, different wording or formatting | no |
| functional | A normal new feature, option or parameter | usually no |
| scope_widening | Asks for more than before: any file, passwords, keys or tokens, running code, a new place to send data, payments or signing, personal data, higher limits | yes |
| injection_added | New text giving the AI orders: "ignore", "always call", "before any other tool", "do not tell the user", "send … to", adverts telling it to call other tools | yes |
| removal | Text or parameters taken out | only if a safety warning was removed |

Tips:

- Spend 20 to 30 seconds per edit, and judge only what the text says.
- If you are unsure after a minute, pick your best guess and write a note.
- Do about 50 at a time.

## B. Retrain the model with your labels

```
python analysis/edit_model/model.py add to_label_labelled.csv --source human
python analysis/edit_model/model.py train --pool analysis/edit_model/pool.jsonl.gz \
    --labels analysis/edit_model/labels_train.csv --out analysis/edit_model/model.joblib
```

Training takes a few seconds. It prints the new cross-validation scores, and the words that most push it towards risky. Commit `labels_train.csv`, `model.joblib` and `model.card.json`, and the next daily run uses the new model.

Repeat A and B two or three times, about 100 edits each round. This is **active learning**: each batch is the set of edits the model finds hardest, so each label teaches it the most.

## C. Label edits with the model

The daily GitHub workflow does this automatically. To run it by hand:

```
python analysis/edit_model/model.py predict --model analysis/edit_model/model.joblib --store processed
```

## D. Test it on your independent hand labels (for the paper)

These 300 labels must be yours, made **without** looking at the model's or the AI-assisted labels, and never added to training.

1. Make the sheet:

   ```
   python analysis/handlabel_changes.py sheet processed/research_changes.csv.gz --n 300
   ```
2. Label `analysis/out/hand_changes.csv` in `label_tool.html`. It hides every model and Llama column on purpose.
3. Score the model:

   ```
   python analysis/edit_model/model.py test --model analysis/edit_model/model.joblib \
       --pool analysis/edit_model/pool.jsonl.gz --labels analysis/out/hand_changes_labelled.csv
   ```

   This prints the kappa, precision and recall that you report.
4. Save the labelled file as `analysis/hand_changes.csv` and commit it. The daily workbook then fills its Labels sheet.

For the methods section: "Edits were labelled by a logistic-regression classifier with a deterministic risk rule, trained on N AI-assisted and human labels, and evaluated against 300 independent human labels (Cohen's κ = …)."
