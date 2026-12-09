"""The seccomp profile a one-shot job container runs with.

``tako_vm/seccomp_profile.json`` refuses every syscall it does not list with
EPERM (``defaultErrnoRet`` 1). Most callers that fall back to an older
syscall do so only on ENOSYS or EINVAL, so a syscall left off the list fails
them outright instead of degrading them; the comment on each entry below says
what its refusal does, or that no caller was seen failing.

The profile allows every syscall that Docker's default profile allows with no
argument or capability condition, except the ones ``DENIED_ON_PURPOSE`` names
with a reason. ``tests/fixtures/moby-seccomp-default.json`` is that default
profile, at the moby/profiles tag ``scripts/update_session_seccomp_profile.py``
pins. A syscall that Docker's default profile allows with no argument or
capability condition and that this profile does not list fails the parity test
until it is allowed or given a reason here.
"""

import json
import os
from importlib.resources import files
from pathlib import Path

import pytest

import tako_vm.execution.health as health_module
import tako_vm.execution.worker as worker_module
from tako_vm.config import ContainerLimits, TakoVMConfig
from tako_vm.execution.health import DockerCircuitBreaker
from tako_vm.execution.worker import session_seccomp_profile_path

from .conftest import requires_docker, requires_executor_image

DOCKER_DEFAULT_PROFILE = Path(__file__).resolve().parent / "fixtures" / "moby-seccomp-default.json"


def _allowed_syscalls():
    profile = json.loads(files("tako_vm").joinpath("seccomp_profile.json").read_text())
    return {
        name
        for rule in profile["syscalls"]
        if rule["action"] == "SCMP_ACT_ALLOW" and "args" not in rule
        for name in rule["names"]
    }


@pytest.mark.parametrize(
    "syscall",
    [
        # uv persists every file it writes to its cache with
        # renameat2(RENAME_NOREPLACE); refused, `uv run` and `uv pip install`
        # exit with "Could not persist temporary file".
        "renameat2",
        # glibc's faccessat() calls faccessat2 and falls back only on ENOSYS;
        # refused, the shell's `[ -x f ]`, `[ -r f ]` and `[ -w f ]` and bash's
        # `[[ -x f ]]` read false for every file, `which` finds nothing, and
        # os.access(effective_ids=True) or os.access(follow_symlinks=False)
        # returns False.
        "faccessat2",
        # shutil.copystat copies extended attributes and tolerates only
        # ENOTSUP, ENODATA and EINVAL; refused, shutil.copy2, shutil.copytree
        # and shutil.move across filesystems raise PermissionError, so does
        # `pip install --target` onto another filesystem, and `cp -a`, `cp -p`
        # and `cp --preserve=xattr` exit 1.
        "listxattr",
        "llistxattr",
        "flistxattr",
        "getxattr",
        "lgetxattr",
        "fgetxattr",
        # coreutils sets a file's mode as a POSIX ACL with fsetxattr; refused,
        # `install -m` exits 1.
        "setxattr",
        "lsetxattr",
        "fsetxattr",
        # No caller was seen failing on these; Docker's default profile allows
        # them with the rest of the extended-attribute family.
        "removexattr",
        "lremovexattr",
        "fremovexattr",
        # Refused, signal.alarm() returns 4294967295 and SIGALRM never arrives,
        # so an alarm-based timeout never fires; signal.setitimer() and
        # signal.getitimer() raise.
        "alarm",
        "getitimer",
        "setitimer",
        # os.nice() and os.getpriority() raise PermissionError.
        "getpriority",
        "setpriority",
        # glibc signals its own thread with tgkill(getpid(), gettid());
        # refused, signal.raise_signal() and pthread_kill() of the calling
        # thread fail with EINVAL, abort() ends the process with SIGSEGV
        # instead of SIGABRT, and threading.get_native_id() returns 2**64 - 1.
        "gettid",
        # os.posix_fallocate(), os.posix_fadvise() and os.sendfile() raise
        # PermissionError.
        "fallocate",
        "fadvise64",
        "sendfile",
        # sched_getcpu() returns -1.
        "getcpu",
        # sync() returns nothing, so when refused it silently flushes nothing;
        # syncfs, the per-filesystem form, is allowed with it.
        "sync",
        "syncfs",
        # CPython's subprocess closes inherited descriptors with close_range
        # and, refused, falls back to closing them itself.
        "close_range",
    ],
)
def test_job_profile_allows(syscall):
    assert syscall in _allowed_syscalls()


