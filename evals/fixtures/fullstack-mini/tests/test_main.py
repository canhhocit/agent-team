from app.main import app
from fastapi.testclient import TestClient


def test_tasks_endpoint_returns_fixture_rows() -> None:
    with TestClient(app) as client:
        response = client.get("/tasks")
    assert response.status_code == 200
    assert {item["status"] for item in response.json()} == {"done", "open"}


def test_task_detail_returns_not_found_for_unknown_id() -> None:
    with TestClient(app) as client:
        response = client.get("/tasks/999")
    assert response.status_code == 404


def test_frontend_is_served_from_root() -> None:
    with TestClient(app) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert "Task Board" in response.text
