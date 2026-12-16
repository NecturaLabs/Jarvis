//! Offline installer test client. Never include this in a release.
fn main() {
    if jarvis_distribution::handle_probe(env!("CARGO_PKG_VERSION")) {
        return;
    }
    match std::env::args().nth(1).as_deref() {
        Some("--version") => println!("fixture {}", env!("CARGO_PKG_VERSION")),
        Some("--exit") => std::process::exit(17),
        _ => std::process::exit(2),
    }
}
