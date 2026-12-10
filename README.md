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

Step 1: HTTP skeleton only.

- `GET /health` returns the required health response.
- `POST /decide` accepts JSON objects. Malformed JSON and non-object JSON return
  HTTP 400 with `{"error":"MALFORMED_JSON"}`.
- Valid objects currently return HTTP 501 with `{"error":"NOT_IMPLEMENTED"}`.
  This is a development placeholder, not a valid contest decision.

Next: session state and event handling. The service is not ready for grading yet.

The PDFs and practice JSON in this repository are the challenge references.
