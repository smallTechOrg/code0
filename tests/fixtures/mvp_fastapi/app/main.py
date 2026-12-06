"""Fixture FastAPI MVP: one HTML page, a static asset, a JSON items API on SQLite (DATA_DIR)."""

import json
import os
import sqlite3
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

HERE = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB = DATA_DIR / "app.db"

with sqlite3.connect(DB) as _c:
    _c.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, text TEXT NOT NULL)")

app = FastAPI()
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


@app.get("/", response_class=HTMLResponse, name="index")
def index(request: Request):
    css = request.url_for("static", path="app.css").path
    return (
        "<!doctype html><html><head><title>Fixture FastAPI MVP</title>"
        f'<link rel="stylesheet" href="{css}"></head>'
        "<body><h1>Fixture FastAPI MVP says hello</h1>"
        '<a href="api/items">items</a></body></html>'
    )


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/items")
def list_items():
    with sqlite3.connect(DB) as c:
        rows = c.execute("SELECT id, text FROM items ORDER BY id").fetchall()
    return [{"id": i, "text": t} for i, t in rows]


@app.post("/api/items", status_code=201)
async def add_item(request: Request):
    body = await request.json()
    with sqlite3.connect(DB) as c:
        cur = c.execute("INSERT INTO items (text) VALUES (?)", (str(body["text"]),))
        return {"id": cur.lastrowid, "text": body["text"]}


@app.get("/go")
def go(request: Request):
    return RedirectResponse(str(request.url_for("index")), status_code=302)


@app.get("/setcookie")
def setcookie():
    r = JSONResponse({"ok": True})
    r.set_cookie("mvp_pref", "dark", path="/")
    r.set_cookie("code0_session", "hijack", path="/")
    r.set_cookie("mvp_scoped", "1", path="/api", domain="example.com")
    return r


@app.get("/echo")
def echo(request: Request):
    return {"headers": dict(request.headers), "path": request.url.path,
            "root_path": request.scope.get("root_path"),
            "env": {k: v for k, v in os.environ.items()}}
