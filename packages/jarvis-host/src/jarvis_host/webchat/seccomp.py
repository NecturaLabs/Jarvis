"""The seccomp filter a browser chat command runs under, for `bwrap --seccomp`.

Kernel interfaces a command has no use for, and that keep turning up in kernel exploits, fail with
`EPERM`: io_uring, the key rings, BPF, userfaultfd, perf events, `AF_VSOCK` sockets and new user
namespaces (`--disable-userns` already stops those; this is the second lock). `clone3` fails with
`ENOSYS`, since its flags sit behind a pointer a filter cannot read; the C library then falls back
to `clone`, whose flags the filter checks. Everything else is allowed.

The program is classic BPF over `struct seccomp_data` for x86-64. A call made through another
ABI (32-bit `int 0x80`, x32) has other numbers, so it is never let through: x32 calls fail with
`ENOSYS` and a foreign architecture kills the process.
"""

import errno
import os
import platform
import struct

AUDIT_ARCH_X86_64 = 0xC000003E
X32_SYSCALL_BIT = 0x40000000
CLONE_NEWUSER = 0x10000000
AF_VSOCK = 40

# x86-64 system call numbers (arch/x86/entry/syscalls/syscall_64.tbl)
DENIED = {
    "add_key": 248,
    "request_key": 249,
    "keyctl": 250,
    "perf_event_open": 298,
    "bpf": 321,
    "userfaultfd": 323,
    "io_uring_setup": 425,
    "io_uring_enter": 426,
    "io_uring_register": 427,
}
CLONE = 56
UNSHARE = 272
CLONE3 = 435
SOCKET = 41
SOCKETPAIR = 53

_LD_W_ABS = 0x20  # BPF_LD | BPF_W | BPF_ABS
_JEQ = 0x15  # BPF_JMP | BPF_JEQ | BPF_K
_JGE = 0x35  # BPF_JMP | BPF_JGE | BPF_K
_JSET = 0x45  # BPF_JMP | BPF_JSET | BPF_K
_RET = 0x06  # BPF_RET | BPF_K
_ALLOW = 0x7FFF0000  # SECCOMP_RET_ALLOW
_ERRNO = 0x00050000  # SECCOMP_RET_ERRNO
_KILL_PROCESS = 0x80000000  # SECCOMP_RET_KILL_PROCESS
_NR = 0  # offsetof(struct seccomp_data, nr)
_ARCH = 4  # offsetof(struct seccomp_data, arch)
_ARG0 = 16  # low half of args[0], little-endian


class UnsupportedError(OSError):
    """The filter is written for x86-64 and this machine is something else."""


def _op(code: int, k: int, jt: int = 0, jf: int = 0) -> bytes:
    return struct.pack("<HBBI", code, jt, jf, k)


def _refuse_if(nr: int, test: int, value: int) -> list[bytes]:
    """Refuse call `nr` when its first argument passes `test` with `value`; allow it otherwise."""
    return [
        _op(_JEQ, nr, 0, 4),
        _op(_LD_W_ABS, _ARG0),
        _op(test, value, 0, 1),
        _op(_RET, _ERRNO | errno.EPERM),
        _op(_RET, _ALLOW),
    ]


def program() -> bytes:
    """Return the compiled filter: an array of `struct sock_filter`, as `bwrap --seccomp` reads.

    Raises:
        UnsupportedError: the machine is not x86-64, so the numbers here would be wrong.
    """
    if platform.machine() != "x86_64":
        msg = f"the command sandbox's seccomp filter supports x86-64, not {platform.machine()}"
        raise UnsupportedError(msg)
    ops = [
        _op(_LD_W_ABS, _ARCH),
        _op(_JEQ, AUDIT_ARCH_X86_64, 1, 0),
        _op(_RET, _KILL_PROCESS),
        _op(_LD_W_ABS, _NR),
        _op(_JGE, X32_SYSCALL_BIT, 0, 1),
        _op(_RET, _ERRNO | errno.ENOSYS),
        _op(_JEQ, CLONE3, 0, 1),
        _op(_RET, _ERRNO | errno.ENOSYS),
    ]
    for nr in DENIED.values():
        ops += [_op(_JEQ, nr, 0, 1), _op(_RET, _ERRNO | errno.EPERM)]
    # Each block below ends in a return, so the number is still in the accumulator after a miss.
    ops += _refuse_if(UNSHARE, _JSET, CLONE_NEWUSER)
    ops += _refuse_if(CLONE, _JSET, CLONE_NEWUSER)
    ops += _refuse_if(SOCKET, _JEQ, AF_VSOCK)
    ops += _refuse_if(SOCKETPAIR, _JEQ, AF_VSOCK)
    ops.append(_op(_RET, _ALLOW))
    return b"".join(ops)


def program_fd() -> int:
    """Return a readable descriptor at the start of the compiled filter, for `--seccomp FD`.

    The caller passes it to the child and closes it.
    """
    fd = os.memfd_create("jarvis-seccomp")
    try:
        os.write(fd, program())
        os.lseek(fd, 0, os.SEEK_SET)
    except BaseException:
        os.close(fd)
        raise
    return fd
