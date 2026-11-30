"""Run one CodeExecutor job per (runtime, caps, seccomp) and print what the job saw.

usage: probe.py <image>
"""
import itertools
import json
import os
import subprocess
import sys

from tako_vm.config import reset_config
from tako_vm.execution import worker
from tako_vm.execution.worker import CodeExecutor, reset_gvisor_check
from tako_vm.job_types import JobType, JobTypeRegistry

JOB_CODE = r'''
import ctypes, errno, json, os
libc = ctypes.CDLL(None, use_errno=True)
status = {}
for line in open("/proc/self/status"):
    k, _, v = line.partition(":")
    if k in ("CapEff", "CapBnd", "CapPrm", "Seccomp", "NoNewPrivs", "Uid"):
        status[k] = v.strip()
def call(name, *args):
    ctypes.set_errno(0)
    rc = getattr(libc, name)(*args)
    return {"rc": rc, "errno": errno.errorcode.get(ctypes.get_errno(), ctypes.get_errno())}
out = {
    "status": status,
    "ptrace_traceme": call("ptrace", 0, 0, None, None),
    "personality_query": call("personality", 0xFFFFFFFF),
}
json.dump(out, open("/output/result.json", "w"))
print("ran")
'''

real_run = subprocess.run
last_cmd = {}
def spy(cmd, *a, **kw):
    if isinstance(cmd, list) and cmd[:2] == ["docker", "run"]:
        last_cmd["cmd"] = cmd
    return real_run(cmd, *a, **kw)
worker.subprocess.run = spy

image = sys.argv[1]
base_image = len(sys.argv) > 2 and sys.argv[2] == 'base'
for runtime, caps, seccomp in itertools.product(["runc", "runsc"], ["false", "true"], ["false", "true"]):
    os.environ.update(
        TAKO_VM_CONTAINER_RUNTIME=runtime,
        TAKO_VM_SECURITY_MODE="strict" if runtime == "runsc" else "permissive",
        TAKO_VM_ENABLE_CAP_RESTRICTIONS=caps,
        TAKO_VM_ENABLE_SECCOMP=seccomp,
    )
    reset_config()
    reset_gvisor_check()
    last_cmd.clear()
    reg = JobTypeRegistry()
    job = {"id": f"probe-{runtime}-{caps}-{seccomp}", "code": JOB_CODE, "input_data": {}}
    if base_image:
        reg.register(JobType(name="probe", base_image=image), persist=False)
        job["job_type"] = "probe"
    ex = CodeExecutor(docker_image=image, registry=reg)
    r = ex.execute_job(job)
    flags = [c for c in last_cmd.get("cmd", []) if c.startswith(("--cap", "--security-opt", "--runtime"))]
    flags += [c for c in last_cmd.get("cmd", []) if not c.startswith("-") and c not in ("docker", "run")][-1:]
    print(json.dumps({
        "runtime": runtime, "caps": caps, "seccomp": seccomp,
        "success": r.get("success"), "exit_code": r.get("exit_code"),
        "stderr": (r.get("stderr") or "")[-400:], "error": r.get("error"),
        "output": r.get("output"), "flags": flags,
    }))
