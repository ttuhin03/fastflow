"""Security and K8s alignment tests for hardened worker/orchestrator runtimes."""

import os
from pathlib import Path

from kubernetes import client

from app.executor.worker_runtime import (
    DEFAULT_WORKER_TMPFS_SIZE,
    K8S_ORCHESTRATOR_UV_CACHE_DIR,
    K8S_ORCHESTRATOR_UV_PYTHON_DIR,
    WORKER_BASE_ENV,
    WORKER_ROUTE_FILE,
    WORKER_SECCOMP_PROFILE_TYPE,
    WORKER_SHARED_MOUNT,
    WORKER_UID,
    WORKER_UV_CACHE_DIR,
    WORKER_UV_PYTHON_DIR,
    build_k8s_container_security_context,
    build_k8s_pod_security_context,
    k8s_worker_volume_mount_specs,
    orchestrator_uv_cache_matches_worker_pvc,
    resolve_shared_pipelines_dir,
    sanitize_tmpfs_size,
    worker_base_env,
    worker_container_user,
    worker_security_spec,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
K8S_DEPLOYMENT = REPO_ROOT / "k8s" / "deployment.yaml"


def test_worker_paths_do_not_use_root():
    assert "/root" not in WORKER_UV_CACHE_DIR
    assert "/root" not in WORKER_ROUTE_FILE


def test_worker_base_env_includes_home_and_route_file():
    env = worker_base_env({"PIPELINE": "demo"})
    assert env["FASTFLOW_ROUTE_FILE"] == WORKER_ROUTE_FILE
    assert env["HOME"] == "/tmp"
    assert env["TMPDIR"] == "/tmp"
    assert env["USER"] == "worker"
    assert env["LOGNAME"] == "worker"
    assert env["PIPELINE"] == "demo"
    assert env["UV_CACHE_DIR"] == WORKER_BASE_ENV["UV_CACHE_DIR"]


def test_worker_container_user_matches_uid():
    assert worker_container_user() == f"{os.getuid()}:{os.getgid()}"


def test_worker_security_spec_hardened():
    spec = worker_security_spec()
    assert spec["run_as_non_root"] is True
    assert spec["read_only_root_filesystem"] is True
    assert spec["allow_privilege_escalation"] is False
    assert spec["capabilities_drop"] == ["ALL"]
    assert spec["seccomp_profile_type"] == WORKER_SECCOMP_PROFILE_TYPE


def test_k8s_worker_mounts_cover_writable_paths():
    mounts = k8s_worker_volume_mount_specs("pipeline_runs/00000000-0000-0000-0000-000000000001")
    paths = {m["mount_path"] for m in mounts}
    assert paths == {"/app", "/cache/uv", "/cache/uv_python", "/tmp"}
    assert all(m["read_only"] is False for m in mounts)


def test_orchestrator_and_worker_share_uv_cache_pvc_subdirs():
    assert orchestrator_uv_cache_matches_worker_pvc()
    assert K8S_ORCHESTRATOR_UV_CACHE_DIR == "/shared/uv_cache"
    assert K8S_ORCHESTRATOR_UV_PYTHON_DIR == "/shared/uv_python"
    assert WORKER_UV_CACHE_DIR == "/cache/uv"
    assert WORKER_UV_PYTHON_DIR == "/cache/uv_python"


def test_k8s_deployment_manifest_aligns_uv_cache_with_workers():
    content = K8S_DEPLOYMENT.read_text(encoding="utf-8")
    assert "value: /shared/uv_cache" in content
    assert "value: /shared/uv_python" in content
    assert "readOnlyRootFilesystem: true" in content
    assert "type: RuntimeDefault" in content
    assert "runAsNonRoot: true" in content


def test_k8s_security_context_builders_set_seccomp():
    container_ctx = build_k8s_container_security_context(client)
    pod_ctx = build_k8s_pod_security_context(client)
    assert container_ctx.read_only_root_filesystem is True
    assert container_ctx.seccomp_profile.type == "RuntimeDefault"
    assert pod_ctx.seccomp_profile.type == "RuntimeDefault"
    assert pod_ctx.fs_group == WORKER_UID


def test_docker_worker_config_expectations():
    """Document Docker executor hardening flags checked in core.py."""
    from app.executor import core as executor_core

    source = Path(executor_core.__file__).read_text(encoding="utf-8")
    assert '"read_only": True' in source
    assert '"user": worker_container_user()' in source
    assert '"/tmp": f"size={effective_tmpfs_size}"' in source
    assert DEFAULT_WORKER_TMPFS_SIZE == "64m"
    assert WORKER_SHARED_MOUNT == "/app/shared"


def test_sanitize_tmpfs_size():
    assert sanitize_tmpfs_size(None) == "64m"
    assert sanitize_tmpfs_size("") == "64m"
    assert sanitize_tmpfs_size("4G") == "4g"
    assert sanitize_tmpfs_size("512m") == "512m"
    assert sanitize_tmpfs_size("64m,exec,suid") == "64m"
    assert sanitize_tmpfs_size("../etc") == "64m"


def test_resolve_shared_pipelines_dir(tmp_path):
    assert resolve_shared_pipelines_dir(tmp_path) is None

    shared = tmp_path / "shared"
    shared.mkdir()
    assert resolve_shared_pipelines_dir(tmp_path) == shared.resolve()

    # Symlink escaping pipelines_dir must be rejected
    outside = tmp_path.parent / f"outside_{tmp_path.name}"
    outside.mkdir(exist_ok=True)
    try:
        escaped_base = tmp_path / "base"
        escaped_base.mkdir()
        (escaped_base / "shared").symlink_to(outside)
        assert resolve_shared_pipelines_dir(escaped_base) is None
    finally:
        outside.rmdir()


def test_pipeline_metadata_tmpfs_size():
    from app.services.pipeline_discovery import PipelineMetadata

    meta = PipelineMetadata(
        tmpfs_size="4g",
        schedules=[
            {
                "id": "pf-00z",
                "schedule_cron": "30 7 * * *",
                "tmpfs_size": "8g",
            }
        ],
    )
    assert meta.tmpfs_size == "4g"
    assert meta.to_dict()["tmpfs_size"] == "4g"
    assert meta.schedules[0]["tmpfs_size"] == "8g"
