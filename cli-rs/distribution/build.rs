fn main() {
    for key in ["JARVIS_WEB_RELEASE_ORIGIN", "JARVIS_BUILD_NUMBER"] {
        println!("cargo::rerun-if-env-changed={key}");
    }
    let site = std::env::var("JARVIS_WEB_RELEASE_ORIGIN").unwrap_or_default();
    let number = std::env::var("JARVIS_BUILD_NUMBER").unwrap_or_default();
    let target = std::env::var("TARGET").unwrap();
    println!("cargo::rustc-env=JARVIS_WEB_ID=JARVIS-WEB:{number}:{target}:{site};");
    println!(
        "cargo::rustc-env=JARVIS_DIST_TARGET={}",
        std::env::var("TARGET").unwrap()
    );
}
