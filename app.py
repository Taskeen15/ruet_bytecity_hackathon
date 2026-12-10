"""Night Watch HTTP entry point for sessions and ledger event processing."""

import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from sessions import SessionStore, validate_start
from coordinator import Coordinator


app = FastAPI(title="Night Watch")
app.state.session_store = SessionStore()


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    try:
        event = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    if not isinstance(event, dict):
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    if any(event.get(key) is None for key in ("session_id", "seq", "type", "ts", "received_at")):
        return JSONResponse(status_code=400, content={"error": "MISSING_FIELD"})
    if (not isinstance(event["session_id"], str)
            or not isinstance(event["type"], str)
            or type(event["seq"]) is not int or event["seq"] < 1
            or not isinstance(event["ts"], str)
            or not isinstance(event["received_at"], str)):
        return JSONResponse(status_code=400, content={"error": "INVALID_FIELD"})

    store = request.app.state.session_store
    if event["type"] == "SESSION_START":
        error = validate_start(event)
        if error:
            return JSONResponse(status_code=400, content={"error": error})
        status, body = store.start(event)
        return JSONResponse(status_code=status, content=body)

    if event["session_id"] not in store.sessions:
        return JSONResponse(status_code=400, content={"error": "UNKNOWN_SESSION"})

    state = store.sessions[event["session_id"]]
    if state.coordinator is None:
        state.coordinator = Coordinator(state)
    status, body = await state.coordinator.submit(event)
    return JSONResponse(status_code=status, content=body)
