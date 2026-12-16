fn main() {
    println!(
        "cargo::rustc-env=JARVIS_DIST_TARGET={}",
        std::env::var("TARGET").unwrap()
    );
}
