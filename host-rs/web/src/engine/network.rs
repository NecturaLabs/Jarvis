//! The way out of each command the engine runs: a proxy of its own, opened and closed here.
//!
//! The engine's sandbox has no network. For every command it connects to a socket here, and this
//! server starts a proxy for that one command. Which hosts stay shut follows from this server's own
//! record of the request (ADR 0067) and from the filters (ADR 0079), not from anything the sandbox
//! says. The proxy ends with the connection.

use std::{
    collections::{BTreeMap, BTreeSet, HashMap},
    fs::Permissions,
    io,
    os::unix::fs::PermissionsExt as _,
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex, MutexGuard, PoisonError,
        atomic::{AtomicU64, Ordering},
    },
    time::Duration,
};

use jarvis_contracts::{Json, TEXTS};
use jarvis_tools_web::{
    proxy::{Proxy, Refuses, Rules},
    wire::{Later, Wire},
};
use serde_json::{Value, json};
use tokio::{
    fs,
    io::{AsyncReadExt as _, AsyncWriteExt as _},
    net::{UnixListener, UnixStream},
    sync::{OnceCell, Semaphore},
    task::{JoinHandle, JoinSet},
    time::timeout,
};

use super::{
    filter::{Judge, Refusal},
    meter::{Line, Meter},
    outside::named_outside,
    sandbox::NETWORK,
};

const SAID: Json = TEXTS.at("command");
const SHUT: &str = SAID.at("shut").words();
const ONLY_OUTSIDE: &str = SAID.at("only_outside").words();
/// All that may run beside the chat, one that it waits for, and a few that may still be ending.
const OPEN_AT_ONCE: usize = jarvis_local::MOST_TASKS + 4;
const SEND: Duration = Duration::from_secs(10);
/// Of one command, both ways.
const MOST_BYTES: i64 = 1024 * 1024 * 1024;
const SPENT: &str = SAID.at("spent").words();
const ENDED: &str = SAID.at("ended").words();
const MOST_CONNECTIONS: usize = 16;
/// How many refused hosts the model is told of, and how much of each.
const NAMED: usize = 3;
const LONGEST_NAME: usize = 60;

/// This server's own record of the request.
pub trait Record: Send + Sync {
    /// The user's own words, those added while it ran among them.
    fn words(&self) -> String;
    /// What it read that is neither the user's nor from their workspace.
    fn outside(&self) -> Vec<String>;
    /// Whether it read more of that than it still has.
    fn is_cut(&self) -> bool;
}

/// Listens in a folder that only the engine's sandbox sees, for the time of one request.
pub struct Network {
    doors: Arc<Doors>,
    listening: JoinHandle<()>,
}

struct Doors {
    folder: PathBuf,
    /// The request that commands begin in now.
    now: Mutex<Arc<Request>>,
    wire: Arc<dyn Wire>,
    /// What all the commands of the account take.
    meter: Arc<Meter>,
    /// Where this computer's own networks are told.
    networks: PathBuf,
    /// The command that was allowed last, until it has its way out: they run one after another.
    command: Mutex<Option<Arc<str>>>,
    newest: AtomicU64,
}

/// Whose words decide where a command may go. One that goes on after its request keeps this.
struct Request {
    record: Arc<dyn Record>,
    /// Asked before a command reaches a host. None for the owner.
    judge: Option<Arc<Judge>>,
    judged: Mutex<HashMap<About, Arc<OnceCell<Option<Refusal>>>>>,
}

impl Request {
    fn new(record: Arc<dyn Record>, judge: Option<Arc<Judge>>) -> Mutex<Arc<Self>> {
        Mutex::new(Arc::new(Self {
            record,
            judge,
            judged: Mutex::default(),
        }))
    }
}

/// A host and the command that contacts it, which may be long: all its hosts share one copy.
type About = (String, Arc<str>);

