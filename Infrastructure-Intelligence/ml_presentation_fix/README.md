# Infrastructure Intelligence — ML presentation fix

This patch corrects the misleading ML validation status and improves the ML dashboard without fabricating model-performance metrics.

## Apply in Ubuntu/WSL

1. Copy this ZIP into your Ubuntu project folder (or extract it there).
2. From `~/ii-final-release/Infrastructure-Intelligence`, run:

```bash
python3 /path/to/extracted/ml_presentation_fix/apply_fix.py "$PWD"
```

If the extracted folder is inside the project root, for example `ml_presentation_fix`, run:

```bash
python3 ml_presentation_fix/apply_fix.py "$PWD"
```

The script creates timestamped backups of both files, checks the backend patch target before editing, and runs `py_compile` on the backend.

## What changes

- A model with completed unsupervised chronological diagnostics is labelled **Unsupervised diagnostics**, not **warning** or **passed**.
- Actual drift warnings and data-quality problems remain visible.
- Dashboard adds mean seed agreement and mean holdout flagged-rate indicators. These are explicitly labelled diagnostics, not accuracy or false-positive rate.
- Existing independent labelled evaluation continues to show accuracy, precision, recall, F1, specificity, balanced accuracy, ROC-AUC and PR-AUC only when the verified ground-truth evaluation is ready.
- The stale `auto contamination` rationale is updated to match `contamination=0.01`.

## Rebuild

Because the UI is served from the API image, rebuild the API after applying:

```bash
docker compose build api && docker compose up -d api
```

Then refresh the browser. This patch does not alter model files, DB data, or Docker volumes. **No retraining is needed** just to correct the misleading warning and dashboard presentation. Retrain only if you also want the backend metadata for the next model version to carry the corrected status/rationale.
