# Night Watch

Independent implementation of the Night Watch challenge, using Python and FastAPI.
No LLM API key is needed.

## Run locally

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn app:app --host 0.0.0.0 --port 8000
```

Check the health endpoint:

```bash
curl http://localhost:8000/health
```

Expected: HTTP 200 with `{"status":"ok"}`.

## Current progress

Steps 1–2: HTTP skeleton and isolated session state.

- `GET /health` returns the required health response.
- `POST /decide` accepts JSON objects. Malformed JSON and non-object JSON return
  HTTP 400 with `{"error":"MALFORMED_JSON"}`.
- `SESSION_START` initializes the night's accounts and opening balances, stores
  its English rules, and returns the standard `ACK`. An identical start is replayed
  without resetting state; a changed start at the same sequence returns HTTP 409
  `PAYLOAD_MISMATCH`.
- Each session has its own history, response cache, pending events, holds, freezes,
  confirmed fraudulent recipients, and hourly hold counters.
- Other events for unknown sessions return HTTP 400 `UNKNOWN_SESSION`.
- Other events for known sessions still return HTTP 501 `NOT_IMPLEMENTED` without
  changing state. This is a development placeholder, not a contest decision.

State currently lives in memory in one server process. Run one worker; restarting
the server (including `--reload`) clears the nights. Rules are stored but not yet
compiled or evaluated. Full validation, event ordering, and banking logic come in
later steps. The service is not ready for grading yet.

Run the session checks:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Next: Step 3, the ledger and money effects.

The PDFs and practice JSON in this repository are the challenge references.