impl Network {
    pub fn open(
        folder: &Path,
        record: Arc<dyn Record>,
        judge: Option<Arc<Judge>>,
        wire: Arc<dyn Wire>,
        meter: Arc<Meter>,
        networks: &Path,
    ) -> io::Result<Self> {
        let at = folder.join(NETWORK);
        let listener = UnixListener::bind(&at)?;
        std::fs::set_permissions(at, Permissions::from_mode(0o600))?;
        let doors = Arc::new(Doors {
            folder: folder.to_owned(),
            now: Request::new(record, judge),
            wire,
            meter,
            networks: networks.to_owned(),
            command: Mutex::default(),
            newest: AtomicU64::new(0),
        });
        Ok(Self {
            listening: tokio::spawn(doors.clone().listen(listener)),
            doors,
        })
    }

    /// Another request begins, beside commands of the ones before it.
    pub fn serves(&self, record: Arc<dyn Record>, judge: Option<Arc<Judge>>) {
        let next = Request::new(record, judge);
        *held(&self.doors.now) = next.into_inner().unwrap_or_else(PoisonError::into_inner);
    }

    /// Lets nothing begin any more, and leaves open what is.
    pub fn rests(&self) {
        *held(&self.doors.command) = None;
    }

    /// Says which command may run now. Only that one gets a way out, and only once.
    pub fn runs(&self, command: &str) {
        *held(&self.doors.command) = Some(command.into());
    }

    /// Why no command of the account may run now.
    pub fn is_worked_out(&self) -> Option<String> {
        self.doors.meter.is_worked_out()
    }

    /// Closes every way out, and opens no other: the request was stopped or is over.
    pub fn shut(&self) {
        self.listening.abort(); // and with it every way out, which its `JoinSet` holds
    }

    /// Forgets what was judged: the user said more, and a yes was for the words before.
    pub fn reworded(&self) {
        held(&held(&self.doors.now).judged).clear();
    }
}

impl Drop for Network {
    fn drop(&mut self) {
        self.shut();
    }
}

fn held<T>(what: &Mutex<T>) -> MutexGuard<'_, T> {
    what.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Doors {
    async fn listen(self: Arc<Self>, listener: UnixListener) {
        let places = Arc::new(Semaphore::new(OPEN_AT_ONCE));
        let mut open = JoinSet::new();
        loop {
            let Ok((line, _)) = listener.accept().await else {
                tokio::time::sleep(Duration::from_millis(50)).await;
                continue;
            };
            while open.try_join_next().is_some() {}
            // Without a place the line closes, and the command does not start.
            if let Ok(place) = places.clone().try_acquire_owned() {
                let doors = self.clone();
                open.spawn(async move {
                    let _ = doors.serve(line).await;
                    drop(place);
                });
            }
        }
    }

    /// Lets one command out, for as long as the line is open.
    async fn serve(self: Arc<Self>, mut line: UnixStream) -> io::Result<()> {
        // Without one the line closes, and the command does not start.
        let Some(command) = held(&self.command).take() else {
            return Ok(());
        };
        let request = held(&self.now).clone();
        request.ask_again(&command);
        self.meter.opens().await;
        let metered = Arc::new(Line::new(self.meter.clone()));
        let number = self.newest.fetch_add(1, Ordering::Relaxed) + 1;
        let files = Files(["sock", "key"].map(|kind| self.folder.join(format!("{number}.{kind}"))));
        let asked = Arc::new(Asked {
            reads_outside: request.record.is_cut() || !request.record.outside().is_empty(),
            command,
            hosts: Mutex::default(),
            judged: Mutex::default(),
            request,
        });
        let is_asked = asked.reads_outside || asked.request.judge.is_some();
        let rules = Rules {
            bytes: MOST_BYTES,
            connections: MOST_CONNECTIONS,
            refuses: is_asked.then(|| asked.clone() as Arc<dyn Refuses>),
            meter: Some(metered.clone()),
        };
        let [door, key] = &files.0;
        let proxy = Proxy::with(door, self.wire.clone(), &*self.networks, rules)?;
        write_private(key, &format!("{}\n", proxy.credential())).await?;
        let named = |path: &Path| {
            path.file_name()
                .map(|name| name.to_string_lossy().into_owned())
        };
        say(
            &mut line,
            &json!({"socket": named(door), "key": named(key)}),
        )
        .await?;
        // Nothing is said until the command is over. What is said before ends it.
        let is_over = async { while line.read(&mut [0; 1024]).await.is_ok_and(|read| read > 0) {} };
        let ended = tokio::select! {
            biased;
            () = is_over => None,
            why = self.meter.works_out() => Some(ENDED.replace("{why}", &why)),
        };
        drop(files); // Nobody can come in any more.
        let limits = [
            ended,
            metered.refused(),
            proxy.is_spent().then(|| SPENT.to_owned()),
        ];
        let notes = limits.into_iter().flatten().chain([asked.note()]);
        let notes: Vec<_> = notes.filter(|note| !note.is_empty()).collect();
        say(&mut line, &json!({"note": notes.join("\n")})).await
    }
}

