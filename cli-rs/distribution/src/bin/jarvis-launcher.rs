fn main() {
    match jarvis_distribution::launch() {
        Ok(code) => std::process::exit(code),
        Err(error) => {
            eprintln!("jarvis-rs: {error:#}");
            std::process::exit(1);
        }
    }
}
