from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="Eval Fullstack Mini")
tasks = [
    {"id": 1, "title": "Write fixture tests", "status": "done"},
    {"id": 2, "title": "Add status filter", "status": "open"},
]


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/tasks")
def list_tasks() -> list[dict]:
    return tasks


@app.get("/tasks/{task_id}")
def get_task(task_id: int) -> dict:
    task = next((item for item in tasks if item["id"] == task_id), None)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


app.mount(
    "/",
    StaticFiles(directory=Path(__file__).resolve().parents[1] / "web", html=True),
    name="web",
)