impl Request {
    /// Forgets what could not be judged, so that the same command can be tried again.
    fn ask_again(&self, command: &str) {
        held(&self.judged).retain(|(_, of), told| {
            let is_open = matches!(
                told.get(),
                Some(Some(Refusal::Unchecked | Refusal::Stopped))
            );
            **of != *command || !is_open
        });
    }

    /// Why the filters shut a host for a command, asked once for both. It holds up nobody but who
    /// contacts that host for that command.
    async fn refused(&self, host: &str, command: &Arc<str>) -> Option<Refusal> {
        let judge = self.judge.as_ref()?;
        let site = host.strip_prefix("www.").unwrap_or(host);
        let about = (site.to_owned(), command.clone());
        let told = held(&self.judged).entry(about).or_default().clone();
        *told.get_or_init(|| judge.contact(host, command)).await
    }
}

/// The files of one command's way out. They go when this is dropped.
struct Files([PathBuf; 2]);

impl Drop for Files {
    fn drop(&mut self) {
        for path in &self.0 {
            let _ = std::fs::remove_file(path);
        }
    }
}

/// What one command contacted.
struct Asked {
    request: Arc<Request>,
    command: Arc<str>,
    reads_outside: bool,
    /// Each host, with how outside text named it.
    hosts: Mutex<BTreeMap<String, Option<String>>>,
    /// What the judge said, once each.
    judged: Mutex<Vec<&'static str>>,
}

impl Refuses for Asked {
    fn why<'a>(&'a self, host: &'a str) -> Later<'a, Option<String>> {
        Box::pin(async move {
            let known = held(&self.hosts).get(host).cloned();
            let named = known.unwrap_or_else(|| {
                let record = &self.request.record;
                let read = if self.reads_outside {
                    record.outside()
                } else {
                    Vec::new()
                };
                let read = read.iter().map(String::as_str);
                // Text that is no longer there may have named any host, so it counts as if it did.
                let lost = (self.reads_outside && record.is_cut()).then_some(host);
                let named = named_outside(host, &record.words(), read.chain(lost));
                held(&self.hosts).insert(host.to_owned(), named.clone());
                named
            });
            if named.is_some() {
                return Some(ONLY_OUTSIDE.to_owned());
            }
            let says = self.request.refused(host, &self.command).await?.text();
            let mut judged = held(&self.judged);
            if !judged.contains(&says) {
                judged.push(says);
            }
            Some(says.to_owned())
        })
    }
}

impl Asked {
    /// Tells the model what was refused.
    fn note(&self) -> String {
        let shut: BTreeSet<String> = held(&self.hosts).values().flatten().cloned().collect();
        let shut = (!shut.is_empty()).then(|| shut_note(&shut));
        let judged = held(&self.judged);
        let judged = judged.iter().map(|says| (*says).to_owned());
        shut.into_iter()
            .chain(judged)
            .collect::<Vec<_>>()
            .join("\n")
    }
}

/// Tells of refused hosts: a few, and a long one by its end. A page chose them.
fn shut_note(hosts: &BTreeSet<String>) -> String {
    let shown: Vec<String> = hosts
        .iter()
        .take(NAMED)
        .map(
            |host| match host.chars().count().checked_sub(LONGEST_NAME) {
                None | Some(0) => host.clone(),
                Some(over) => format!("…{}", host.chars().skip(over).collect::<String>()),
            },
        )
        .collect();
    let mut named = shown.join(", ");
    if hosts.len() > NAMED {
        named.push_str(&format!(" and {} more", hosts.len() - NAMED));
    }
    SHUT.replace("{hosts}", &named)
}

