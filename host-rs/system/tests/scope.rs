//! Programs run by `Systemd`. Most tests need no service manager: a program without a scope runs,
//! is read and is killed the same way, and only `ended` cannot be seen. The ignored ones make real
//! scopes: `cargo test -p jarvis-system -- --ignored`.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    env,
    ffi::OsString,
    fs::{self, File},
    io::ErrorKind,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::{Duration, Instant},
};

use jarvis_system::{
    scope::{Job, Live, Ran, Runner as _, SYSTEMD_RUN, Stop, Systemd, Trouble, end},
    until::Until,
};

fn job(script: &str) -> Job {
    Job {
        command: ["/bin/sh", "-c", script].map(OsString::from).to_vec(),
        unit: format!("jarvis-test-none-{}", std::process::id()),
        limit: Duration::from_secs(20),
        until: None,
        keep: 1000,
        input: None,
        given: Vec::new(),
        live: Live::default(),
        holds: Box::new(()),
    }
}

async fn run(job: Job) -> Result<Ran, Trouble> {
    Systemd.run(job, Stop::default()).await
}

/// Says when it is let go.
struct Held(Arc<AtomicBool>);

impl Drop for Held {
    fn drop(&mut self) {
        self.0.store(true, Ordering::Release);
    }
}

#[tokio::test]
async fn what_a_program_says_is_kept_in_its_order() {
    let ran = run(job("echo one; echo two >&2; echo three; exit 3"))
        .await
        .unwrap();

    assert_eq!(ran.status, Some(3));
    assert_eq!(ran.output, "one\ntwo\nthree\n");
}

#[tokio::test]
async fn a_program_that_says_much_goes_on_and_its_start_is_kept() {
    let ran = run(job(
        "echo start; head -c 3000000 /dev/zero | tr '\\0' x; exit 4",
    ))
    .await
    .unwrap();

    assert_eq!(ran.status, Some(4));
    assert_eq!(ran.output.len(), 1000);
    assert!(ran.output.starts_with("start\nxxx"));
}

/// Who asked for it has said by then that it may have run.
#[tokio::test]
async fn a_program_that_comes_too_late_is_not_started() {
    let mut late = job("exit 3");
    late.until = Some(Until::default());
    let ran = run(late).await;
    assert!(
        matches!(ran, Err(Trouble::NotStarted(ErrorKind::TimedOut))),
        "{ran:?}"
    );

    let mut early = job("exit 3");
    early.until = Some(Until::after(Duration::from_secs_f64(60.0)));
    assert_eq!(run(early).await.unwrap().status, Some(3));
}

const PID: &str = "JARVIS_SCOPE_TEST_PID";

#[tokio::test]
#[ignore = "the program that the next test ends"]
async fn a_program_runs_until_this_one_is_ended() {
    if let Ok(file) = env::var(PID) {
        let _ = run(job(&format!(
            "echo $$ > {file}.new; mv {file}.new {file}; exec sleep 20"
        )))
        .await;
    }
}

/// Before it has a scope of its own, nobody else could end it.
#[test]
fn a_program_ends_with_the_one_that_started_it() {
    let file = env::temp_dir().join(format!("jarvis-scope-pid-{}", std::process::id()));
    let mut other = Command::new(env::current_exe().unwrap())
        .args([
            "--exact",
            "a_program_runs_until_this_one_is_ended",
            "--ignored",
        ])
        .env(PID, &file)
        .stdout(Stdio::null())
        .spawn()
        .unwrap();
    assert!(comes(|| file.exists()));
    let pid = fs::read_to_string(&file).unwrap();
    fs::remove_file(&file).unwrap();
    let program = Path::new("/proc").join(pid.trim());
    assert!(program.exists());
    other.kill().unwrap();
    other.wait().unwrap();
    assert!(comes(|| !program.exists()));
}

fn comes(what: impl Fn() -> bool) -> bool {
    let until = Instant::now() + Duration::from_secs(10);
    while !what() {
        if Instant::now() > until {
            return false;
        }
        thread::sleep(Duration::from_millis(10));
    }
    true
}

#[tokio::test]
async fn a_program_has_no_input_but_the_file_it_is_given() {
    assert_eq!(run(job("cat")).await.unwrap().output, "");

    let file = std::env::temp_dir().join(format!("jarvis-scope-input-{}", std::process::id()));
    fs::write(&file, "words").unwrap();
    let mut job = job("cat");
    job.input = Some(File::open(&file).unwrap());
    fs::remove_file(&file).unwrap();

    assert_eq!(run(job).await.unwrap().output, "words");
}

