"""Night Watch HTTP entry point. Banking logic will be added next."""

import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


app = FastAPI(title="Night Watch")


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

    # Development placeholder: replace with session and decision processing.
    return JSONResponse(status_code=501, content={"error": "NOT_IMPLEMENTED"})
