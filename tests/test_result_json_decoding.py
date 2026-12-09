"""A job's /output/result.json is read as UTF-8, and bytes that are not UTF-8 fail the job.

This covers a ``CodeExecutor`` job, a ``CodeExecutor`` job with an execution
record, and a library-mode ``Sandbox`` run. The sandboxed code chooses the bytes
in result.json, and the caller reads its keys and values as data, so they are
never decoded lossily: a result.json that is not UTF-8 ends the job as failed
with a message saying result.json could not be decoded. A fake ``docker`` first
on PATH stands in for ``docker run`` and writes the given bytes into the
directory mounted at /output.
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
from tako_vm.sandbox import Sandbox

# "café" with the é written as one Latin-1 byte, which no UTF-8 text holds.
NOT_UTF8_RESULT = b'{"name": "caf\xe9"}'
UTF8_RESULT = '{"name": "café"}'.encode("utf-8")

DECODE_ERROR_PREFIX = "result.json could not be decoded"


@pytest.fixture
def fake_docker(monkeypatch, tmp_path):
    """Put a ``docker`` on PATH that writes the given bytes to result.json in the /output mount."""

    def install(result_json, exit_code=0):
        (tmp_path / "result.json").write_bytes(result_json)
        docker = tmp_path / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            # ``docker image inspect`` finds the image, so Sandbox does not build one.
            '[ "$1" = image ] && exit 0\n'
            'for arg in "$@"; do\n'
            '  case "$arg" in\n'
            "    --mount=type=bind,source=*,target=/output)\n"
            "      dir=${arg#--mount=type=bind,source=}\n"
            "      dir=${dir%,target=/output}\n"
            f"      cp '{tmp_path}/result.json' \"$dir/result.json\"\n"
            "      ;;\n"
            "  esac\n"
            "done\n"
            f"exit {exit_code}\n"
        )
        docker.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)

    return install


@pytest.fixture(autouse=True)
def breaker(monkeypatch):
    monkeypatch.setattr(health_module, "_circuit_breaker", DockerCircuitBreaker())


@pytest.fixture
def executor(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_module, "_gvisor_available", True)
    config = TakoVMConfig(security_mode="permissive", data_dir=str(tmp_path / "data"))
    return worker_module.CodeExecutor(config=config)


def run_executor_job(executor):
    """Return (succeeded, error message, parsed output) of a ``CodeExecutor`` job."""
    result = executor.execute_job({"code": "pass", "input_data": {}})
    return result["success"], result.get("error"), result.get("output")


def run_executor_record(executor):
    """Return (succeeded, error message, parsed output) of a ``CodeExecutor`` job with a record."""
    record = executor.execute_job_with_record("job-result-json", {"code": "pass", "input_data": {}})
    message = record.error.message if record.error is not None else None
    return record.status == "succeeded", message, record.result_json


def run_sandbox(executor):
    """Return (succeeded, error message, parsed output) of a library-mode ``Sandbox`` run."""
    result = Sandbox().run("pass")
    return result.success, result.error, result.output


RUNNERS = [
    pytest.param(run_executor_job, id="executor_job"),
    pytest.param(run_executor_record, id="executor_record"),
    pytest.param(run_sandbox, id="sandbox"),
]


@pytest.mark.parametrize("run", RUNNERS)
def test_result_json_that_is_not_utf8_fails_the_job(fake_docker, executor, run):
    fake_docker(NOT_UTF8_RESULT)

    succeeded, error, output = run(executor)

    assert succeeded is False
    # The message carries no byte or offset read from the file.
    assert error == "result.json could not be decoded: it is not valid UTF-8"
    assert output is None


def test_record_of_result_json_that_is_not_utf8_has_an_encoding_error(fake_docker, executor):
    fake_docker(NOT_UTF8_RESULT)

    record = executor.execute_job_with_record("job-result-json", {"code": "pass", "input_data": {}})

    assert record.status == "failed"
    assert record.error is not None
    assert record.error.type == "encoding_error"


@pytest.mark.parametrize("run", RUNNERS)
def test_failed_job_keeps_its_own_error_when_result_json_is_not_utf8(fake_docker, executor, run):
    fake_docker(NOT_UTF8_RESULT, exit_code=3)

    succeeded, error, output = run(executor)

    assert succeeded is False
    assert error is None or DECODE_ERROR_PREFIX not in error
    assert output is None


@pytest.mark.parametrize("run", RUNNERS)
def test_utf8_result_json_is_parsed(fake_docker, executor, run):
    fake_docker(UTF8_RESULT)

    assert run(executor) == (True, None, {"name": "café"})


@pytest.mark.parametrize("run", RUNNERS)
def test_result_json_that_is_not_json_leaves_the_job_succeeded_with_no_output(
    fake_docker, executor, run
):
    fake_docker(b"not valid json {")

    assert run(executor) == (True, None, None)


EXECUTOR_OUTPUT = """
import tako_vm.execution.worker as worker
from tako_vm.config import TakoVMConfig
worker._gvisor_available = True
executor = worker.CodeExecutor(config=TakoVMConfig(security_mode="permissive", data_dir="data"))
print(ascii(executor.execute_job({"code": "pass", "input_data": {}})["output"]))
"""

SANDBOX_OUTPUT = """
from tako_vm.sandbox import Sandbox
print(ascii(Sandbox().run("pass").output))
"""


@pytest.mark.parametrize("code", [EXECUTOR_OUTPUT, SANDBOX_OUTPUT], ids=["executor_job", "sandbox"])
def test_result_json_is_read_as_utf8_on_a_host_with_an_ascii_locale(fake_docker, tmp_path, code):
    fake_docker(UTF8_RESULT)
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
    assert child.stdout.decode("ascii").strip() == ascii({"name": "café"})
