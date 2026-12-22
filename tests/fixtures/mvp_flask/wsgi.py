"""Fixture Flask MVP: one HTML page, a static asset, a JSON items API on SQLite (DATA_DIR)."""

import os
import sqlite3
from pathlib import Path

from flask import Flask, jsonify, redirect, request, url_for

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB = DATA_DIR / "app.db"

with sqlite3.connect(DB) as _c:
    _c.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, text TEXT NOT NULL)")

app = Flask(__name__, static_folder="static")


@app.get("/")
def index():
    css = url_for("static", filename="app.css")
    return (
        "<!doctype html><html><head><title>Fixture Flask MVP</title>"
        f'<link rel="stylesheet" href="{css}"></head>'
        "<body><h1>Fixture Flask MVP says hello</h1>"
        '<a href="api/items">items</a></body></html>'
    )


@app.get("/api/items")
def list_items():
    with sqlite3.connect(DB) as c:
        rows = c.execute("SELECT id, text FROM items ORDER BY id").fetchall()
    return jsonify([{"id": i, "text": t} for i, t in rows])


@app.post("/api/items")
def add_item():
    body = request.get_json(force=True)
    with sqlite3.connect(DB) as c:
        cur = c.execute("INSERT INTO items (text) VALUES (?)", (str(body["text"]),))
        return jsonify({"id": cur.lastrowid, "text": body["text"]}), 201


@app.get("/go")
def go():
    return redirect(url_for("index"))


@app.get("/echo")
def echo():
    return jsonify({"headers": dict(request.headers), "path": request.path,
                    "script_root": request.script_root})
