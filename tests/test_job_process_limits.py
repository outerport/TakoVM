"""The limits on how many processes and threads a one-shot job can start.

A job's code runs as uid 1000. Under runc that is the host's uid 1000: the
kernel counts RLIMIT_NPROC (``--ulimit=nproc``) over every task that uid owns on
the host, in or out of any container, so a host whose uid 1000 already holds
``nproc_hard`` tasks refuses the job's very first exec. Under runc the job's
bound is ``--pids-limit``, a cgroup limit on the container's own tasks.

Under runsc the job's tasks live in the sandbox kernel, which counts RLIMIT_NPROC
over the sandbox's own tasks only, and ``--pids-limit`` does not stop the job's
threads; there the nproc ulimit is the job's bound.
"""

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

import tako_vm.execution.worker as worker_module
from tako_vm.config import ContainerLimits, TakoVMConfig

from .conftest import requires_docker, requires_executor_image

SANDBOX_UID = 1000

# Starts up to N threads that wait on one event, then prints how many started.
THREADS_JOB = """
import json, threading
started, release = [], threading.Event()
try:
    for _ in range({n}):
        thread = threading.Thread(target=release.wait)
        thread.start()
        started.append(thread)
except RuntimeError:
    pass
release.set()
print(json.dumps({{"started": len(started)}}))
"""

# Forks up to N children that wait on one pipe, then prints how many were forked.
FORK_JOB = """
import json, os
read_end, write_end = os.pipe()
children = []
try:
    for _ in range({n}):
        pid = os.fork()
        if pid == 0:
            os.close(write_end)
            os.read(read_end, 1)
            os._exit(0)
        children.append(pid)
except BlockingIOError:
    pass
os.close(write_end)
for pid in children:
    os.waitpid(pid, 0)
print(json.dumps({{"forked": len(children)}}))
"""

# Starts N threads as the container's user, then says so and sleeps.
NEIGHBOUR = """
import sys, threading, time
release = threading.Event()
for _ in range(int(sys.argv[1])):
    threading.Thread(target=release.wait, daemon=True).start()
print("ready", flush=True)
time.sleep(600)
"""


def tasks_owned_by(uid):
    """Count the host's tasks (threads included) whose real uid is ``uid``."""
    count = 0
    for status in Path("/proc").glob("[0-9]*/task/[0-9]*/status"):
        try:
            text = status.read_text()
        except (FileNotFoundError, ProcessLookupError):
            # The task exited between the glob and the read.
            continue
        for line in text.splitlines():
            if line.startswith("Uid:"):
                count += int(line.split()[1]) == uid
                break
    return count


@pytest.fixture
def host_uid_tasks():
    """Make the host's uid 1000 hold at least ``n`` tasks, in a container of its own."""
    names = []

    def hold(n):
        name = f"tako-test-uid-holder-{uuid.uuid4().hex[:12]}"
        names.append(name)
        # No --rm: a holder that dies keeps its logs for the message below, and
        # the teardown removes it.
        started = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                f"--name={name}",
                "--network=none",
                f"--user={SANDBOX_UID}:{SANDBOX_UID}",
                "--entrypoint=python",
                "code-executor:latest",
                "-c",
                NEIGHBOUR,
                str(n),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert started.returncode == 0, started.stderr
        deadline = time.monotonic() + 30
        logs = ""
        while "ready" not in logs and time.monotonic() < deadline:
            time.sleep(0.2)
            read = subprocess.run(
                ["docker", "logs", name], capture_output=True, text=True, timeout=30
            )
            logs = read.stdout + read.stderr
        assert "ready" in logs, f"the container holding {n} threads never started them: {logs!r}"
        held = tasks_owned_by(SANDBOX_UID)
        assert held >= n, f"the host's uid {SANDBOX_UID} holds {held} tasks, not {n} or more"

    yield hold
    for name in names:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, timeout=60)


def run_job(code, **config):
    """Run ``code`` as a one-shot job and return its last stdout line as JSON."""
    result = worker_module.CodeExecutor(config=TakoVMConfig(**config)).execute_job(
        {"code": code, "input_data": {}}
    )
    assert result["success"], result
    return json.loads(result["stdout"].strip().splitlines()[-1])


