//! One owner per isolated process, through foreground wait, handoff and teardown.
use super::*;
use jarvis_local::isolated::{Check, Supervisor};
use std::{process::Child, sync::atomic::AtomicU8, time::Duration};

const FOREGROUND: u8 = 0;
const BACKGROUND: u8 = 1;
const FINISHED: u8 = 2;
const MAX_JOBS: usize = 4;

struct Job {
    id: String,
    phase: Arc<AtomicU8>,
    cancel: Arc<AtomicBool>,
    thread: thread::JoinHandle<()>,
}
struct Report {
    session: String,
    check: Check,
    active: Arc<dyn Fn() -> bool + Send + Sync>,
    outcome: String,
    output: String,
}

#[derive(Default)]
struct State {
    jobs: Vec<Job>,
    reports: VecDeque<Report>,
}

#[derive(Clone, Default)]
pub(super) struct Jobs(Arc<Mutex<State>>);

impl Jobs {
    pub fn handoff(&self, tx: &Sender<Value>, session: &str) {
        let state = self.0.lock().unwrap();
        for j in &state.jobs {
            if j.phase
                .compare_exchange(FOREGROUND, BACKGROUND, Ordering::AcqRel, Ordering::Acquire)
                .is_ok()
            {
                let _ = tx.send(event(session, &j.id, "running"));
            }
        }
    }
    pub fn stop(&self, id: &str) {
        if let Some(job) = self
            .0
            .lock()
            .unwrap()
            .jobs
            .iter()
            .find(|j| j.id == id && j.phase.load(Ordering::Acquire) == BACKGROUND)
        {
            job.cancel.store(true, Ordering::Release);
        }
    }
    pub fn shutdown(&self) {
        let jobs = std::mem::take(&mut self.0.lock().unwrap().jobs);
        for job in &jobs {
            job.cancel.store(true, Ordering::Release);
        }
        for job in jobs {
            let _ = job.thread.join();
        }
        self.0.lock().unwrap().reports.clear();
    }
    pub fn reports(&self, session: &str) -> Vec<String> {
        let reports = std::mem::take(&mut self.0.lock().unwrap().reports);
        reports
            .into_iter()
            .filter(|r| r.session == session && (r.active)() && r.check.authorized())
            .map(|r| {
                let verdict = if r.check.unchanged() {
                    r.outcome.as_str()
                } else {
                    "unverified: project changed"
                };
                format!(
                    "Isolated unittest discovery ({verdict}). Direct exit only.\n{}",
                    r.output
                )
            })
            .collect()
    }
}

fn event(session: &str, id: &str, state: &str) -> Value {
    json!({"type":"job","session_id":session,"id":id,"name":"Python unit tests","state":state})
}

