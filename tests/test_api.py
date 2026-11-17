from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def test_health_endpoint_is_available_without_database_configuration(tmp_path) -> None:
    app = create_app(Settings(database_url=None, log_dir=tmp_path, http_timeout_seconds=1))

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_evaluated_vacancies_requires_database_configuration(tmp_path) -> None:
    app = create_app(Settings(database_url=None, log_dir=tmp_path, http_timeout_seconds=1))

    with TestClient(app) as client:
        response = client.get("/api/v1/evaluated-vacancies")

    assert response.status_code == 503


def test_evaluated_vacancies_rejects_unknown_recommendation(tmp_path) -> None:
    app = create_app(Settings(database_url=None, log_dir=tmp_path, http_timeout_seconds=1))

    with TestClient(app) as client:
        response = client.get("/api/v1/evaluated-vacancies", params={"recommendation": "bogus"})

    assert response.status_code == 422


def test_set_reviewed_requires_database_configuration(tmp_path) -> None:
    app = create_app(Settings(database_url=None, log_dir=tmp_path, http_timeout_seconds=1))

    with TestClient(app) as client:
        response = client.patch(
            "/api/v1/evaluations/38cbe9bf-8e11-4226-acd6-27c183b6b22e/reviewed", json={"reviewed": True},
        )

    assert response.status_code == 503


def test_set_reviewed_rejects_invalid_body(tmp_path) -> None:
    app = create_app(Settings(database_url=None, log_dir=tmp_path, http_timeout_seconds=1))

    with TestClient(app) as client:
        response = client.patch("/api/v1/evaluations/38cbe9bf-8e11-4226-acd6-27c183b6b22e/reviewed", json={})

    assert response.status_code == 422


def test_collection_endpoint_requires_database_configuration(tmp_path) -> None:
    app = create_app(Settings(database_url=None, log_dir=tmp_path, http_timeout_seconds=1))

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/collections/dou",
            json={"candidate_profile_id": "38cbe9bf-8e11-4226-acd6-27c183b6b22e", "dry_run": True},
        )

    assert response.status_code == 503