#[tokio::test]
async fn a_program_is_told_little_of_this_one() {
    let said = run(job("env")).await.unwrap().output;
    let mut names: Vec<&str> = said
        .lines()
        .filter_map(|line| Some(line.split_once('=')?.0))
        .filter(|name| !["PWD", "SHLVL", "_", "OLDPWD"].contains(name))
        .collect();
    names.sort_unstable();

    for name in &names {
        assert!(
            ["DBUS_SESSION_BUS_ADDRESS", "PATH", "XDG_RUNTIME_DIR"].contains(name),
            "{name}"
        );
    }
    assert!(names.contains(&"PATH"));
}

#[tokio::test]
async fn a_program_is_ended_when_its_time_is_over_and_when_it_is_stopped() {
    let began = Instant::now();
    let mut late = job("echo here; exec sleep 60");
    late.limit = Duration::from_millis(500);
    let ran = run(late).await.unwrap();
    assert_eq!((ran.status, &*ran.output), (None, "here\n"));

    let (stop, let_go) = (Stop::default(), Arc::new(AtomicBool::new(false)));
    let mut stopped = job("exec sleep 60");
    stopped.holds = Box::new(Held(let_go.clone()));
    let running = Systemd.run(stopped, stop.clone());
    stop.set();
    assert!(matches!(
        running.await,
        Err(Trouble::Stopped { ended: true })
    ));
    assert!(let_go.load(Ordering::Acquire));
    // Asking a service manager that is not there takes its time.
    assert!(began.elapsed() < Duration::from_secs(50));
}

#[tokio::test]
async fn a_program_that_nobody_waits_for_keeps_what_it_holds_until_it_ends() {
    let let_go = Arc::new(AtomicBool::new(false));
    let mut left = job("exec sleep 1");
    left.holds = Box::new(Held(let_go.clone()));
    drop(Systemd.run(left, Stop::default()));

    std::thread::sleep(Duration::from_millis(300));
    assert!(!let_go.load(Ordering::Acquire));
    let began = Instant::now();
    while !let_go.load(Ordering::Acquire) && began.elapsed() < Duration::from_secs(30) {
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(let_go.load(Ordering::Acquire));
}

#[tokio::test]
async fn a_program_that_is_not_there_never_started() {
    let mut missing = job("");
    missing.command = vec!["/nonexistent/program".into()];
    assert!(matches!(run(missing).await, Err(Trouble::NotStarted(_))));

    let mut empty = job("");
    empty.command.clear();
    assert!(matches!(run(empty).await, Err(Trouble::NotStarted(_))));
}

/// A job in a scope of its own, and a file that its background program would write later.
fn scoped(name: &str, script: &str) -> (Job, PathBuf) {
    let mark = std::env::temp_dir().join(format!("jarvis-scope-{name}-{}", std::process::id()));
    let _ = fs::remove_file(&mark);
    let mut job = job("");
    job.unit = format!("jarvis-test-{name}-{}", std::process::id());
    let script = script.replace("MARK", &mark.display().to_string());
    job.command = [
        SYSTEMD_RUN,
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        &format!("--unit={}", job.unit),
        "--",
        "/bin/sh",
        "-c",
        &script,
    ]
    .map(OsString::from)
    .to_vec();
    (job, mark)
}

#[tokio::test]
#[ignore = "needs the user's service manager"]
async fn nothing_that_a_program_started_outlives_it() {
    // It leaves its session and closes its output, as a daemon does.
    let later = "setsid sh -c 'sleep 2; touch MARK' >/dev/null 2>&1 </dev/null &";
    let (ends, first) = scoped("ends", &format!("{later} echo done"));
    let (mut late, second) = scoped("late", &format!("{later} exec sleep 60"));
    late.limit = Duration::from_secs(1);

    let ran = run(ends).await.unwrap();
    assert_eq!(
        (ran.status, &*ran.output, ran.ended),
        (Some(0), "done\n", true)
    );
    let ran = run(late).await.unwrap();
    assert_eq!((ran.status, ran.ended), (None, true));

    std::thread::sleep(Duration::from_millis(2500));
    assert!(!first.exists() && !second.exists());
}

#[tokio::test]
#[ignore = "needs the user's service manager"]
async fn a_scope_that_is_not_there_has_ended() {
    assert!(end("jarvis-test-never"));
}
