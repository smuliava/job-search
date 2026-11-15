from app.config import Settings


def test_settings_load_local_dotenv_without_overriding_process_environment(monkeypatch, tmp_path) -> None:
    (tmp_path / ".env").write_text(
        "DATABASE_URL=postgresql://dotenv.example/job_search\n"
        "LOG_DIR=dotenv-logs\n"
        "HTTP_TIMEOUT_SECONDS=12\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LOG_DIR", raising=False)
    monkeypatch.setenv("HTTP_TIMEOUT_SECONDS", "3")

    settings = Settings.from_environment()

    assert settings.database_url == "postgresql://dotenv.example/job_search"
    assert settings.log_dir.name == "dotenv-logs"
    assert settings.http_timeout_seconds == 3
