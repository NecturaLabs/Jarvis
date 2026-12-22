//! What every Rust program that Python starts has in common.

pub mod build;

/// What `--version` prints. Python reads it in `jarvis_host/hostprogram.py`, and uses a program from
/// its own checkout only when `sources` is what the checkout has now.
pub fn version_line(name: &str, version: &str, protocol: u32, sources: &str) -> String {
    format!("{name} {version} protocol {protocol} sources {sources}")
}

/// Has every panic say only where it was. Its message may hold part of a request, which never goes
/// to the log.
pub fn quiet_panics(name: &'static str) {
    std::panic::set_hook(Box::new(move |panic| match panic.location() {
        Some(place) => eprintln!("{name}: a request failed at {place}"),
        None => eprintln!("{name}: a request failed"),
    }));
}
