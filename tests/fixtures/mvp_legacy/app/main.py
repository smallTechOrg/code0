"""Fixture legacy MVP (5C, M6): built before Phase 5 — uvicorn is NOT in its uv.lock, so code0 serves it
with the pinned ``--with uvicorn==<LEGACY_UVICORN>`` fallback."""

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()


@app.get("/", response_class=HTMLResponse)
def index():
    return ("<!doctype html><html><head><title>Fixture legacy MVP</title></head>"
            "<body><h1>Fixture legacy MVP says hello</h1></body></html>")


@app.get("/healthz")
def healthz():
    return {"ok": True}
