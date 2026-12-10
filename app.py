"""Night Watch HTTP entry point for sessions and ledger event processing."""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from sessions import SessionStore
from coordinator import Coordinator
from validation import parse_json, validate_envelope, validate_start


app = FastAPI(title="Night Watch")
app.state.session_store = SessionStore()


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    try:
        event = parse_json(await request.body())
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    error = validate_envelope(event)
    if error:
        return JSONResponse(status_code=400, content={"error": error})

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
