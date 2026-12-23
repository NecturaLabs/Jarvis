//! The seccomp filter a command runs under. `webchat/seccomp.py` in Rust.
//!
//! Kernel interfaces a command has no use for, and that keep turning up in kernel exploits, fail
//! with `EPERM`: io_uring, the key rings, BPF, userfaultfd, perf events, `AF_VSOCK` sockets and new
//! user namespaces. `clone3` fails with `ENOSYS`, since its flags sit behind a pointer a filter
//! cannot read; the C library then falls back to `clone`, whose flags the filter checks. All else is
//! allowed.
//!
//! The program is classic BPF over `struct seccomp_data` for x86-64. A call made through another ABI
//! has other numbers, so it is never let through: x32 calls fail with `ENOSYS`, and a foreign
//! architecture ends the process.

const ARCH_X86_64: u32 = 0xC000_003E;
const X32_BIT: u32 = 0x4000_0000;
const NEW_USER: u32 = 0x1000_0000;
const AF_VSOCK: u32 = 40;

/// add_key, request_key, keyctl, perf_event_open, bpf, userfaultfd, io_uring's setup, enter and
/// register, by their numbers for x86-64.
const DENIED: [u32; 9] = [248, 249, 250, 298, 321, 323, 425, 426, 427];
const CLONE: u32 = 56;
const UNSHARE: u32 = 272;
const CLONE3: u32 = 435;
const SOCKET: u32 = 41;
const SOCKETPAIR: u32 = 53;

/// Instructions: load a word, jump when equal, at least or with a bit in common, return.
const LOAD: u16 = 0x20;
const EQUAL: u16 = 0x15;
const AT_LEAST: u16 = 0x35;
const ANY_BIT: u16 = 0x45;
const RETURN: u16 = 0x06;

const ALLOW: u32 = 0x7FFF_0000;
const NOT_PERMITTED: u32 = 0x0005_0000 | 1; // SECCOMP_RET_ERRNO with EPERM
const NOT_THERE: u32 = 0x0005_0000 | 38; // ... with ENOSYS
const END: u32 = 0x8000_0000;

/// Where `struct seccomp_data` holds the call's number, the architecture, and the low half of the
/// first argument.
const NUMBER: u32 = 0;
const ARCHITECTURE: u32 = 4;
const ARGUMENT: u32 = 16;

/// A filter in bytes, as `bwrap --seccomp` reads it.
#[derive(Default)]
struct Filter(Vec<u8>);

impl Filter {
    /// Adds an instruction. A jump skips `yes` or `no` of those after it.
    fn put(&mut self, code: u16, value: u32, yes: u8, no: u8) -> &mut Self {
        self.0.extend(code.to_ne_bytes());
        self.0.extend([yes, no]);
        self.0.extend(value.to_ne_bytes());
        self
    }

    /// Refuses the call `number` when its first argument passes `test` with `value`.
    fn refuse_if(&mut self, number: u32, test: u16, value: u32) {
        self.put(EQUAL, number, 0, 4)
            .put(LOAD, ARGUMENT, 0, 0)
            .put(test, value, 0, 1)
            .put(RETURN, NOT_PERMITTED, 0, 0)
            .put(RETURN, ALLOW, 0, 0);
    }
}

/// The filter, or None where the numbers here would be wrong.
pub fn program() -> Option<Vec<u8>> {
    if !cfg!(all(target_arch = "x86_64", target_os = "linux")) {
        return None;
    }
    let mut filter = Filter::default();
    filter
        .put(LOAD, ARCHITECTURE, 0, 0)
        .put(EQUAL, ARCH_X86_64, 1, 0)
        .put(RETURN, END, 0, 0)
        .put(LOAD, NUMBER, 0, 0)
        .put(AT_LEAST, X32_BIT, 0, 1)
        .put(RETURN, NOT_THERE, 0, 0)
        .put(EQUAL, CLONE3, 0, 1)
        .put(RETURN, NOT_THERE, 0, 0);
    for number in DENIED {
        filter
            .put(EQUAL, number, 0, 1)
            .put(RETURN, NOT_PERMITTED, 0, 0);
    }
    // Each of these ends in a return, so the number is still loaded after a miss.
    filter.refuse_if(UNSHARE, ANY_BIT, NEW_USER);
    filter.refuse_if(CLONE, ANY_BIT, NEW_USER);
    filter.refuse_if(SOCKET, EQUAL, AF_VSOCK);
    filter.refuse_if(SOCKETPAIR, EQUAL, AF_VSOCK);
    filter.put(RETURN, ALLOW, 0, 0);
    Some(filter.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// `tests/test_webchat_engine_cases.py` holds Python's to the same. What it stops is tried in
    /// `tests/test_webchat_seccomp.py`.
    #[test]
    fn it_is_the_filter_python_writes() -> anyhow::Result<()> {
        let cases = include_str!("../../../../contracts/cases/web_engine.json");
        let cases: serde_json::Value = serde_json::from_str(cases)?;
        let ours = program().map(|filter| jarvis_contracts::words::hex(&filter));
        assert_eq!(cases["seccomp"], serde_json::json!(ours));
        Ok(())
    }
}