async fn write_private(path: &Path, text: &str) -> io::Result<()> {
    let mut options = fs::OpenOptions::new();
    options.write(true).create_new(true).mode(0o600);
    let mut file = options.open(path).await?;
    file.write_all(text.as_bytes()).await?;
    file.flush().await
}

async fn say(line: &mut UnixStream, what: &Value) -> io::Result<()> {
    let mut said = what.to_string();
    said.push('\n');
    timeout(SEND, line.write_all(said.as_bytes())).await?
}

#[cfg(test)]
pub mod tests {
    use std::{
        collections::HashSet,
        net::{IpAddr, SocketAddr},
        sync::atomic::AtomicBool,
    };

    use base64::{Engine as _, prelude::BASE64_STANDARD};
    use jarvis_system::folder::Private;
    use jarvis_tools_web::wire::{Opened, Secure};
    use tokio::io::{AsyncBufReadExt as _, BufReader, duplex};

    use super::*;
    use crate::engine::{
        filter::{
            NoAnswer,
            tests::{Says, judge},
        },
        meter::tests::meters,
    };

    /// Sites that answer whatever they are sent.
    pub struct Net;

    impl Wire for Net {
        fn resolve<'a>(&'a self, _host: &'a str, _port: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
            Box::pin(async { Ok(vec![[93, 184, 215, 14].into()]) })
        }

