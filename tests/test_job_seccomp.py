"""The seccomp profile a one-shot job container runs with.

``tako_vm/seccomp_profile.json`` refuses every syscall it does not list with
EPERM (``defaultErrnoRet`` 1). A caller that falls back to an older syscall
does so only on ENOSYS or EINVAL, so a syscall left off the list fails the
caller outright instead of degrading it.
"""

import json
from importlib.resources import files

import pytest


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
    ],
)
def test_job_profile_allows(syscall):
    assert syscall in _allowed_syscalls()
