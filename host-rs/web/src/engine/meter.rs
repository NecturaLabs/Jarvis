//! What the commands of one account take of this computer: its line to the web and its processor.
//!
//! What a command sends and fetches counts for the account's hour, as uploads and downloads do. An account
//! that is not the owner's also has a limit of new connections a minute and of processor time an hour. Those
//! two are kept here, for as long as the server runs.

use std::{
    collections::HashMap,
    fs,
    path::Path,
    sync::{
        Arc, Mutex, MutexGuard, PoisonError,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

use jarvis_contracts::{Json, LIMITS, TEXTS};
use jarvis_program::log::{Event, Level};
use tokio::{runtime::Handle, sync::Notify, task::JoinHandle};

const MOST: Json = LIMITS.at("command");
const CONNECTIONS: u32 = MOST.at("connections_a_minute").whole() as u32;
const PROCESSOR: Duration = Duration::from_secs(60 * MOST.at("processor_min_per_h").whole() as u64);
const SAID: Json = TEXTS.at("command");
const TOO_MANY: &str = SAID.at("connections").words();
const WORKED_OUT: &str = SAID.at("processor").words();
const UNCOUNTED: &str = SAID.at("uncounted").words();
const MINUTE: Duration = Duration::from_secs(60);
const HOUR: Duration = Duration::from_secs(3600);
/// How often the processor time of a sandbox is read.
const LOOKS: Duration = Duration::from_secs(2);

/// Where the traffic of accounts is kept (`usage.sqlite3`).
pub trait Books: Send + Sync {
    /// Counts what a command sent and fetched. The answer says why the account may move no more now.
    fn carried(&self, profile: &str, up: i64, down: i64) -> anyhow::Result<Option<String>>;
}

/// Those of all accounts.
pub struct Meters {
    books: Arc<dyn Books>,
    of: Mutex<HashMap<String, Arc<Meter>>>,
}

/// That of one account, for all its commands together.
pub struct Meter {
    books: Arc<dyn Books>,
    profile: String,
    /// Whether it has the limits of a minute and of an hour's work.
    is_limited: AtomicBool,
    now: Mutex<Now>,
    changed: Notify,
}

#[derive(Default)]
struct Now {
    /// Why nothing more may be sent or fetched.
    traffic: Option<String>,
    minute: Window<u32>,
    hour: Window<Duration>,
}

/// What was used since the first use that was not longer ago than the window is long.
#[derive(Default)]
struct Window<T> {
    began: Option<Instant>,
    used: T,
}

impl<T: Default> Window<T> {
    fn at(&mut self, now: Instant, length: Duration) -> &mut T {
        if self.began.is_none_or(|began| now >= began + length) {
            (self.began, self.used) = (Some(now), T::default());
        }
        &mut self.used
    }
}

fn held<T>(what: &Mutex<T>) -> MutexGuard<'_, T> {
    what.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Meters {
    pub fn new(books: Arc<dyn Books>) -> Self {
        Self {
            books,
            of: Mutex::default(),
        }
    }

    pub fn of(&self, profile: &str, is_owner: bool) -> Arc<Meter> {
        let mut kept = held(&self.of);
        let meter = kept.entry(profile.to_owned()).or_insert_with(|| {
            Arc::new(Meter {
                books: self.books.clone(),
                profile: profile.to_owned(),
                is_limited: AtomicBool::new(true),
                now: Mutex::default(),
                changed: Notify::new(),
            })
        });
        meter.is_limited.store(!is_owner, Ordering::Relaxed);
        meter.clone()
    }
}

impl Meter {
    fn is_limited(&self) -> bool {
        self.is_limited.load(Ordering::Relaxed)
    }

    /// Why no command of the account may work now.
    pub fn is_worked_out(&self) -> Option<String> {
        let mut now = held(&self.now);
        let (at, is_limited) = (Instant::now(), self.is_limited());
        let used = *now.hour.at(at, HOUR);
        let left = now
            .hour
            .began
            .map(|began| (began + HOUR).saturating_duration_since(at));
        (is_limited && used >= PROCESSOR).then(|| {
            let minutes = left.unwrap_or_default().as_secs().div_ceil(60).max(1);
            WORKED_OUT.replace("{minutes}", &minutes.to_string())
        })
    }

    /// Returns once no command of the account may work any more, with why.
    pub async fn works_out(&self) -> String {
        loop {
            let changed = self.changed.notified();
            if let Some(why) = self.is_worked_out() {
                return why;
            }
            changed.await;
        }
    }

    /// Counts processor time.
    pub fn worked(&self, time: Duration) {
        *held(&self.now).hour.at(Instant::now(), HOUR) += time;
        self.changed.notify_waiters();
    }

    /// Asks the books anew: the hour may be over, or was used up elsewhere.
    pub async fn opens(self: &Arc<Self>) {
        let meter = self.clone();
        let _ = tokio::task::spawn_blocking(move || meter.counts(0, 0)).await;
    }

    fn counts(&self, up: i64, down: i64) {
        let said = self.books.carried(&self.profile, up, down);
        let why = said.unwrap_or_else(|error| {
            let words = "What a command sent and fetched was not counted";
            Event::new(Level::Error, "web.uncounted", words)
                .code("account", &self.profile)
                .error(format_args!("{:?}", error.root_cause().to_string().len()))
                .write();
            Some(UNCOUNTED.to_owned())
        });
        held(&self.now).traffic = why;
    }
}

/// The same for the way out of one command.
pub struct Line {
    meter: Arc<Meter>,
    /// Why something was refused last.
    refused: Mutex<Option<String>>,
}

impl Line {
    pub fn new(meter: Arc<Meter>) -> Self {
        Self {
            meter,
            refused: Mutex::default(),
        }
    }

    /// Why something of the command was refused, if it was.
    pub fn refused(&self) -> Option<String> {
        held(&self.refused).clone()
    }

    fn refuses(&self, why: Option<String>) -> Option<String> {
        if why.is_some() {
            held(&self.refused).clone_from(&why);
        }
        why
    }
}

impl jarvis_tools_web::proxy::Meter for Line {
    fn connects(&self) -> Option<String> {
        let mut now = held(&self.meter.now);
        let count = now.minute.at(Instant::now(), MINUTE);
        let is_full = self.meter.is_limited() && *count >= CONNECTIONS;
        *count = count.saturating_add(u32::from(!is_full));
        let why = is_full.then(|| TOO_MANY.to_owned()).or(now.traffic.clone());
        drop(now);
        self.refuses(why)
    }

    fn moved(&self, up: i64, down: i64) {
        let meter = self.meter.clone();
        // Written to the disk beside what goes on. Without a runtime nothing does.
        match Handle::try_current() {
            Ok(runtime) => drop(runtime.spawn_blocking(move || meter.counts(up, down))),
            Err(_) => meter.counts(up, down),
        }
    }

    fn over(&self) -> Option<String> {
        let why = held(&self.meter.now).traffic.clone();
        self.refuses(why)
    }
}

/// Reads how long the programs of a sandbox have worked, from the group of its first one. None where it has
/// no group of its own, as in a test.
pub fn worked(pid: u32) -> Option<Duration> {
    let groups = fs::read_to_string(format!("/proc/{pid}/cgroup")).ok()?;
    let group = groups.lines().find_map(|line| line.strip_prefix("0::/"))?;
    let name = Path::new(group).file_name()?.to_str()?;
    if !name.starts_with("run-") || !name.ends_with(".scope") {
        return None;
    }
    used(&fs::read_to_string(Path::new("/sys/fs/cgroup").join(group).join("cpu.stat")).ok()?)
}

fn used(stat: &str) -> Option<Duration> {
    let micros = stat
        .lines()
        .find_map(|line| line.strip_prefix("usage_usec "))?;
    Some(Duration::from_micros(micros.trim().parse().ok()?))
}

/// Counts the processor time of one sandbox until this is dropped, which is to be before that ends.
pub struct Clock {
    looks: Arc<Looks>,
    task: JoinHandle<()>,
}

struct Looks {
    meter: Arc<Meter>,
    read: Box<dyn Fn() -> Option<Duration> + Send + Sync>,
    counted: Mutex<Duration>,
}

impl Looks {
    fn look(&self) {
        let Some(worked) = (self.read)() else {
            return;
        };
        let mut counted = held(&self.counted);
        let new = worked.saturating_sub(*counted);
        *counted += new;
        drop(counted);
        self.meter.worked(new);
    }
}

impl Clock {
    pub fn new(meter: Arc<Meter>, pid: u32) -> Self {
        Self::reading(meter, Box::new(move || worked(pid)))
    }

    fn reading(meter: Arc<Meter>, read: Box<dyn Fn() -> Option<Duration> + Send + Sync>) -> Self {
        let looks = Arc::new(Looks {
            meter,
            read,
            counted: Mutex::default(),
        });
        let looking = looks.clone();
        let task = tokio::spawn(async move {
            loop {
                tokio::time::sleep(LOOKS).await;
                looking.look();
            }
        });
        Self { looks, task }
    }
}

impl Drop for Clock {
    fn drop(&mut self) {
        self.task.abort();
        self.looks.look();
    }
}

#[cfg(test)]
pub mod tests {
    use jarvis_tools_web::proxy::Meter as _;

    use super::*;

    /// Books that allow so many bytes both ways in all.
    pub struct Allows(pub i64, pub Mutex<(i64, i64)>);

    impl Books for Allows {
        fn carried(&self, _profile: &str, up: i64, down: i64) -> anyhow::Result<Option<String>> {
            let mut all = held(&self.1);
            *all = (all.0 + up, all.1 + down);
            Ok((all.0 + all.1 >= self.0).then(|| "No more this hour.".to_owned()))
        }
    }

    /// Those of an account that is not the owner's.
    pub fn meters(most: i64) -> (Arc<Allows>, Meters) {
        let books = Arc::new(Allows(most, Mutex::default()));
        (books.clone(), Meters::new(books))
    }

    #[test]
    fn connections_count_for_a_minute_and_for_all_commands_but_the_owners() {
        let (_, meters) = meters(1);
        let lines = [0; 2].map(|_| Line::new(meters.of("a", false)));
        let began = (0..=CONNECTIONS).map(|n| lines[n as usize % 2].connects());
        let told: Vec<_> = began.collect();
        assert!(told[..CONNECTIONS as usize].iter().all(Option::is_none));
        assert_eq!(told[CONNECTIONS as usize].as_deref(), Some(TOO_MANY));
        let refused = lines.each_ref().map(Line::refused);
        assert_eq!(refused.iter().flatten().collect::<Vec<_>>(), [TOO_MANY]);
        assert_eq!(Line::new(meters.of("b", false)).connects(), None);
        held(&lines[0].meter.now).minute.began = Instant::now().checked_sub(MINUTE);
        assert_eq!(lines[0].connects(), None);

        let owner = Line::new(meters.of("a", true));
        assert!((0..CONNECTIONS * 2).all(|_| owner.connects().is_none()));
    }

    #[tokio::test]
    async fn processor_time_counts_for_an_hour_and_ends_what_waits_for_it() {
        let (_, meters) = meters(1);
        let meter = meters.of("a", false);
        let waits = tokio::spawn({
            let meter = meter.clone();
            async move { meter.works_out().await }
        });
        tokio::task::yield_now().await;
        let read = Arc::new(Mutex::new(Duration::from_secs(1)));
        let clock = Clock::reading(meter.clone(), {
            let read = read.clone();
            Box::new(move || Some(*held(&read)))
        });
        clock.looks.look();
        assert_eq!(meter.is_worked_out(), None);
        *held(&read) = PROCESSOR;
        drop(clock); // The end counts what came since the last look, once.
        let why = waits.await.unwrap();
        assert_eq!(why, WORKED_OUT.replace("{minutes}", "60"));
        assert_eq!(meter.is_worked_out(), Some(why));
        assert_eq!(held(&meter.now).hour.used, PROCESSOR);
        assert_eq!(meters.of("a", true).is_worked_out(), None);
        assert!(meters.of("a", false).is_worked_out().is_some());
        held(&meter.now).hour.began = Instant::now().checked_sub(HOUR);
        assert_eq!(meter.is_worked_out(), None);
    }

    #[tokio::test]
    async fn traffic_stops_at_the_limit_of_the_account_and_goes_on_in_its_next_hour() {
        struct Fails;
        impl Books for Fails {
            fn carried(&self, _: &str, _: i64, _: i64) -> anyhow::Result<Option<String>> {
                anyhow::bail!("no disk")
            }
        }
        let (books, meters) = meters(30);
        let line = Line::new(meters.of("a", true));
        line.meter.opens().await;
        assert_eq!(line.over(), None);
        line.moved(20, 10);
        while line.over().is_none() {
            tokio::task::yield_now().await;
        }
        assert_eq!(*held(&books.1), (20, 10));
        assert_eq!(line.connects().as_deref(), Some("No more this hour."));
        *held(&books.1) = (0, 0);
        line.meter.opens().await;
        assert_eq!((line.over(), line.connects()), (None, None));

        // What cannot be counted is not moved.
        let line = Line::new(Meters::new(Arc::new(Fails)).of("a", true));
        line.meter.opens().await;
        assert_eq!(line.over().as_deref(), Some(UNCOUNTED));
    }

    #[test]
    fn the_work_of_a_group_is_read_only_from_one_of_its_own() {
        let stat = "usage_usec 2500000\nuser_usec 2000000\nsystem_usec 500000\n";
        assert_eq!(used(stat), Some(Duration::from_millis(2500)));
        assert_eq!(used("nothing"), None);
        assert_eq!(worked(0), None);
    }
}
