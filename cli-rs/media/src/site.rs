use crate::{
    Result, check,
    files::Snapshot,
    process::{self, Owned},
};
use serde_json::{Value, json};
use std::path::Path;
use std::process::Stdio;
use std::sync::atomic::AtomicBool;
use std::time::{Duration, Instant};

pub const DECLINED: &str = "Serving declined.";
const FAILED: &str = "Bun did not confirm the page. Check the folder and requested port.";

pub struct Site {
    _child: Owned,
    _snapshot: Snapshot,
}

pub fn serve(
    root: &Path,
    site: &mut Option<Site>,
    args: &Value,
    cancel: &AtomicBool,
    approve: &mut dyn FnMut(Value) -> String,
) -> Result<Value> {
    let bun = process::installed("bun", root).ok_or("Local Bun is unavailable.")?;
    launch(root, &bun, site, args, cancel, approve)
}

fn launch(
    root: &Path,
    bun: &Path,
    site: &mut Option<Site>,
    args: &Value,
    cancel: &AtomicBool,
    approve: &mut dyn FnMut(Value) -> String,
) -> Result<Value> {
    let port = match args.get("port") {
        None => 0,
        Some(n) => n
            .as_u64()
            .filter(|n| (1024..=65535).contains(n))
            .ok_or("Choose a port from 1024 to 65535.")? as u16,
    };
    let snapshot = Snapshot::new(root, args["path"].as_str().ok_or(FAILED)?, true, cancel)?;
    let output = snapshot.output.to_str().ok_or(FAILED)?;
    let label = if output.is_empty() { "." } else { output };
    let number = if port == 0 {
        "auto".to_owned()
    } else {
        port.to_string()
    };
    let text = format!("Serve {label:?} with Bun on 127.0.0.1 (port {number})?");
    check(cancel)?;
    let answer = approve(
        json!({"kind":"command","text":text,"mode":"serve_site","command":text,
        "path":label,"port":port,"build":snapshot.digest,"choices":["once","session","deny"]}),
    );
    check(cancel)?;
    if !matches!(answer.as_str(), "once" | "session") {
        return Err(DECLINED);
    }
    // The system temporary directory may itself use an alias (notably /var on macOS).
    let cwd = snapshot.dir.path().canonicalize().map_err(|_| FAILED)?;
    let mut child = Owned(
        process::private(bun, &cwd)
            .args([
                "--no-env-file",
                "--no-install",
                "-e",
                include_str!("site.js"),
            ])
            .env("PORT", port.to_string())
            .env("HOME", &cwd)
            .env("TMPDIR", &cwd)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .spawn()
            .map_err(|_| FAILED)?,
    );
    let deadline = Instant::now() + Duration::from_secs(8);
    let ready = cwd.join("ready");
    while Instant::now() < deadline && child.0.try_wait().map_err(|_| FAILED)?.is_none() {
        check(cancel)?;
        if let Ok(raw) = crate::files::read(&ready, 5)
            && let Ok(text) = std::str::from_utf8(&raw)
            && text.bytes().all(|b| b.is_ascii_digit())
            && let Ok(actual) = text.parse::<u16>()
            && actual != 0
            && (port == 0 || port == actual)
        {
            check(cancel)?;
            *site = Some(Site {
                _child: child,
                _snapshot: snapshot,
            });
            return Ok(
                json!({"ok":true,"reason":"ok","port":actual,"dispatched":true,
                    "text":format!("Bun checked http://127.0.0.1:{actual}/ against index.html. Share that URL exactly. The site stays up until this chat closes.")}),
            );
        }
        std::thread::sleep(Duration::from_millis(25));
    }
    Err(FAILED)
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use crate::tests::{ACTIVE, program, project};
    use std::sync::atomic::Ordering;

    #[test]
    fn site_requires_approval_and_replaces_only_after_checked_readiness() {
        let tmp = project();
        let root = tmp.path().canonicalize().unwrap();
        let fake = program(
            &root,
            "fake",
            r#"
            test "$1" = --no-env-file
            test "$2" = --no-install
            test "$3" = -e
            test "$HOME" = "$TMPDIR"
            test -z "${USER-}" && test -z "${DISPLAY-}" || exit 1
            test "$(/bin/cat build/index.html)" = '<h1>Demo</h1>'
            printf '%s' "$PORT" >ready
            read -r hold
        "#,
        );
        let failed = program(&root, "failed", "echo 4321 >ready; exit 1");
        let mut site = None;
        let args = json!({"path":"dist/index.html","port":4320});
        let denied = launch(&root, &fake, &mut site, &args, &ACTIVE, &mut |q| {
            assert_eq!(q["kind"], "command");
            assert!(q["text"].as_str().unwrap().contains("4320"));
            "deny".to_owned()
        });
        assert_eq!(denied, Err(DECLINED));
        assert!(site.is_none());
        let approve = &mut |_: Value| "once".to_owned();
        let ok = launch(&root, &fake, &mut site, &args, &ACTIVE, approve).unwrap();
        assert!(
            ok["text"]
                .as_str()
                .unwrap()
                .contains("http://127.0.0.1:4320/")
        );
        let first = site.as_ref().unwrap()._snapshot.dir.path().to_owned();
        assert!(launch(&root, &failed, &mut site, &args, &ACTIVE, approve).is_err());
        assert!(first.exists());
        let cancel = AtomicBool::new(false);
        let stopped = launch(&root, &fake, &mut site, &args, &cancel, &mut |_| {
            cancel.store(true, Ordering::Release);
            "once".to_owned()
        });
        assert_eq!(stopped, Err(crate::CANCELLED));
        assert!(first.exists());
        launch(&root, &fake, &mut site, &args, &ACTIVE, approve).unwrap();
        assert!(!first.exists());
        let second = site.as_ref().unwrap()._snapshot.dir.path().to_owned();
        drop(site);
        assert!(!second.exists());
    }
}
