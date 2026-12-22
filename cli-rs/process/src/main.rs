//! The program by itself, for its own tests. The host builds the one it starts in `host-rs/engine`.
#![forbid(unsafe_code)]

fn main() -> std::process::ExitCode {
    jarvis_engine_process::run("")
}
