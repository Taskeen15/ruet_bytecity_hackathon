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

Steps 1–3: HTTP skeleton, isolated session state, and ledger bookkeeping.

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
- In-order salary credits and remittances update the balance and return `APPROVE`,
  including when the account is frozen.
- In-order money-out events from frozen accounts or with insufficient funds return
  the documented system decline. Other money-out events still return HTTP 501
  `NOT_IMPLEMENTED` until the rule engine is implemented; no money is moved.
- The ledger can apply internal rule outcomes for approval, decline, hold, hourly
  capacity overflow, and freeze. Unit tests supply those outcomes directly; the
  public API never accepts a client-supplied decision.
- Analyst verdicts release fraudulent holds or capture legitimate holds. Internal
  recipients are credited on approval or capture, never while a hold is open.
  Fraud verdicts mark transfer recipients as confirmed fraud, even if the transfer
  was originally approved or declined.
- Processed ledger events are cached and replayed without changing money again.
  Changed payloads at a processed sequence return `PAYLOAD_MISMATCH`.
- Unsupported events and out-of-order events return HTTP 501 `NOT_IMPLEMENTED`
  without consuming their sequence. This is a development placeholder; buffering
  and gap timeouts come in the ordering step.

State currently lives in memory in one server process. Run one worker; restarting
the server (including `--reload`) clears the nights. Rules are stored but not yet
compiled or evaluated. Full validation and event ordering come in later steps.
The service is not ready for grading yet.

Run the session and ledger checks:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

### Ledger example

| Event | Sender available | Internal recipient |
| --- | ---: | ---: |
| Opening balance | 80000 | 1000 |
| Hold an internal transfer of 5000 | 75000 | 1000 |
| Analyst says LEGIT | 75000 | 6000 |
| Repeat that verdict | 75000 | 6000 |

If the analyst instead says FRAUD, the sender returns to 80000 and the recipient
stays at 1000. Resolving the hold does not restore that hour's analyst capacity.

Next: Step 4, the structured rule evaluator.

The PDFs and practice JSON in this repository are the challenge references.
