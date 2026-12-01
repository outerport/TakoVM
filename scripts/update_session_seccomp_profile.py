#!/usr/bin/env python3
"""Write tako_vm/session_seccomp_profile.json from moby's default seccomp profile.

The session profile is Docker's default profile (github.com/moby/profiles,
``seccomp/default.json``) with one change: ``clone3`` is allowed instead of
answered with ENOSYS. Docker's default answers ``clone3`` with ENOSYS so that
glibc falls back to ``clone``, whose flags seccomp can inspect. gVisor's runsc
before release-20261012.0 ignores a rule's ``errnoRet`` when it enforces an OCI
seccomp profile (``--oci-seccomp``) and returns EPERM, on which glibc does not
fall back, so no thread can start in the container.

Usage::

    python scripts/update_session_seccomp_profile.py              # the pinned tag
    python scripts/update_session_seccomp_profile.py --tag seccomp/v0.2.5

It saves the upstream file verbatim as the test fixture
``tests/fixtures/moby-seccomp-default.json`` and writes the session profile
rendered from it. ``tests/test_session_seccomp.py`` renders the fixture again
and compares the result with the shipped file byte for byte.
"""

import argparse
import json
import sys
import urllib.request
from pathlib import Path

# The moby/profiles seccomp module tag Docker 29.9 vendors.
MOBY_PROFILES_TAG = "seccomp/v0.2.4"

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "moby-seccomp-default.json"
SESSION_PROFILE = REPO_ROOT / "tako_vm" / "session_seccomp_profile.json"


def upstream_url(tag: str) -> str:
    return f"https://raw.githubusercontent.com/moby/profiles/{tag}/seccomp/default.json"


def render(upstream: bytes) -> bytes:
    """The session profile for moby's default profile ``upstream``.

    Raises ValueError unless ``upstream`` holds exactly one rule naming only
    ``clone3`` with the action SCMP_ACT_ERRNO: that rule is the one replaced,
    and a profile without it, or with it shaped otherwise, needs a person to
    look at it.
    """
    profile = json.loads(upstream)
    rules = [
        i
        for i, rule in enumerate(profile["syscalls"])
        if rule.get("names") == ["clone3"] and rule.get("action") == "SCMP_ACT_ERRNO"
    ]
    if len(rules) != 1:
        raise ValueError(f"expected one SCMP_ACT_ERRNO rule naming only clone3, found {len(rules)}")
    profile["syscalls"][rules[0]] = {"names": ["clone3"], "action": "SCMP_ACT_ALLOW"}
    return (json.dumps(profile, indent=2) + "\n").encode("utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tag", default=MOBY_PROFILES_TAG, help="moby/profiles tag to copy")
    args = parser.parse_args()

    with urllib.request.urlopen(upstream_url(args.tag), timeout=30) as response:
        upstream = response.read()
    session = render(upstream)
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_bytes(upstream)
    SESSION_PROFILE.write_bytes(session)
    print(f"wrote {FIXTURE.relative_to(REPO_ROOT)} and {SESSION_PROFILE.relative_to(REPO_ROOT)}")
    if args.tag != MOBY_PROFILES_TAG:
        print(f"update MOBY_PROFILES_TAG in {Path(__file__).name} to {args.tag!r}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