THIRTY_TWO_BIT_ABI_ONLY = (
    "only a 32-bit x86 or arm program makes this call, so refusing it refuses 32-bit programs; "
    "job images run 64-bit programs"
)
OTHER_ARCHITECTURE = (
    "no such syscall on x86_64, aarch64 or the 32-bit architectures this profile lists"
)

# Syscalls Docker's default profile allows with no condition that the job
# profile refuses, each with the reason.
DENIED_ON_PURPOSE = {
    "name_to_handle_at": (
        "produces the handle that open_by_handle_at turns into an open file outside the caller's "
        "mount; no ordinary program needs it"
    ),
    "modify_ldt": (
        "installs segment descriptors that only 16-bit and legacy 32-bit code uses; its kernel path "
        "has a record of privilege-escalation bugs"
    ),
    "ptrace": "lets a process read and change another process's memory and registers",
    "process_vm_readv": "reads another process's memory",
    "process_vm_writev": "writes another process's memory",
    "prctl": (
        "allowed only for PR_SET_PDEATHSIG and PR_SET_NAME; other options change process-wide "
        "properties such as dumpability, the memory map and speculation controls"
    ),
    **dict.fromkeys(
        (
            "_llseek",
            "_newselect",
            "arm_fadvise64_64",
            "arm_sync_file_range",
            "breakpoint",
            "cacheflush",
            "chown32",
            "clock_adjtime64",
            "clock_getres_time64",
            "clock_gettime64",
            "clock_nanosleep_time64",
            "fadvise64_64",
            "fchown32",
            "fcntl64",
            "fstat64",
            "fstatat64",
            "fstatfs64",
            "ftruncate64",
            "futex_time64",
            "getegid32",
            "geteuid32",
            "getgid32",
            "getgroups32",
            "getresgid32",
            "getresuid32",
            "getuid32",
            "io_pgetevents_time64",
            "ipc",
            "lchown32",
            "lstat64",
            "mmap2",
            "mq_timedreceive_time64",
            "mq_timedsend_time64",
            "ppoll_time64",
            "pselect6_time64",
            "recv",
            "recvmmsg_time64",
            "rt_sigtimedwait_time64",
            "sched_rr_get_interval_time64",
            "semtimedop_time64",
            "send",
            "sendfile64",
            "set_tls",
            "setfsgid32",
            "setfsuid32",
            "setgid32",
            "setgroups32",
            "setregid32",
            "setresgid32",
            "setresuid32",
            "setreuid32",
            "setuid32",
            "sigprocmask",
            "sigreturn",
            "socketcall",
            "stat64",
            "statfs64",
            "sync_file_range2",
            "timer_gettime64",
            "timer_settime64",
            "timerfd_gettime64",
            "timerfd_settime64",
            "truncate64",
            "ugetrlimit",
            "utimensat_time64",
            "waitpid",
        ),
        THIRTY_TWO_BIT_ABI_ONLY,
    ),
    **dict.fromkeys(
        (
            "riscv_flush_icache",
            "riscv_hwprobe",
            "s390_pci_mmio_read",
            "s390_pci_mmio_write",
            "s390_runtime_instr",
            "swapcontext",
        ),
        OTHER_ARCHITECTURE,
    ),
}


def _docker_default_unconditional():
    """The syscalls a rule of Docker's default profile allows with no argument,
    capability condition. A rule limited to some architectures or kernel versions
    counts: its syscalls exist only there."""
    profile = json.loads(DOCKER_DEFAULT_PROFILE.read_text())
    names = set()
    for rule in profile["syscalls"]:
        includes = rule.get("includes", {})
        excludes = rule.get("excludes", {})
        if rule["action"] != "SCMP_ACT_ALLOW" or rule.get("args"):
            continue
        if includes.get("caps") or excludes.get("caps"):
            continue
        names.update(rule["names"])
    return names


def test_job_profile_allows_what_docker_default_allows():
    refused = _docker_default_unconditional() - _allowed_syscalls() - DENIED_ON_PURPOSE.keys()
    assert not refused, (
        f"the job profile refuses {len(refused)} syscalls that Docker's default profile allows: "
        f"{sorted(refused)}. Allow each in tako_vm/seccomp_profile.json, or add it to "
        "DENIED_ON_PURPOSE with the reason."
    )


def test_denied_on_purpose_names_only_syscalls_the_profile_refuses():
    """Every entry is a syscall Docker's default allows with no condition and the
    job profile does not, so the list holds no name that no longer needs a reason."""
    stale = DENIED_ON_PURPOSE.keys() - (_docker_default_unconditional() - _allowed_syscalls())
    assert not stale, f"DENIED_ON_PURPOSE names syscalls it need not: {sorted(stale)}"


