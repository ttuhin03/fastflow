"""
Tests für die Maskierung von env_vars in GET /api/runs/{run_id}.

Früher wurde jeder Wert maskiert, weil im flachen env_vars-Dict nicht erkennbar war,
was ein Secret ist. Jetzt hält der Executor die Secret-Keys beim Anlegen fest.
Kritisch sind die Retries: Sie übergeben entschlüsselte Secrets als gewöhnliche
env_vars und dürfen sie dadurch nicht sichtbar machen.
"""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.executor import core as executor_core
from app.models import PipelineRun, RunStatus, Secret
from app.services.pipeline_discovery import discover_pipelines
from app.services.run_env import masked_env_vars
from app.services.secrets import encrypt


def _run(env_vars, secret_env_keys=None, **kwargs) -> PipelineRun:
    return PipelineRun(
        pipeline_name="demo",
        status=RunStatus.FAILED,
        log_file=f"/tmp/{uuid4()}.log",
        env_vars=env_vars,
        secret_env_keys=secret_env_keys,
        **kwargs,
    )


@pytest.fixture
def demo_pipeline(temp_pipelines_dir, monkeypatch):
    """Legt die Pipeline "demo" an; gibt eine Funktion zum (Neu-)Schreiben der pipeline.json zurück."""
    directory = temp_pipelines_dir / "demo"
    directory.mkdir()
    (directory / "main.py").write_text("print('ok')")
    monkeypatch.setattr(executor_core, "_run_container_task", AsyncMock())

    def write(metadata):
        (directory / "pipeline.json").write_text(json.dumps(metadata))
        discover_pipelines(force_refresh=True)

    yield write
    executor_core._running_containers.clear()


async def test_secret_keys_are_recorded_by_origin(test_session, demo_pipeline):
    test_session.add(Secret(key="DB_LOGIN", value=encrypt("db"), is_parameter=False))
    test_session.add(Secret(key="REGION", value="eu", is_parameter=True))
    test_session.commit()
    demo_pipeline({
        "secrets": ["DB_LOGIN", "REGION"],
        "default_env": {"LOG_LEVEL": "INFO"},
        "encrypted_env": {"SMTP_LOGIN": encrypt("smtp")},
        "schedules": [{
            "id": "prod",
            "schedule_cron": "0 0 * * *",
            "default_env": {"INIT_HOUR": "6"},
            "encrypted_env": {"PROD_LOGIN": encrypt("prod")},
        }],
    })

    run = await executor_core.run_pipeline(
        "demo", env_vars={"START_DATE": "2026-01-01"}, session=test_session, run_config_id="prod"
    )

    assert run.secret_env_keys == ["DB_LOGIN", "PROD_LOGIN", "SMTP_LOGIN"]
    assert masked_env_vars(run) == {
        "LOG_LEVEL": "INFO",
        "INIT_HOUR": "6",
        "START_DATE": "2026-01-01",
        "REGION": "eu",
        "DB_LOGIN": "***",
        "SMTP_LOGIN": "***",
        "PROD_LOGIN": "***",
    }


async def test_manually_overridden_secret_stays_masked(test_session, demo_pipeline):
    demo_pipeline({"encrypted_env": {"SMTP_LOGIN": encrypt("smtp")}})

    run = await executor_core.run_pipeline(
        "demo", env_vars={"SMTP_LOGIN": "anderer-wert"}, session=test_session
    )

    assert masked_env_vars(run) == {"SMTP_LOGIN": "***"}


async def test_api_retry_keeps_secrets_masked(authenticated_client, test_session, demo_pipeline):
    """Auch wenn die Pipeline den Key inzwischen nicht mehr als Secret deklariert."""
    demo_pipeline({})
    old = _run({"SMTP_LOGIN": "smtp", "LOG_LEVEL": "INFO"}, secret_env_keys=["SMTP_LOGIN"])
    test_session.add(old)
    test_session.commit()

    response = authenticated_client.post(f"/api/runs/{old.id}/retry")
    assert response.status_code == 200
    env_vars = authenticated_client.get(f"/api/runs/{response.json()['id']}").json()["env_vars"]

    assert env_vars == {"SMTP_LOGIN": "***", "LOG_LEVEL": "INFO"}


async def test_api_retry_of_legacy_run_stays_fully_masked(
    authenticated_client, test_session, demo_pipeline
):
    demo_pipeline({})
    old = _run({"SMTP_LOGIN": "smtp"})
    test_session.add(old)
    test_session.commit()

    response = authenticated_client.post(f"/api/runs/{old.id}/retry")
    env_vars = authenticated_client.get(f"/api/runs/{response.json()['id']}").json()["env_vars"]

    assert env_vars == {"SMTP_LOGIN": "***"}


def test_legacy_run_without_recorded_keys_is_fully_masked(test_session):
    run = _run({"LOG_LEVEL": "INFO", "_fastflow_retry_count": "1"})
    test_session.add(run)
    test_session.commit()
    test_session.expire_all()

    assert run.secret_env_keys is None
    assert masked_env_vars(run) == {"LOG_LEVEL": "***", "_fastflow_retry_count": "1"}


@pytest.mark.parametrize("key,value", [
    ("API_KEY", "x"),
    ("AWS_ACCESS_KEY_ID", "x"),
    ("dbPassword", "x"),
    ("GITHUB_TOKEN", "x"),
    ("DATABASE_URL", "postgresql://user:pass@host/db"),
    ("UV_INDEX", "internal=https://user:pass@pypi.example.com/simple"),
])
def test_manual_values_that_look_like_secrets_are_masked(key, value):
    assert masked_env_vars(_run({key: value}, secret_env_keys=[])) == {key: "***"}


@pytest.mark.parametrize("key,value", [
    ("START_DATE", "2026-01-01"),
    ("KEYWORD", "sales"),
    ("PATH_PREFIX", "/data"),
    ("BASE_URL", "https://example.com/api"),
    ("RECIPIENT", "team@example.com"),
])
def test_ordinary_manual_values_stay_readable(key, value):
    assert masked_env_vars(_run({key: value}, secret_env_keys=[])) == {key: value}
