import ctypes
libc = ctypes.CDLL(None, use_errno=True)
st = {l.split(":")[0]: l.split(":")[1].strip() for l in open("/proc/self/status") if l.startswith(("CapBnd", "Seccomp"))}
print(st, "ptrace_traceme", libc.ptrace(0, 0, None, None), ctypes.get_errno())
