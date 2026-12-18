from app.main import add_item, app, calculate_discount, reset_store
from fastapi.testclient import TestClient


def setup_function() -> None:
    reset_store()


def test_list_items_starts_empty() -> None:
    with TestClient(app) as client:
        response = client.get("/items")
    assert response.status_code == 200
    assert response.json() == []


def test_discount_for_regular_percentage() -> None:
    assert calculate_discount(100, 10) == 90


def test_search_finds_matching_item() -> None:
    add_item("alpha item")
    with TestClient(app) as client:
        response = client.get("/items/search", params={"q": "a"})
    assert response.status_code == 200
    assert response.json()[0]["name"] == "alpha item"


def test_missing_item_returns_not_found() -> None:
    with TestClient(app) as client:
        response = client.get("/items/999")
    assert response.status_code == 404


def test_health_endpoint_is_available() -> None:
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.json() == {"status": "ok"}
