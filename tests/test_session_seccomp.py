"""The seccomp profile a session container runs with.

Under gVisor (runsc registered with ``--oci-seccomp``) a session container is
given ``tako_vm/session_seccomp_profile.json``: Docker's default profile with
``clone3`` allowed, because runsc before release-20261012.0 answers Docker's
default ``clone3`` rule with EPERM instead of ENOSYS, and no thread can start.
Under runc, and on Docker Desktop, no profile is passed and Docker's default
applies.
"""

import importlib.util
import json
from pathlib import Path

import pytest

import tako_vm.execution.worker as worker_module
import tako_vm.server.sessions as sessions_module
import tako_vm.session as session_module
from tako_vm.config import reset_config
from tako_vm.server.sessions import SessionManager
from tako_vm.session import (
    LocalTakoSession,
    build_session_docker_command,
    session_seccomp_profile_path,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "moby-seccomp-default.json"
SCRIPT = REPO_ROOT / "scripts" / "update_session_seccomp_profile.py"


def _session_cmd(runtime):
    return build_session_docker_command(
        container_name="tako-session-test",
        workspace=Path("/tmp/tako-vm-workspace/sessions/test"),
        image="code-executor:latest",
        memory_limit="512m",
        cpu_limit=1.0,
        network_enabled=False,
        workspace_mount="/workspace",
        enable_cap_restrictions=True,
        runtime=runtime,
    )


def _seccomp_options(cmd):
    return [part for part in cmd if part.startswith("--security-opt=seccomp")]


def _load_script():
    spec = importlib.util.spec_from_file_location("update_session_seccomp_profile", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestSessionCommandSeccompOption:
    def test_runsc_on_linux_passes_the_session_profile(self, monkeypatch):
        monkeypatch.setattr(session_module, "is_native_linux", lambda: True)
        options = _seccomp_options(_session_cmd("runsc"))
        assert options == [f"--security-opt=seccomp={session_seccomp_profile_path()}"]

    @pytest.mark.parametrize("runtime", [None, "runc"])
    def test_runc_passes_no_profile(self, monkeypatch, runtime):
        # Docker's default applies under runc; allowing clone3 there would
        # loosen it. resolve_runtime returns "runc" for it.
        monkeypatch.setattr(session_module, "is_native_linux", lambda: True)
        assert _seccomp_options(_session_cmd(runtime)) == []

    def test_runsc_on_docker_desktop_passes_no_profile(self, monkeypatch):
        monkeypatch.setattr(session_module, "is_native_linux", lambda: False)
        assert _seccomp_options(_session_cmd("runsc")) == []

    def test_the_profile_is_in_the_package_directory(self):
        path = session_seccomp_profile_path()
        assert path.is_file(), f"{path} is missing from the tako_vm package directory"
        assert json.loads(path.read_text())["defaultAction"] == "SCMP_ACT_ERRNO"


class TestSessionProfileContent:
    def test_shipped_profile_is_the_fixture_rendered(self):
        rendered = _load_script().render(FIXTURE.read_bytes())
        assert session_seccomp_profile_path().read_bytes() == rendered, (
            "tako_vm/session_seccomp_profile.json is not what "
            "scripts/update_session_seccomp_profile.py renders from the fixture; re-run the script"
        )

    def test_only_the_clone3_rule_differs_from_docker_default(self):
        upstream = json.loads(FIXTURE.read_text())
        session = json.loads(session_seccomp_profile_path().read_text())
        assert {k: v for k, v in session.items() if k != "syscalls"} == {
            k: v for k, v in upstream.items() if k != "syscalls"
        }
        differing = [
            (theirs, ours)
            for theirs, ours in zip(upstream["syscalls"], session["syscalls"])
            if theirs != ours
        ]
        assert len(upstream["syscalls"]) == len(session["syscalls"])
        assert differing == [
            (
                {
                    "names": ["clone3"],
                    "action": "SCMP_ACT_ERRNO",
                    "errnoRet": 38,
                    "excludes": {"caps": ["CAP_SYS_ADMIN"]},
                },
                {"names": ["clone3"], "action": "SCMP_ACT_ALLOW"},
            )
        ]

    def test_render_refuses_a_profile_with_two_clone3_rules(self):
        upstream = json.loads(FIXTURE.read_text())
        upstream["syscalls"] += [r for r in upstream["syscalls"] if r.get("names") == ["clone3"]]
        with pytest.raises(ValueError, match="found 2"):
            _load_script().render(json.dumps(upstream).encode())

    def test_render_refuses_a_profile_without_the_clone3_rule(self):
        upstream = json.loads(FIXTURE.read_text())
        upstream["syscalls"] = [r for r in upstream["syscalls"] if r.get("names") != ["clone3"]]
        with pytest.raises(ValueError, match="clone3"):
            _load_script().render(json.dumps(upstream).encode())


class TestBothSessionBackendsPassTheProfile:
    """Both backends start their container with the command the builder makes,
    so under gVisor both carry the session profile."""

    @pytest.fixture
    def strict_runsc(self, monkeypatch):
        monkeypatch.setattr(worker_module, "_gvisor_available", True)
        monkeypatch.setattr(session_module, "is_native_linux", lambda: True)
        monkeypatch.setenv("TAKO_VM_SECURITY_MODE", "strict")
        monkeypatch.setenv("TAKO_VM_CONTAINER_RUNTIME", "runsc")
        reset_config()
        captured = {}

        def fake_run(cmd, *args, **kwargs):
            captured["cmd"] = cmd

            class _Result:
                returncode = 0
                stdout = ""
                stderr = ""

            return _Result()

        monkeypatch.setattr("subprocess.run", fake_run)
        yield captured
        reset_config()

    def test_local_session(self, strict_runsc, tmp_path):
        LocalTakoSession(workspace=tmp_path).start()
        assert f"--security-opt=seccomp={session_seccomp_profile_path()}" in strict_runsc["cmd"]

    def test_server_session(self, strict_runsc, monkeypatch, tmp_path):
        monkeypatch.setattr(sessions_module, "WORKSPACE_PREFIX_ALLOWLIST", [str(tmp_path)])
        SessionManager().create(
            workspace=tmp_path,
            image="code-executor:latest",
            memory_limit="512m",
            cpu_limit=1.0,
            network_enabled=False,
            workspace_mount="/workspace",
            enable_cap_restrictions=True,
        )
        assert f"--security-opt=seccomp={session_seccomp_profile_path()}" in strict_runsc["cmd"]
