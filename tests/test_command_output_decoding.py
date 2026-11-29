"""What a sandboxed command writes is read as UTF-8, whatever bytes it holds.

This covers a session ``exec`` and a one-off ``CodeExecutor`` job. The sandboxed
code chooses those bytes, and the host's locale does not choose how they are
read. A fake ``docker`` first on PATH stands in for ``docker exec`` and
``docker run``.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import tako_vm
import tako_vm.execution.health as health_module
import tako_vm.execution.worker as worker_module
from tako_vm.config import TakoVMConfig
from tako_vm.execution.health import DockerCircuitBreaker
from tako_vm.session import run_docker_exec

# A three-byte character cut after two bytes, and a byte no UTF-8 text holds.
NOT_UTF8_STDOUT = b"out \xe3\x81( end\n"
NOT_UTF8_STDERR = b"err \xff end\n"


@pytest.fixture
def fake_docker(monkeypatch, tmp_path):
    """Put a ``docker`` on PATH that writes the given bytes and exits with the given code."""

    def install(stdout=b"", stderr=b"", exit_code=0):
        (tmp_path / "stdout").write_bytes(stdout)
        (tmp_path / "stderr").write_bytes(stderr)
        docker = tmp_path / "docker"
        docker.write_text(
            f"#!/bin/sh\ncat '{tmp_path}/stdout'\ncat '{tmp_path}/stderr' >&2\nexit {exit_code}\n"
        )
        docker.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)

    return install


@pytest.fixture
def breaker(monkeypatch):
    fresh = DockerCircuitBreaker()
    monkeypatch.setattr(health_module, "_circuit_breaker", fresh)
    return fresh


def test_session_exec_replaces_bytes_that_are_not_utf8(fake_docker):
    fake_docker(stdout=NOT_UTF8_STDOUT, stderr=NOT_UTF8_STDERR, exit_code=3)

    result = run_docker_exec("session", "true", "/workspace", timeout=30)

    assert result.stdout == "out �( end\n"
    assert result.stderr == "err � end\n"
    assert result.exit_code == 3
    assert result.timed_out is False


def test_executor_job_replaces_bytes_that_are_not_utf8(fake_docker, breaker, monkeypatch):
    fake_docker(stdout=NOT_UTF8_STDOUT, stderr=NOT_UTF8_STDERR, exit_code=3)
    monkeypatch.setattr(worker_module, "_gvisor_available", True)
    executor = worker_module.CodeExecutor(config=TakoVMConfig(security_mode="permissive"))
    breaker.record_failure("an earlier docker failure")

    result = executor.execute_job({"code": "pass", "input_data": {}})

    assert result["stdout"] == "out �( end\n"
    assert result["stderr"] == "err � end\n"
    assert result["exit_code"] == 3
    # Docker ran the job, so the breaker counts a success and drops earlier failures.
    assert breaker.get_status()["failure_count"] == 0


def test_utf8_text_is_kept_and_line_endings_become_newlines(fake_docker):
    fake_docker(stdout=b"caf\xc3\xa9\r\n10%\r100%\n", stderr=b"caf\xc3\xa9\r\n")

    result = run_docker_exec("session", "true", "/workspace", timeout=30)

    assert result.stdout == "café\n10%\n100%\n"
    assert result.stderr == "café\n"


SESSION_STDOUT = """
from tako_vm.session import run_docker_exec
print(ascii(run_docker_exec("session", "true", "/workspace", timeout=30).stdout))
"""

EXECUTOR_STDOUT = """
import tako_vm.execution.worker as worker
from tako_vm.config import TakoVMConfig
worker._gvisor_available = True
executor = worker.CodeExecutor(config=TakoVMConfig(security_mode="permissive"))
print(ascii(executor.execute_job({"code": "pass", "input_data": {}})["stdout"]))
"""


@pytest.mark.parametrize("code", [SESSION_STDOUT, EXECUTOR_STDOUT], ids=["session", "executor"])
def test_output_is_read_as_utf8_on_a_host_with_an_ascii_locale(fake_docker, tmp_path, code):
    fake_docker(stdout=b"caf\xc3\xa9\n")
    # The locale encoding is fixed when the interpreter starts, so this needs a child.
    env = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
    # The child imports the tako_vm this process tests, not one from its working directory.
    package_root = str(Path(tako_vm.__file__).parents[1])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [package_root, env.get("PYTHONPATH")]))

    child = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        check=False,
        timeout=60,
    )

    assert child.returncode == 0, child.stderr.decode("utf-8", "replace")
    assert child.stdout.decode("ascii").strip() == ascii("café\n")
