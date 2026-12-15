"""
Regression test: route file must be created/read/cleaned up at the container
LOGS_DIR path while Docker bind-mounts the corresponding host path.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.executor import core as executor_core
from app.executor.worker_runtime import WORKER_ROUTE_FILE
from app.models import PipelineRun, RunStatus


@pytest.mark.asyncio
async def test_route_file_uses_container_path_for_io_and_host_path_for_mount(
    test_session, tmp_path, monkeypatch
):
    logs_dir = tmp_path / "container_logs"
    logs_dir.mkdir()
    log_file = logs_dir / "py311_demo.log"

    run = PipelineRun(
        pipeline_name="py311_demo",
        status=RunStatus.PENDING,
        log_file=str(log_file),
        env_vars={},
    )
    test_session.add(run)
    test_session.commit()
    test_session.refresh(run)

    fake_host_logs = "/nonexistent-host-root/Users/dev/fastflow/logs"
    captured_volumes = {}

    class FakeContainer:
        id = "fake-container-id-1234567890"
        attrs = {"State": {"OOMKilled": False}}

        def logs(self, **kwargs):
            return iter([])

        def stats(self, **kwargs):
            return iter([])

        def wait(self):
            return {"StatusCode": 0}

        def reload(self):
            pass

        def remove(self, force=True):
            pass

    fake_client = MagicMock()

    def fake_run(*args, **kwargs):
        captured_volumes.update(kwargs.get("volumes", {}))
        container_route = logs_dir / "routes" / f"{run.id}.route"
        assert container_route.exists(), "Route file must be created in container LOGS_DIR"
        container_route.write_text("branch_a", encoding="utf-8")
        return FakeContainer()

    fake_client.containers.run.side_effect = fake_run

    def fake_host_path(_client, container_path, _override=None):
        if container_path == str(logs_dir):
            return fake_host_logs
        return f"/nonexistent-host-root{container_path}"

    pipelines_dir = tmp_path / "pipelines"
    (pipelines_dir / "py311_demo").mkdir(parents=True)

    fake_pipeline = SimpleNamespace(
        name="py311_demo",
        path=pipelines_dir / "py311_demo",
        has_requirements=False,
        metadata=SimpleNamespace(
            python_version="3.11",
            timeout=60,
            cpu_hard_limit=None,
            mem_hard_limit=None,
            downstream_triggers=[],
        ),
        get_entry_type=lambda: "script",
        get_timeout=lambda: 60,
        get_python_version=lambda: "3.11",
        get_retry_attempts=lambda: 0,
    )

    monkeypatch.setattr(executor_core.config, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(executor_core.config, "PIPELINES_DIR", pipelines_dir)
    monkeypatch.setattr(executor_core.config, "UV_CACHE_DIR", tmp_path / "uv_cache")
    monkeypatch.setattr(executor_core.config, "UV_PYTHON_INSTALL_DIR", tmp_path / "uv_python")

    def fake_get_session():
        yield test_session

    with (
        patch("app.core.database.get_session", fake_get_session),
        patch.object(executor_core, "_get_docker_client", return_value=fake_client),
        patch.object(executor_core, "_get_host_path_for_volume", side_effect=fake_host_path),
    ):
        await executor_core._run_container_task(
            run_id=run.id,
            pipeline=fake_pipeline,
            env_vars={},
            pre_heating_lock=asyncio.Lock(),
        )

    expected_host_route = str(Path(fake_host_logs) / "routes" / f"{run.id}.route")
    assert captured_volumes.get(expected_host_route) == {
        "bind": WORKER_ROUTE_FILE,
        "mode": "rw",
    }
    assert not (logs_dir / "routes" / f"{run.id}.route").exists(), (
        "Route file should be cleaned up from container LOGS_DIR after run"
    )