struct Owned(Child);
impl Drop for Owned {
    fn drop(&mut self) {
        if self.0.try_wait().ok().flatten().is_none() {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }
}

#[derive(Clone)]
struct Runner {
    jobs: Jobs,
    session: String,
    active: Arc<dyn Fn() -> bool + Send + Sync>,
    tx: Sender<Value>,
}

impl Runner {
    fn finish(
        &self,
        id: &str,
        check: Check,
        mut result: Value,
        phase: &AtomicU8,
        started: Instant,
    ) -> Option<Value> {
        let state = match field(&result, "reason") {
            "cancelled" => "cancelled",
            "timeout" => "timeout",
            _ if !(self.active)() || !check.authorized() => "cancelled",
            _ if !check.unchanged() => "unverified",
            _ if result["exit_code"] == 0 => "completed",
            _ => "failed",
        };
        if matches!(state, "unverified" | "cancelled") {
            result["ok"] = json!(false);
            result["reason"] = json!(state);
            result["category"] = json!(state);
            result["note"] = json!("The project or session changed. This result is unverified.");
        }
        result["attempt"] = json!(id);
        let mut registry = self.jobs.0.lock().unwrap();
        if phase.fetch_or(FINISHED, Ordering::AcqRel) == FOREGROUND {
            return Some(result);
        }
        let receipt = json!({"event":"tool_outcome","version":1,"attempt":id,"op":"run_command","mode":"check",
            "environment":"local","phase":"run","started":true,"certain":true,"source":"shell","authorization":"allowed",
            "outcome":if state=="completed" {"ok"}else{state},"reason":state,"exit_code":result["exit_code"],
            "elapsed_ms":started.elapsed().as_millis(),"truncated":result["truncated"],"changes":0,"revision":check.revision});
        let recorded = check.record(&receipt).is_ok();
        let state = if recorded { state } else { "unverified" };
        if state != "cancelled" && (self.active)() {
            registry.reports.push_back(Report {
                session: self.session.clone(),
                check,
                active: self.active.clone(),
                outcome: state.to_owned(),
                output: storage::redacted(field(&result, "text"))
                    .chars()
                    .take(4096)
                    .collect(),
            });
        }
        let _ = self.tx.send(event(&self.session, id, state));
        None
    }
}

impl Supervisor for Runner {
    fn run(&self, mut check: Check, caller: &AtomicBool) -> Option<Value> {
        let started = Instant::now();
        let snapshot = tempfile::tempdir_in(&check.scratch).ok()?;
        let mut cmd = check.prepare(snapshot.path(), caller)?;
        let mut state = self.jobs.0.lock().unwrap();
        state.jobs.retain(|j| !j.thread.is_finished());
        if state.jobs.len() >= MAX_JOBS
            || !check.authorized()
            || !(self.active)()
            || caller.load(Ordering::Acquire)
            || Instant::now() >= check.deadline
        {
            return Some(
                json!({"ok":false,"reason":"unavailable","category":"blocked","dispatched":false,"text":"Isolated check not started."}),
            );
        }
        let id = jarvis_engine::conversation::id();
        let (send, wait) = mpsc::channel();
        let phase = Arc::new(AtomicU8::new(FOREGROUND));
        let cancel = Arc::new(AtomicBool::new(false));
        let owner = self.clone();
        let job_id = id.clone();
        let job_phase = phase.clone();
        let stop = cancel.clone();
        // Bubblewrap binds parent death to the spawning thread. That thread
        // must own the check until exit, even when the original turn returns.
        let (started_tx, started_rx) = mpsc::sync_channel(0);
        let supervise = move || {
            if !(owner.active)() || !check.authorized() || Instant::now() >= check.deadline {
                return;
            }
            let Ok(process) = cmd.spawn() else {
                return;
            };
            let mut child = Owned(process);
            if started_tx.send(()).is_err() {
                return;
            }
            let result = check
                .monitor(&mut child.0, &stop, || (owner.active)())
                .unwrap_or_else(|_| {
                    json!({
                        "ok": false, "category": "failed", "reason": "output_failed",
                        "dispatched": true, "text": "Output unavailable."
                    })
                });
            drop(child);
            drop(snapshot);
            if let Some(result) = owner.finish(&job_id, check, result, &job_phase, started) {
                let _ = send.send(result);
            }
        };
        let worker = thread::Builder::new()
            .name("jarvis-check".into())
            .spawn(supervise);
        let not_started = || {
            json!({
                "ok":false, "category":"failed", "reason":"launch_failed", "attempt":id,
                "dispatched":false, "text":"Isolated check did not start."
            })
        };
        let Ok(worker) = worker else {
            return Some(not_started());
        };
        if started_rx.recv().is_err() {
            let _ = worker.join();
            return Some(not_started());
        }
        state.jobs.push(Job {
            id: id.clone(),
            phase: phase.clone(),
            cancel: cancel.clone(),
            thread: worker,
        });
        let _ = self.tx.send(
            json!({"type":"progress","phase":"tool","name":"run_command","transferable":true}),
        );
        drop(state);
        loop {
            if phase.load(Ordering::Acquire) & BACKGROUND != 0 {
                return Some(
                    json!({"ok":false,"background":true,"category":"running","reason":"background","origin":"shell","attempt":id,"dispatched":true,"text":"Isolated check running in the background."}),
                );
            }
            if caller.load(Ordering::Acquire) {
                cancel.store(true, Ordering::Release);
            }
            match wait.recv_timeout(Duration::from_millis(10)) {
                Ok(result) => return Some(result),
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    if phase.load(Ordering::Acquire) & BACKGROUND != 0 {
                        continue;
                    }
                    return Some(json!({
                        "ok":false, "category":"failed", "reason":"output_failed", "attempt":id,
                        "dispatched":true, "text":"Isolated check supervision ended."
                    }));
                }
                Err(mpsc::RecvTimeoutError::Timeout) => {}
            }
        }
    }
}

pub(super) fn install(ui: &Terminal, rt: &mut Runtime) {
    if rt
        .host
        .p
        .setting("client", "background_checks")
        .and_then(|v| v.as_bool())
        == Some(false)
    {
        return;
    }
    let jobs = ui.live.lock().unwrap().jobs.clone();
    rt.host.local.supervisor = Some(Arc::new(Runner {
        jobs,
        session: rt.host.session.conv.sid.clone(),
        active: rt.host.session.job_guard(rt.host.p.clone()),
        tx: ui.tx.clone(),
    }));
}