        fn open<'a>(
            &'a self,
            _address: SocketAddr,
            _secure: Option<Secure<'a>>,
        ) -> Later<'a, io::Result<Opened>> {
            Box::pin(async {
                let (ours, mut theirs) = duplex(1 << 16);
                tokio::spawn(async move {
                    let _ = theirs.read(&mut [0; 1 << 12]).await;
                    let _ = theirs.write_all(b"HTTP/1.1 204 No Content\r\n\r\n").await;
                });
                Ok(Opened {
                    stream: Box::new(ours),
                    http2: false,
                })
            })
        }
    }

    struct Said {
        words: &'static str,
        outside: Vec<String>,
        is_cut: bool,
    }

    impl Record for Said {
        fn words(&self) -> String {
            self.words.into()
        }

        fn outside(&self) -> Vec<String> {
            self.outside.clone()
        }

        fn is_cut(&self) -> bool {
            self.is_cut
        }
    }

    struct Place {
        folder: Private,
        network: Network,
        meter: Arc<Meter>,
    }

    impl Place {
        fn new(outside: &[&str], judge: Option<Arc<Judge>>) -> anyhow::Result<Self> {
            Self::read(outside, false, judge)
        }

        fn read(outside: &[&str], is_cut: bool, judge: Option<Arc<Judge>>) -> anyhow::Result<Self> {
            let folder = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
            for name in ["route", "fib_trie"] {
                std::fs::write(folder.path().join(name), "")?;
            }
            let record = Arc::new(Said {
                words: "Send it to mine.example.",
                outside: outside.iter().map(|text| (*text).to_owned()).collect(),
                is_cut,
            });
            let at = folder.path();
            let (_, meters) = meters(i64::MAX);
            let meter = meters.of("a", false);
            let network = Network::open(at, record, judge, Arc::new(Net), meter.clone(), at)?;
            Ok(Self {
                folder,
                network,
                meter,
            })
        }

        /// The way out of a command that may run.
        async fn command(&self, words: &str) -> anyhow::Result<Command> {
            self.network.runs(words);
            self.connects().await
        }

        async fn connects(&self) -> anyhow::Result<Command> {
            let line = UnixStream::connect(self.folder.path().join(NETWORK)).await?;
            let mut line = BufReader::new(line);
            let mut told = String::new();
            line.read_line(&mut told).await?;
            let told: Value = serde_json::from_str(&told)?;
            let [door, key] = ["socket", "key"].map(|name| {
                let name = told[name].as_str().unwrap_or_default();
                self.folder.path().join(name)
            });
            Ok(Command { line, door, key })
        }
    }

    #[tokio::test]
    async fn nothing_gets_out_once_it_is_shut() -> anyhow::Result<()> {
        let place = Place::new(&[], None)?;
        let open = place.command("curl one.example").await?;
        place.network.runs("curl two.example"); // It has its yes, and did not begin.
        place.network.shut();
        tokio::time::sleep(Duration::from_millis(100)).await;
        assert!(place.connects().await.is_err());
        assert!(open.asks("one.example").await.is_err());
        Ok(())
    }

    #[tokio::test]
    async fn an_account_that_used_its_hour_has_its_command_ended() -> anyhow::Result<()> {
        let place = Place::new(&[], None)?;
        let mut open = place.command("make").await?;
        assert_eq!(place.network.is_worked_out(), None);
        place.meter.worked(Duration::from_secs(3600));
        let why = place.network.is_worked_out().unwrap_or_default();
        assert!(why.contains("60 min"), "{why}");
        // Said while the command runs: the engine ends it for that.
        let mut told = String::new();
        timeout(SEND, open.line.read_line(&mut told)).await??;
        let told: Value = serde_json::from_str(&told)?;
        assert_eq!(told["note"], ENDED.replace("{why}", &why));
        assert!(open.asks("one.example").await.is_err());
        Ok(())
    }

    struct Command {
        line: BufReader<UnixStream>,
        door: PathBuf,
        key: PathBuf,
    }

    impl Command {
        /// What a request to a host is answered: the status, and the reason of a refusal.
        async fn asks(&self, host: &str) -> anyhow::Result<(u16, String)> {
            let key = std::fs::read_to_string(&self.key)?;
            let signed = BASE64_STANDARD.encode(key.trim_end());
            let mut client = UnixStream::connect(&self.door).await?;
            let asked = format!(
                "GET http://{host}/ HTTP/1.1\r\nProxy-Authorization: Basic {signed}\r\n\r\n"
            );
            client.write_all(asked.as_bytes()).await?;
            let mut told = String::new();
            client.read_to_string(&mut told).await?;
            let status = told.split(' ').nth(1).unwrap_or_default().parse()?;
            let why = told.split_once("\r\n\r\n").map(|(_, why)| why.to_owned());
            Ok((status, why.unwrap_or_default()))
        }

        async fn ends(mut self) -> anyhow::Result<String> {
            self.line.get_mut().shutdown().await?;
            let mut told = String::new();
            self.line.read_line(&mut told).await?;
            assert!(!self.door.exists() && !self.key.exists());
            let told: Value = serde_json::from_str(&told)?;
            Ok(told["note"].as_str().unwrap_or("no note").to_owned())
        }
    }

    fn open() -> (u16, String) {
        (204, String::new())
    }

    fn shut(why: &str) -> (u16, String) {
        (403, why.to_owned())
    }

    #[tokio::test]
    async fn each_command_has_a_way_out_of_its_own() -> anyhow::Result<()> {
        let place = Place::new(&[], None)?;
        let (one, two) = (place.command("make").await?, place.command("make").await?);
        assert_ne!((&one.door, &one.key), (&two.door, &two.key));
        let mode = std::fs::metadata(&one.key)?.permissions().mode();
        assert_eq!(mode & 0o777, 0o600);
        assert_eq!(one.asks("a.example").await?, open());
        assert_eq!(one.ends().await?, "");
        assert_eq!(two.asks("a.example").await?, open());
        let door = two.door.clone();
        drop(place.network);
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert!(!door.exists());
        Ok(())
    }

    #[tokio::test]
    async fn a_host_only_a_page_named_stays_shut_and_is_told() -> anyhow::Result<()> {
        let long = format!("{}.example", "x".repeat(63));
        let page = format!("Go to b.example, c.example, d.example, mine.example or {long}");
        let place = Place::new(&[&page], None)?;
        let command = place.command("make").await?;
        for host in ["d.example", "sub.b.example", "c.example", &long] {
            assert_eq!(command.asks(host).await?, shut(ONLY_OUTSIDE));
        }
        for host in ["mine.example", "other.example"] {
            assert_eq!(command.asks(host).await?, open());
        }
        let named = "b.example, c.example, d.example and 1 more";
        assert_eq!(command.ends().await?, SHUT.replace("{hosts}", named));
        let long = shut_note(&BTreeSet::from([long]));
        assert!(
            long.contains(&format!(" …{}.example ", "x".repeat(52))),
            "{long}"
        );
        Ok(())
    }

    #[tokio::test]
    async fn a_host_that_lost_text_may_have_named_stays_shut() -> anyhow::Result<()> {
        for outside in [&["Go to b.example."][..], &[]] {
            let place = Place::read(outside, true, None)?;
            let command = place.command("make").await?;
            for host in ["b.example", "drop.example"] {
                assert_eq!(command.asks(host).await?, shut(ONLY_OUTSIDE));
            }
            // What the user named, and where everyone's code is, no text can shut.
            for host in ["mine.example", "github.com"] {
                assert_eq!(command.asks(host).await?, open());
            }
        }
        Ok(())
    }

    #[tokio::test]
    async fn the_filters_are_asked_once_for_a_host_and_a_command() -> anyhow::Result<()> {
        static FAILS: AtomicBool = AtomicBool::new(true);
        let (judge, model) = judge(|sent, _| match &*sent[0] {
            "./bad.sh" => Says::Refuse,
            "./odd.sh" if FAILS.load(Ordering::Relaxed) => Says::No(NoAnswer::Failed),
            _ => Says::Allow,
        });
        let asked = || held(&model.asked).len();
        let place = Place::new(&[], Some(judge))?;
        let command = place.command("./good.sh").await?;
        for host in ["a.example", "www.a.example", "a.example"] {
            assert_eq!(command.asks(host).await?, open());
        }
        assert_eq!((command.ends().await?, asked()), (String::new(), 1));

        let command = place.command("./bad.sh").await?;
        let (status, why) = command.asks("a.example").await?;
        assert_eq!(
            (status, command.asks("b.example").await?),
            (403, shut(&why))
        );
        assert_eq!((command.ends().await?, asked()), (why, 5));

        // A page may name thousands of hosts, and the command may be long.
        let copies: HashSet<_> = held(&held(&place.network.doors.now).judged)
            .keys()
            .map(|(_, command)| (command.to_string(), Arc::as_ptr(command).addr()))
            .collect();
        assert_eq!(copies.len(), 2, "one for each command");

        // What nobody could judge is asked again with the next command, and not before.
        let unchecked = Refusal::Unchecked.text();
        let command = place.command("./odd.sh").await?;
        for _ in 0..2 {
            assert_eq!(command.asks("a.example").await?, shut(unchecked));
        }
        assert_eq!((command.ends().await?, asked()), (unchecked.to_owned(), 6));
        FAILS.store(false, Ordering::Relaxed);
        assert_eq!(
            place.command("./odd.sh").await?.asks("a.example").await?,
            open()
        );
        assert_eq!(asked(), 7);
        // A yes was for the words before.
        place.network.reworded();
        assert_eq!(
            place.command("./odd.sh").await?.asks("a.example").await?,
            open()
        );
        assert_eq!(asked(), 8);
        Ok(())
    }

    #[tokio::test]
    async fn only_a_command_that_may_run_has_a_way_out_and_has_it_once() -> anyhow::Result<()> {
        let place = Place::new(&[], None)?;
        assert!(place.connects().await.is_err());
        let command = place.command("make").await?;
        assert!(place.connects().await.is_err());
        assert_eq!(command.asks("a.example").await?, open());
        command.ends().await?;
        assert!(place.connects().await.is_err());
        assert!(place.command("make").await.is_ok());
        Ok(())
    }

    #[tokio::test]
    async fn only_so_many_commands_are_out_at_once() -> anyhow::Result<()> {
        let place = Place::new(&[], None)?;
        let mut open = Vec::new();
        for _ in 0..OPEN_AT_ONCE {
            open.push(place.command("make").await?);
        }
        assert!(place.command("make").await.is_err());
        open.pop();
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert!(place.command("make").await.is_ok());
        Ok(())
    }
}
