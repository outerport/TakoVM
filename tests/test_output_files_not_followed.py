"""The host reads a job's /output entries only as regular files inside the output directory.

A job chooses what it leaves in /output, so an entry there may be a symbolic link
to a file on the host or a FIFO. The host never follows the link and never blocks
on the FIFO: a ``result.json`` that is not a regular file, or that is larger than
the artifact size limit, fails a job that otherwise succeeded with a plain error;
an artifact that is not a regular file is skipped; a ``.tako_phase`` that is not a
regular file leaves the record without timing. An entry the host process may not open
(mode 000, for a host that is not root) is refused the same way. This covers a ``CodeExecutor`` job,
a ``CodeExecutor`` job with an execution record, and a library-mode ``Sandbox``
run. A fake ``docker`` first on PATH stands in for ``docker run`` and runs a shell
snippet inside the directory mounted at /output.
"""

import hashlib
import os
import sys

import pytest

import tako_vm.execution.health as health_module
import tako_vm.execution.worker as worker_module
from tako_vm.config import TakoVMConfig
from tako_vm.execution.health import DockerCircuitBreaker
from tako_vm.sandbox import Sandbox
from tako_vm.security import DEFAULT_MAX_ARTIFACT_BYTES

HOST_FILE_CONTENT = '{"host": "file"}'
EXECUTOR_MAX_ARTIFACT_BYTES = 1024

# A blocked read of a FIFO never returns; the per-test timeout turns that into a failure.
FIFO_TIMEOUT_SECONDS = 20

# Root opens a mode-000 file anyway, so the unreadable-entry tests mean nothing as root.
needs_non_root = pytest.mark.skipif(os.geteuid() == 0, reason="root may open a file of mode 000")


def socket_plant(name):
    """Shell that leaves a Unix socket named ``name`` in the current directory."""
    return f"{sys.executable} -c 'import socket; socket.socket(socket.AF_UNIX).bind(\"{name}\")'"


@pytest.fixture
def host_file(tmp_path):
    """A file outside the job's output directory, which a job may name in a link."""
    path = tmp_path / "host" / "host-file.json"
    path.parent.mkdir()
    path.write_text(HOST_FILE_CONTENT)
    return path


@pytest.fixture
def fake_docker(monkeypatch, tmp_path):
    """Put a ``docker`` on PATH that runs ``plant`` (shell) inside the /output mount."""

    def install(plant, exit_code=0):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "plant.sh").write_text(plant + "\n")
        docker = bin_dir / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            # ``docker image inspect`` finds the image, so Sandbox does not build one.
            '[ "$1" = image ] && exit 0\n'
            'for arg in "$@"; do\n'
            '  case "$arg" in\n'
            "    --mount=type=bind,source=*,target=/output)\n"
            "      dir=${arg#--mount=type=bind,source=}\n"
            "      dir=${dir%,target=/output}\n"
            f"      (cd \"$dir\" && . '{bin_dir}/plant.sh') || exit 99\n"
            "      ;;\n"
            "  esac\n"
            "done\n"
            f"exit {exit_code}\n"
        )
        docker.chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)

    return install


@pytest.fixture(autouse=True)
def breaker(monkeypatch):
    monkeypatch.setattr(health_module, "_circuit_breaker", DockerCircuitBreaker())


@pytest.fixture
def executor(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_module, "_gvisor_available", True)
    config = TakoVMConfig(
        security_mode="permissive",
        data_dir=str(tmp_path / "data"),
        max_artifact_bytes=EXECUTOR_MAX_ARTIFACT_BYTES,
    )
    return worker_module.CodeExecutor(config=config)


def run_executor_job(executor):
    """Return (succeeded, error message, parsed output) of a ``CodeExecutor`` job."""
    result = executor.execute_job({"code": "pass", "input_data": {}})
    return result["success"], result.get("error"), result.get("output")


def run_executor_record(executor):
    """Return (succeeded, error message, parsed output) of a ``CodeExecutor`` job with a record."""
    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})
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


def oversized_json_plant(size):
    """Shell that writes a valid JSON object of exactly ``size`` bytes to result.json."""
    padding = size - len('{"pad": ""}')
    return (
        '{ printf \'{"pad": "\'; '
        f"head -c {padding} /dev/zero | tr '\\0' a; "
        "printf '\"}'; } > result.json"
    )


