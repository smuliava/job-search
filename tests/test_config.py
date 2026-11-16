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


def test_worker_flags_default_to_false_and_parse_true_values(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    flags = ("ENABLE_OLLAMA_PROCESSING", "ENABLE_DOU_SEARCH", "ENABLE_DJINNI_SEARCH", "ENABLE_LINKEDIN_SEARCH")
    for flag in flags:
        monkeypatch.delenv(flag, raising=False)

    settings = Settings.from_environment()
    assert not (settings.enable_ollama_processing or settings.enable_dou_search or settings.enable_djinni_search or settings.enable_linkedin_search)

    monkeypatch.setenv("ENABLE_OLLAMA_PROCESSING", "true")
    monkeypatch.setenv("ENABLE_DOU_SEARCH", "1")
    monkeypatch.setenv("ENABLE_DJINNI_SEARCH", "False")
    monkeypatch.setenv("ENABLE_LINKEDIN_SEARCH", "nonsense")
    settings = Settings.from_environment()
    assert settings.enable_ollama_processing and settings.enable_dou_search
    assert not settings.enable_djinni_search and not settings.enable_linkedin_search
