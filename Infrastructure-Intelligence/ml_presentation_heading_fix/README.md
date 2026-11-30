# ML dashboard heading fix

This patch fixes card calls that passed DOM elements as card subtitles, causing headings such as
`Primary Isolation Forest model ([object HTMLDivElement])`.

It introduces a small `contentCard` helper and uses it for the multi-element cards:
- Primary Isolation Forest model
- Ground truth & independent ML evaluation
- ML model health & validation
- Observation investigation

It backs up the current `frontend/incident-room/js/views/ml.js` before replacement.
No backend, model, or database files are changed. No retraining is required.

Apply from the project root:
```bash
python3 ml_presentation_heading_fix/apply_heading_fix.py "$PWD"
```

Then rebuild/restart the API image if the frontend is baked into it:
```bash
docker compose build api && docker compose up -d api
```