@pytest.mark.parametrize("run", RUNNERS)
def test_result_json_linked_to_a_host_file_fails_the_job(fake_docker, executor, host_file, run):
    fake_docker(f"ln -s '{host_file}' result.json")

    succeeded, error, output = run(executor)

    assert output is None
    assert succeeded is False
    assert error == "result.json is not a regular file"


@pytest.mark.timeout(FIFO_TIMEOUT_SECONDS)
@pytest.mark.parametrize("run", RUNNERS)
def test_result_json_that_is_a_fifo_fails_the_job(fake_docker, executor, run):
    fake_docker("mkfifo result.json")

    succeeded, error, output = run(executor)

    assert output is None
    assert succeeded is False
    assert error == "result.json is not a regular file"


def test_record_of_a_refused_result_json_has_an_output_error(fake_docker, executor, host_file):
    fake_docker(f"ln -s '{host_file}' result.json")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert record.status == "failed"
    assert record.error is not None
    assert record.error.type == "output_error"


@pytest.mark.parametrize("run", [p for p in RUNNERS if p.id != "sandbox"])
def test_result_json_over_the_artifact_limit_fails_the_job(fake_docker, executor, run):
    fake_docker(oversized_json_plant(EXECUTOR_MAX_ARTIFACT_BYTES + 1))

    succeeded, error, output = run(executor)

    assert output is None
    assert succeeded is False
    assert error == f"result.json is larger than {EXECUTOR_MAX_ARTIFACT_BYTES} bytes"


@pytest.mark.parametrize("run", [p for p in RUNNERS if p.id != "sandbox"])
def test_result_json_at_the_artifact_limit_is_parsed(fake_docker, executor, run):
    fake_docker(oversized_json_plant(EXECUTOR_MAX_ARTIFACT_BYTES))

    succeeded, error, output = run(executor)

    assert (succeeded, error) == (True, None)
    assert output == {"pad": "a" * (EXECUTOR_MAX_ARTIFACT_BYTES - len('{"pad": ""}'))}


def test_result_json_over_the_default_artifact_limit_fails_a_library_mode_run(fake_docker):
    fake_docker(oversized_json_plant(DEFAULT_MAX_ARTIFACT_BYTES + 1))

    result = Sandbox().run("pass")

    assert result.output is None
    assert result.success is False
    assert result.error == f"result.json is larger than {DEFAULT_MAX_ARTIFACT_BYTES} bytes"


@pytest.mark.parametrize("run", RUNNERS)
def test_failed_job_keeps_its_own_error_when_result_json_is_refused(
    fake_docker, executor, host_file, run
):
    fake_docker(":", exit_code=3)
    control = run(executor)
    fake_docker(f"ln -s '{host_file}' result.json", exit_code=3)

    assert run(executor) == control
    assert control[0] is False


@pytest.mark.parametrize("run", RUNNERS)
def test_regular_result_json_is_parsed(fake_docker, executor, run):
    fake_docker("""printf '{"ok": true}' > result.json""")

    assert run(executor) == (True, None, {"ok": True})


@pytest.mark.parametrize("run", RUNNERS)
def test_missing_result_json_leaves_the_job_succeeded_with_no_output(fake_docker, executor, run):
    fake_docker(":")

    assert run(executor) == (True, None, None)


def stored_artifacts(executor, record):
    """Names of the artifact files stored on the host for ``record``."""
    artifacts_dir = executor.config.data_dir / "runs" / record.execution_id / "artifacts"
    return sorted(p.name for p in artifacts_dir.iterdir()) if artifacts_dir.exists() else []


def test_artifact_linked_to_a_host_file_is_not_collected(fake_docker, executor, host_file):
    fake_docker(f"ln -s '{host_file}' leak.json && printf 'kept' > kept.txt")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert [a.name for a in record.artifacts] == ["kept.txt"]
    assert stored_artifacts(executor, record) == ["kept.txt"]
    assert record.status == "succeeded"


@pytest.mark.timeout(FIFO_TIMEOUT_SECONDS)
def test_artifact_that_is_a_fifo_is_not_collected(fake_docker, executor):
    fake_docker("mkfifo pipe && printf 'kept' > kept.txt")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert [a.name for a in record.artifacts] == ["kept.txt"]
    assert stored_artifacts(executor, record) == ["kept.txt"]
    assert record.status == "succeeded"


def test_collected_artifact_matches_the_file_the_job_wrote(fake_docker, executor):
    fake_docker("printf 'artifact bytes' > out.txt")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    [artifact] = record.artifacts
    stored = executor.config.data_dir / artifact.storage_key
    assert stored.read_bytes() == b"artifact bytes"
    assert artifact.size_bytes == len(b"artifact bytes")
    assert artifact.sha256 == hashlib.sha256(b"artifact bytes").hexdigest()


