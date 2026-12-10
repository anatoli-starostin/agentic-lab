"""A broken GPU is reported by health_check, not raised (e.g. after a driver upgrade on the
host, a container's libraries no longer match: nvidia-smi prints the error and exits 18)."""
import subprocess
from types import SimpleNamespace

from agentic_lab.worker import server as S
from agentic_lab.worker import tasks as T


def _run(out, code):
    return lambda *a, **kw: SimpleNamespace(stdout=out, stderr="", returncode=code)


def test_a_driver_mismatch_is_said(tmp_path, monkeypatch):
    monkeypatch.setattr(S.shutil, "which", lambda name: "/usr/bin/nvidia-smi")
    monkeypatch.setattr(S.subprocess, "run", _run(
        "Failed to initialize NVML: Driver/library version mismatch\n"
        "NVML library version: 595.99\n", 18))
    h = S.default_health("w", T.TaskStore(tmp_path / "tasks"))
    assert h["gpu"] == ("nvidia-smi failed: Failed to initialize NVML: Driver/library "
                        "version mismatch")
    assert h["gpus"] is None and h["gpu_processes"] is None


def test_a_working_gpu_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(S.shutil, "which", lambda name: "/usr/bin/nvidia-smi")
    outs = iter(["NVIDIA GeForce RTX 5090, 3096, 32607, 0", "1234, /usr/bin/python, 3000"])
    monkeypatch.setattr(S.subprocess, "run",
                        lambda *a, **kw: SimpleNamespace(stdout=next(outs), stderr="",
                                                         returncode=0))
    h = S.default_health("w", T.TaskStore(tmp_path / "tasks"))
    assert h["gpus"][0]["name"] == "NVIDIA GeForce RTX 5090"
    assert h["gpu_processes"][0]["name"] == "python"


def test_a_hung_nvidia_smi_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(S.shutil, "which", lambda name: "/usr/bin/nvidia-smi")

    def hang(*a, **kw):
        raise subprocess.TimeoutExpired("nvidia-smi", 10)
    monkeypatch.setattr(S.subprocess, "run", hang)
    assert S.default_health("w", T.TaskStore(tmp_path / "tasks"))["gpu"] == "nvidia-smi failed"