def runc_job(code, limits):
    return run_job(
        code,
        security_mode="permissive",
        container_runtime="runc",
        # As test.yml runs every Docker test: GitHub's Docker cannot drop the
        # capability bounding set.
        enable_cap_restrictions=False,
        container_limits=limits,
    )


def test_a_job_under_runc_gets_no_nproc_ulimit(docker_run_args):
    args = docker_run_args(
        TakoVMConfig(
            security_mode="permissive",
            container_runtime="runc",
            container_limits=ContainerLimits(nproc_soft=20, nproc_hard=30, pids_limit=40),
        )
    )
    assert "--pids-limit=40" in args, args
    assert [arg for arg in args if arg.startswith("--ulimit=nproc")] == [], args


def test_a_job_asking_for_runsc_on_a_host_without_it_gets_no_nproc_ulimit(
    docker_run_args, monkeypatch
):
    """The default config asks for runsc and, being permissive, runs the job
    under runc on a host without gVisor: the runtime the job runs under decides."""
    monkeypatch.setattr(worker_module, "_gvisor_available", False)
    args = docker_run_args(
        TakoVMConfig(
            security_mode="permissive",
            container_runtime="runsc",
            container_limits=ContainerLimits(nproc_soft=20, nproc_hard=30, pids_limit=40),
        )
    )
    assert "--runtime=runsc" not in args, args
    assert "--pids-limit=40" in args, args
    assert [arg for arg in args if arg.startswith("--ulimit=nproc")] == [], args


def test_a_job_under_runsc_gets_the_configured_nproc_ulimit(docker_run_args):
    args = docker_run_args(
        TakoVMConfig(
            security_mode="permissive",
            container_runtime="runsc",
            container_limits=ContainerLimits(nproc_soft=20, nproc_hard=30, pids_limit=40),
        )
    )
    assert "--ulimit=nproc=20:30" in args, args


@requires_docker
@requires_executor_image
@pytest.mark.skipif(sys.platform != "linux", reason="counts the host's tasks in /proc")
def test_a_job_under_runc_starts_threads_while_the_hosts_uid_holds_more_than_nproc(
    host_uid_tasks,
):
    """GUARD: fails when a job under runc carries an nproc ulimit, which counts
    the host's uid-1000 tasks; past it the job's exec is refused ("exec failed:
    resource temporarily unavailable") before any of its code runs."""
    limits = ContainerLimits()
    host_uid_tasks(limits.nproc_hard + 10)
    assert runc_job(THREADS_JOB.format(n=20), limits) == {"started": 20}


@requires_docker
@requires_executor_image
def test_a_fork_bomb_under_runc_stops_below_pids_limit():
    """PROTECTION: fails when a job under runc can fork past its ``pids_limit``."""
    limits = ContainerLimits(pids_limit=30)
    forked = runc_job(FORK_JOB.format(n=3 * limits.pids_limit), limits)["forked"]
    # The container's other processes hold a few of its pids, so the job
    # forks a little short of the limit.
    assert limits.pids_limit // 2 <= forked < limits.pids_limit, forked


@requires_docker
@requires_executor_image
@pytest.mark.requires_gvisor
@pytest.mark.skipif(sys.platform != "linux", reason="counts the host's tasks in /proc")
def test_a_thread_bomb_under_runsc_stops_at_nproc_whatever_the_hosts_uid_holds(host_uid_tasks):
    """PROTECTION: fails when a job under runsc can start threads past its
    nproc ulimit (``--pids-limit`` does not bound a runsc job's threads), or
    when the host's uid-1000 tasks count against that ulimit."""
    limits = ContainerLimits(nproc_soft=20, nproc_hard=20)
    host_uid_tasks(limits.nproc_hard + 10)
    started = run_job(
        THREADS_JOB.format(n=60),
        security_mode="strict",
        container_runtime="runsc",
        enable_cap_restrictions=False,
        container_limits=limits,
    )["started"]
    assert limits.nproc_hard // 2 <= started <= limits.nproc_hard, started
