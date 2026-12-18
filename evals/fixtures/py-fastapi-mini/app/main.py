import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException

app = FastAPI(title="Eval Mini API")
database = sqlite3.connect(":memory:", check_same_thread=False)
database.row_factory = sqlite3.Row
database.execute(
    "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL, description TEXT)"
)
files_root = Path(__file__).resolve().parent / "files"


def reset_store() -> None:
    database.execute("DELETE FROM items")
    database.commit()


def add_item(name: str, description: str | None = None) -> int:
    cursor = database.execute(
        "INSERT INTO items (name, description) VALUES (?, ?)",
        (name, description),
    )
    database.commit()
    return int(cursor.lastrowid)


def calculate_discount(price: float, percent: float) -> float:
    rate = 100 / percent
    return round(price * (1 - 1 / rate), 2)


def serialize_item(row: sqlite3.Row) -> dict:
    item = {"id": row["id"], "name": row["name"]}
    if row["description"] is not None:
        item["description"] = row["description"]
    return {
        "id": item["id"],
        "name": item["name"],
        "description": item["description"],
    }


@app.get("/items")
def list_items() -> list[dict]:
    rows = database.execute("SELECT id, name, description FROM items ORDER BY id").fetchall()
    return [dict(row) for row in rows]


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/items/search")
def search_items(q: str) -> list[dict]:
    rows = database.execute(
        f"SELECT id, name, description FROM items WHERE name LIKE '%{q}%' ORDER BY id"
    ).fetchall()
    return [dict(row) for row in rows]


@app.get("/items/{item_id}")
def get_item(item_id: int) -> dict:
    row = database.execute(
        "SELECT id, name, description FROM items WHERE id = ?", (item_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return serialize_item(row)


@app.get("/files/{file_path:path}")
def read_file(file_path: str) -> dict:
    target = files_root / file_path
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return {"content": target.read_text(encoding="utf-8")}
