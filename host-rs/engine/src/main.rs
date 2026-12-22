//! `jarvis-engine`, the program that answers requests in Jarvis Web's sandboxes (ADR 0073). All it does
//! is in `cli-rs/process/`. This crate only adds which sources it was built from.

fn main() -> std::process::ExitCode {
    jarvis_engine_process::run(env!("JARVIS_SOURCES"))
}