def test_artifact_over_the_size_limit_is_not_collected(fake_docker, executor):
    fake_docker(f"head -c {EXECUTOR_MAX_ARTIFACT_BYTES + 1} /dev/zero > big.bin")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert record.artifacts == []
    assert stored_artifacts(executor, record) == []


PHASE_FILE = "phase=completed\nstartup_ms=5\nexecution_ms=7\ntotal_ms=12\n"


def test_phase_file_is_read_into_the_record_timing(fake_docker, executor):
    fake_docker(f"printf '{PHASE_FILE}' > .tako_phase")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert record.timing is not None
    assert (record.timing.startup_ms, record.timing.execution_ms) == (5, 7)


def test_phase_file_linked_to_a_host_file_is_not_read(fake_docker, executor, tmp_path):
    host_phase = tmp_path / "host" / "phase"
    host_phase.parent.mkdir()
    host_phase.write_text(PHASE_FILE)
    fake_docker(f"ln -s '{host_phase}' .tako_phase")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert record.timing is None
    assert record.status == "succeeded"


@pytest.mark.timeout(FIFO_TIMEOUT_SECONDS)
def test_phase_file_that_is_a_fifo_is_not_read(fake_docker, executor):
    fake_docker("mkfifo .tako_phase")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert record.timing is None
    assert record.status == "succeeded"


@needs_non_root
@pytest.mark.parametrize("run", RUNNERS)
def test_result_json_the_host_may_not_open_fails_the_job(fake_docker, executor, run):
    fake_docker("""printf '{"ok": true}' > result.json && chmod 000 result.json""")

    assert run(executor) == (False, "result.json is not readable", None)


@pytest.mark.parametrize("run", RUNNERS)
def test_result_json_that_is_a_socket_fails_the_job(fake_docker, executor, run):
    fake_docker(socket_plant("result.json"))

    assert run(executor) == (False, "result.json is not a regular file", None)


@needs_non_root
def test_artifact_the_host_may_not_open_is_not_collected(fake_docker, executor):
    fake_docker("printf 'x' > locked.txt && chmod 000 locked.txt && printf 'kept' > kept.txt")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert [a.name for a in record.artifacts] == ["kept.txt"]
    assert record.status == "succeeded"


def test_artifact_that_is_a_socket_is_not_collected(fake_docker, executor):
    fake_docker(socket_plant("sock") + " && printf 'kept' > kept.txt")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert [a.name for a in record.artifacts] == ["kept.txt"]
    assert record.status == "succeeded"


def test_artifacts_past_the_total_limit_are_not_collected(fake_docker, monkeypatch, tmp_path):
    monkeypatch.setattr(worker_module, "_gvisor_available", True)
    config = TakoVMConfig(
        security_mode="permissive",
        data_dir=str(tmp_path / "data"),
        max_artifact_bytes=EXECUTOR_MAX_ARTIFACT_BYTES,
        max_total_artifacts_bytes=EXECUTOR_MAX_ARTIFACT_BYTES,
    )
    executor = worker_module.CodeExecutor(config=config)
    # Each file is within the per-artifact limit; the two together are over the total.
    half = EXECUTOR_MAX_ARTIFACT_BYTES // 2 + 1
    fake_docker(f"head -c {half} /dev/zero > a.bin && head -c {half} /dev/zero > b.bin")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert len(record.artifacts) == 1
    assert stored_artifacts(executor, record) == [record.artifacts[0].name]


@needs_non_root
def test_phase_file_the_host_may_not_open_is_not_read(fake_docker, executor):
    fake_docker(f"printf '{PHASE_FILE}' > .tako_phase && chmod 000 .tako_phase")

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert (record.status, record.timing) == ("succeeded", None)


def test_phase_file_over_its_limit_is_not_read(fake_docker, executor):
    # A valid phase file padded with blank lines to more than the 4 KiB a phase file may hold.
    padding = 8192
    fake_docker(
        f"{{ printf '{PHASE_FILE}'; head -c {padding} /dev/zero | tr '\\0' '\\n'; }} > .tako_phase"
    )

    record = executor.execute_job_with_record("job-output", {"code": "pass", "input_data": {}})

    assert (record.status, record.timing) == ("succeeded", None)