JOB_PROFILE = Path(str(files("tako_vm").joinpath("seccomp_profile.json")))


@pytest.fixture
def docker_run_seccomp(monkeypatch, tmp_path):
    """Run one job through CodeExecutor with a ``docker`` on PATH that records
    its arguments, and return the ``--security-opt=seccomp=`` options of its
    ``docker run``."""
    log = tmp_path / "docker-calls"
    docker = tmp_path / "docker"
    docker.write_text(f"#!/bin/sh\nprintf '%s\\037' \"$@\" >> '{log}'\necho >> '{log}'\n")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setattr(health_module, "_circuit_breaker", DockerCircuitBreaker())
    monkeypatch.setattr(worker_module, "_gvisor_available", True)

    def run(runtime, enable_seccomp, native_linux=True, profile_path=JOB_PROFILE):
        monkeypatch.setattr(worker_module, "is_native_linux", lambda: native_linux)
        config = TakoVMConfig(
            security_mode="permissive",
            container_runtime=runtime,
            enable_seccomp=enable_seccomp,
            seccomp_profile_path=str(profile_path),
        )
        worker_module.CodeExecutor(config=config).execute_job({"code": "pass", "input_data": {}})
        calls = [line.split("\x1f")[:-1] for line in log.read_text().splitlines()]
        runs = [args for args in calls if args[:1] == ["run"]]
        assert len(runs) == 1, f"expected one docker run, got {calls}"
        return [arg for arg in runs[0] if arg.startswith("--security-opt=seccomp=")]

    return run


SESSION_PROFILE_OPTION = f"--security-opt=seccomp={session_seccomp_profile_path()}"
JOB_PROFILE_OPTION = f"--security-opt=seccomp={JOB_PROFILE}"


def test_a_job_under_runsc_with_seccomp_on_gets_the_job_profile(docker_run_seccomp):
    assert docker_run_seccomp("runsc", enable_seccomp=True) == [JOB_PROFILE_OPTION]


def test_a_job_under_runc_with_seccomp_on_gets_docker_default(docker_run_seccomp):
    """runc loads the filter before it drops the capability bounding set, and
    the job profile refuses the prctl that does so: under it no container starts."""
    assert docker_run_seccomp("runc", enable_seccomp=True) == []


def test_a_job_under_runsc_with_seccomp_off_gets_the_session_profile(docker_run_seccomp):
    """Docker's default profile, which the job would get otherwise, is one no
    thread starts under on a runsc that answers its clone3 rule with EPERM."""
    assert docker_run_seccomp("runsc", enable_seccomp=False) == [SESSION_PROFILE_OPTION]


def test_a_job_with_seccomp_on_whose_job_profile_is_missing_gets_no_profile(
    docker_run_seccomp, tmp_path
):
    """The session profile stands in only when enable_seccomp is off, never for
    a job profile that was asked for and is not there."""
    missing = tmp_path / "no-such-profile.json"
    assert docker_run_seccomp("runsc", enable_seccomp=True, profile_path=missing) == []


def test_a_job_under_runc_with_seccomp_off_gets_docker_default(docker_run_seccomp):
    assert docker_run_seccomp("runc", enable_seccomp=False) == []


@pytest.mark.parametrize("enable_seccomp", [True, False])
def test_a_job_on_docker_desktop_gets_no_profile(docker_run_seccomp, enable_seccomp):
    assert docker_run_seccomp("runsc", enable_seccomp=enable_seccomp, native_linux=False) == []


@requires_docker
@requires_executor_image
def test_a_job_under_runc_with_seccomp_on_runs():
    """GUARD: fails when a job under runc is given the job profile, which runc
    cannot start a container under (``docker run`` exits 125, "unable to apply
    bounding set")."""
    config = TakoVMConfig(
        security_mode="permissive",
        container_runtime="runc",
        enable_seccomp=True,
        # As test.yml runs every Docker test; runc fails the same way with
        # capability restrictions on, since it drops the bounding set either way.
        enable_cap_restrictions=False,
        # Under runc nproc counts every process of the host's uid 1000, which a
        # desktop host can hold more of than the default 50; the job would then
        # fail to exec for a reason that is not the one under test.
        container_limits=ContainerLimits(nproc_soft=8192, nproc_hard=8192),
    )
    result = worker_module.CodeExecutor(config=config).execute_job(
        {"code": "print('job ran')", "input_data": {}}
    )
    assert result["success"], result
    assert "job ran" in result["stdout"], result
