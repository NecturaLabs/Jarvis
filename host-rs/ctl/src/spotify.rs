//! `jarvisctl spotify-login`: connects Jarvis to the user's own Spotify account.
//!
//! Spotify sends the browser back to a small server on this PC, which is there for one login. Every
//! program of the PC can reach it. It takes the first answer with the login's own `state` that comes
//! from a program of the same user, and what else comes changes nothing. No code and no token is ever
//! said.

use std::{
    convert::Infallible,
    fs,
    io::{self, ErrorKind, Write as _},
    net::{Ipv4Addr, SocketAddr},
    path::{Path, PathBuf},
    process::{Command, ExitCode, Stdio},
    sync::{Arc, Mutex, PoisonError},
    time::Duration,
};

use http::{HeaderValue, Method, Request, Response, StatusCode, header};
use http_body_util::Full;
use hyper::{
    body::{Bytes, Incoming},
    server::conn::http1,
    service::service_fn,
};
use hyper_util::rt::{TokioIo, TokioTimer};
use jarvis_services::{Place, builds::find, reason, trouble};
use jarvis_system::{folder, listen::is_own, until::Until};
use jarvis_tools_spotify::{
    consent::Consent,
    facts::{FACTS, say, seconds},
    tokens::{Login, Refreshing, Tokens, is_error_code},
    world::Computer,
};
use jarvis_tools_web::{
    client::Client,
    wire::{System, authorities},
};
use subtle::ConstantTimeEq as _;
use tokio::{
    net::{TcpListener, TcpStream},
    runtime,
    sync::{Semaphore, oneshot},
    time::{sleep, timeout},
};

use crate::{
    door::{Answer, Done, Undone},
    line::Asked,
    shown,
    status::Settings,
};

/// Whom it trusts to say who Spotify is when no package of Python says it.
const PUBLIC: &str = "/etc/ssl/certs/ca-certificates.crt";
const CALLBACK: &str = "/callback";
/// The largest head of a request. Python takes a line as long.
const LARGEST_HEAD: usize = 64 * 1024;
/// How many connections are taken at once. More wait, so that the login keeps the files it needs of
/// the 1024 a program may have open.
const MOST: usize = 512;
/// Until when the code may be sent to Spotify, and when its answer must be saved. Another program may
/// be renewing the older login, and that is waited for.
const LONGEST_SEND: Duration = Duration::from_secs(90);
const LONGEST_SAVE: Duration = Duration::from_secs(180);
/// How long the browser may take to read how it went.
const READS: Duration = Duration::from_secs(1);
/// Before the next connection is taken when there was no room for one.
const AGAIN: Duration = Duration::from_millis(50);

/// Does it, or says why it cannot be.
pub fn answer(asked: &Asked, settings: &Settings, place: &Place) -> Done {
    let spotify = &settings.values["spotify"];
    let client_id = spotify["client_id"].as_str().unwrap_or_default();
    if client_id.is_empty() {
        return Ok(Answer::Goes(Box::new(|| {
            ended(Err(words("no_client_id", &[])), 2)
        })));
    }
    let port = spotify["redirect_port"].as_u64();
    let port = port.and_then(|port| u16::try_from(port).ok());
    let port = port.ok_or_else(Undone::fault)?;
    let changes = spotify["playlist_changes"] == true;
    let login = Login {
        client_id: client_id.to_owned(),
        file: format!("{}/spotify-token.json", place.live_state()).into(),
    };
    let failed = |why: String| Undone::failed(&words("failed", &[("why", &why)]));
    let roots =
        authorities(&trusted(Path::new(&place.python))).map_err(|why| failed(why.into()))?;
    let wire = System::new(roots).map_err(|why| failed(why.to_string()))?;
    let client = Client::new(Arc::new(wire), "/nonexistent");
    let runtime = runtime::Builder::new_current_thread().enable_all().build();
    let runtime = runtime.map_err(|why| failed(reason(&why)))?;
    let browser = match asked.has("--no-browser") {
        true => None,
        false => find("xdg-open", place),
    };
    Ok(Answer::Goes(Box::new(move || {
        let show = |callback: &str, page: &str| show(callback, page, browser.as_deref());
        let done = runtime
            .block_on(async { sign_in(open(port).await?, login, client, changes, show).await });
        // What still hangs on a connection is not waited for.
        runtime.shutdown_background();
        ended(done.map_err(|why| words("failed", &[("why", &why)])), 1)
    })))
}

/// The certificate authorities that Python trusts in its environment, else those of this PC.
fn trusted(python: &Path) -> PathBuf {
    let environment = python.ancestors().nth(2).unwrap_or(python);
    let pythons = fs::read_dir(environment.join("lib"));
    let pythons = pythons.into_iter().flatten().flatten();
    let files = pythons.map(|python| python.path().join("site-packages/certifi/cacert.pem"));
    let mut files = files.filter(|file| file.is_file());
    // With two Pythons there, only the one that runs knows which file is its own.
    let own = files.next().filter(|_| files.next().is_none());
    own.unwrap_or_else(|| PUBLIC.into())
}

fn words(name: &str, with: &[(&str, &str)]) -> String {
    say("sign_in", name, with)
}

/// Says how it went, and returns the exit code: `code` when it failed.
fn ended(done: Result<(), String>, code: u8) -> ExitCode {
    match done {
        Ok(()) => match writeln!(io::stdout(), "{}", words("done", &[])) {
            Ok(()) => ExitCode::SUCCESS,
            Err(_) => ExitCode::FAILURE,
        },
        Err(why) => {
            let _ = writeln!(io::stderr(), "{}", shown::said("error", &[("why", &why)]));
            ExitCode::from(code)
        }
    }
}

/// Tells the user which page to open, and opens it in their browser if there is one to start.
fn show(callback: &str, page: &str, browser: Option<&Path>) -> io::Result<()> {
    let mut out = io::stdout();
    writeln!(out, "{}", words("callback", &[("callback", callback)]))?;
    writeln!(out, "{}", words("open", &[("page", page)]))?;
    out.flush()?;
    if let Some(browser) = browser {
        let mut browser = Command::new(browser);
        browser.arg(page).stdin(Stdio::null());
        // The page is on the screen for one that does not start.
        let _ = browser.stdout(Stdio::null()).stderr(Stdio::null()).spawn();
    }
    Ok(())
}

/// Where Spotify sends the browser back to: on this PC only, and nobody else may have the port.
async fn open(port: u16) -> Result<TcpListener, String> {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, port)).await;
    listener.map_err(|error| {
        let name = match error.kind() {
            ErrorKind::AddrInUse => "port_used",
            _ => "port_unusable",
        };
        words(
            name,
            &[("port", &port.to_string()), ("why", &system(&error))],
        )
    })
}

/// Signs in and saves the login, or says why not.
async fn sign_in(
    listener: TcpListener,
    login: Login,
    client: Client,
    changes_playlists: bool,
    show: impl FnOnce(&str, &str) -> io::Result<()>,
) -> Result<(), String> {
    let here = listener.local_addr().map_err(|error| system(&error))?;
    let callback = format!("http://{here}{CALLBACK}");
    let consent = Consent::new(&login.client_id, &callback, changes_playlists);
    let consent = consent.map_err(|error| reason(&error))?;
    show(&callback, &consent.page).map_err(|error| system(&error))?;

    let back = back(listener, consent.state, is_own);
    let back = timeout(seconds(FACTS.limits.sign_in_s), back).await;
    let Back { said, done, read } = back.map_err(|_| words("late", &[]))?;
    let saved = match said {
        Ok(code) => save(login, client, [&code, &callback, &consent.verifier]).await,
        Err(code) => Err(words("refused", &[("code", &code)])),
    };
    let _ = done.send(saved.is_ok());
    let _ = timeout(READS, read).await;
    saved
}

/// What the system said, as Python says it.
fn system(error: &io::Error) -> String {
    match error.raw_os_error() {
        Some(code) => format!("[Errno {code}] {}", reason(error)),
        None => reason(error),
    }
}

/// Trades the code for a login and saves it over any older one.
async fn save(login: Login, client: Client, code: [&str; 3]) -> Result<(), String> {
    if let Some(state) = login.file.parent() {
        folder::make(state).map_err(|error| trouble(&error, &state.to_string_lossy()))?;
    }
    let world = Arc::new(Computer::default());
    let tokens = Tokens::new(login, client, world, Refreshing::default());
    let until = Until::after(LONGEST_SEND);
    let saves = tokens.exchange(code, until, Box::pin(async { true }));
    match timeout(LONGEST_SAVE, saves).await {
        Ok(saved) => saved.map_err(|failed| failed.words),
        Err(_) => Err(words("late", &[])),
    }
}

/// What came back from Spotify, and the browser that brought it.
struct Back {
    /// The code, or why there is none, as Spotify calls it.
    said: Result<String, String>,
    /// Takes whether there is a login now.
    done: oneshot::Sender<bool>,
    /// Ends when the browser has read that.
    read: oneshot::Receiver<Infallible>,
}

/// The end of a connection, for the one that brings the right answer.
type Read = Mutex<Option<oneshot::Receiver<Infallible>>>;

/// Whether the user's own program is at the first of these ends of a connection.
type IsOwn = fn(SocketAddr, SocketAddr) -> bool;

/// Where the browser comes back to. It opens once.
struct Door {
    state: String,
    is_own: IsOwn,
    first: Mutex<Option<oneshot::Sender<Back>>>,
}

/// Waits for the one right answer. The port is free again after it.
async fn back(listener: TcpListener, state: String, is_own: IsOwn) -> Back {
    let (first, mut came) = oneshot::channel();
    let first = Mutex::new(Some(first));
    let door = Arc::new(Door {
        state,
        is_own,
        first,
    });
    let room = Arc::new(Semaphore::new(MOST));
    loop {
        let next = async {
            let place = room.clone().acquire_owned().await;
            (place, listener.accept().await)
        };
        tokio::select! {
            biased;
            Ok(back) = &mut came => return back,
            (place, opened) = next => match opened {
                Ok((stream, from)) => {
                    let door = door.clone();
                    tokio::spawn(async move {
                        serve(stream, from, door).await;
                        drop(place);
                    });
                }
                Err(_) => sleep(AGAIN).await,
            },
        }
    }
}

/// Answers one request. A connection that says nothing ends by itself, and holds up no other.
async fn serve(stream: TcpStream, from: SocketAddr, door: Arc<Door>) {
    let Ok(here) = stream.local_addr() else {
        return;
    };
    let (open, read) = oneshot::channel();
    let read = Mutex::new(Some(read));
    let service = service_fn(|request: Request<Incoming>| {
        let (door, read) = (&door, &read);
        async move { Ok::<_, Infallible>(door.answer(&request, [from, here], read).await) }
    });
    let served = http1::Builder::new()
        .timer(TokioTimer::new())
        .header_read_timeout(seconds(FACTS.limits.sign_in_idle_s))
        .max_buf_size(LARGEST_HEAD)
        .keep_alive(false)
        .serve_connection(TokioIo::new(stream), service);
    let _ = served.await;
    drop(open);
}

/// What the browser reads.
type Page = Response<Full<Bytes>>;

fn page(status: StatusCode, name: &str) -> Page {
    let mut page = Response::new(words(name, &[]).into());
    *page.status_mut() = status;
    let text = HeaderValue::from_static("text/plain; charset=utf-8");
    page.headers_mut().insert(header::CONTENT_TYPE, text);
    page
}

/// Takes what is there once.
fn take<T>(one: &Mutex<Option<T>>) -> Option<T> {
    one.lock().unwrap_or_else(PoisonError::into_inner).take()
}

impl Door {
    async fn answer(
        &self,
        request: &Request<Incoming>,
        ends: [SocketAddr; 2],
        read: &Read,
    ) -> Page {
        if request.method() != Method::GET {
            return page(StatusCode::NOT_IMPLEMENTED, "page_failed");
        }
        if request.uri().path() != CALLBACK {
            return page(StatusCode::NOT_FOUND, "page_failed");
        }
        let query = request.uri().query().unwrap_or_default();
        match self.lets_in(query, ends, read).await {
            Some(true) => page(StatusCode::OK, "page_done"),
            _ => page(StatusCode::BAD_REQUEST, "page_failed"),
        }
    }

    /// Hands over the first right answer, and waits for whether it made a login.
    async fn lets_in(&self, query: &str, ends: [SocketAddr; 2], read: &Read) -> Option<bool> {
        let said = said(query, &self.state)?;
        // Another user of the PC can read `state` in the command line of the browser.
        if !(self.is_own)(ends[0], ends[1]) {
            return None;
        }
        let (first, read) = (take(&self.first)?, take(read)?);
        let (done, ends) = oneshot::channel();
        first.send(Back { said, done, read }).ok()?;
        ends.await.ok()
    }
}

/// What an answer with the right `state` says: the code, or why there is none.
fn said(query: &str, state: &str) -> Option<Result<String, String>> {
    // As Python reads them: the first of a name counts, and one without a value is not there.
    let named = |name: &str| {
        let mut pairs = form_urlencoded::parse(query.as_bytes());
        let (_, value) = pairs.find(|(key, value)| key == name && !value.is_empty())?;
        Some(value.into_owned())
    };
    if !bool::from(named("state")?.as_bytes().ct_eq(state.as_bytes())) {
        return None;
    }
    match named("error") {
        // Only a code goes to the screen, and nothing else that somebody wrote.
        Some(error) if is_error_code(&error) => Some(Err(error)),
        Some(_) => Some(Err("unknown".to_owned())),
        None => named("code").map(Ok),
    }
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::net::IpAddr;

    use jarvis_tools_web::wire::{Later, Opened, Secure, Wire};
    use tokio::{
        io::{AsyncReadExt as _, AsyncWriteExt as _},
        time::Instant,
    };

    use super::*;

    /// Leads nowhere: these logins never get as far as Spotify.
    struct Nowhere;

    impl Wire for Nowhere {
        fn resolve<'a>(&'a self, _: &'a str, _: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
            Box::pin(async { Err(ErrorKind::NotFound.into()) })
        }

        fn open<'a>(
            &'a self,
            _: SocketAddr,
            _: Option<Secure<'a>>,
        ) -> Later<'a, io::Result<Opened>> {
            Box::pin(async { Err(ErrorKind::NotFound.into()) })
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_login_ends_in_time_whoever_is_connected() {
        let folder = tempfile::tempdir().unwrap();
        let login = Login {
            client_id: "client".into(),
            file: folder.path().join("state/token.json"),
        };
        let listener = open(0).await.unwrap();
        let mut others = Vec::new();
        for _ in 0..3 {
            let other = TcpStream::connect(listener.local_addr().unwrap()).await;
            others.push(other.unwrap());
        }
        let client = Client::new(Arc::new(Nowhere), "/nonexistent");
        let begun = Instant::now();

        let done = sign_in(listener, login, client, false, |_, _| Ok(())).await;

        assert_eq!(done, Err(words("late", &[])));
        assert_eq!(begun.elapsed(), seconds(FACTS.limits.sign_in_s));
        assert!(!folder.path().join("state").exists());
    }

    #[tokio::test(start_paused = true)]
    async fn a_connection_that_never_asks_is_closed() {
        let listener = open(0).await.unwrap();
        let place = listener.local_addr().unwrap();
        let waits = tokio::spawn(back(listener, "state".into(), is_own));
        for start in ["", "GET /callback?code=c&state=state HTTP/1.1\r\n"] {
            let mut other = TcpStream::connect(place).await.unwrap();
            other.write_all(start.as_bytes()).await.unwrap();
            let begun = Instant::now();

            // The answer to half a request may be an error, and never lets anybody in.
            let _ = other.read_to_end(&mut Vec::new()).await;

            let idle = seconds(FACTS.limits.sign_in_idle_s);
            assert!(begun.elapsed() <= idle + Duration::from_secs(1), "{start}");
        }
        assert!(!waits.is_finished());
    }

    #[tokio::test]
    async fn another_user_of_the_pc_does_not_answer() {
        for (is_own, lets_in) in [(is_own as IsOwn, true), (|_, _| false, false)] {
            let listener = open(0).await.unwrap();
            let place = listener.local_addr().unwrap();
            let waits = tokio::spawn(back(listener, "state".into(), is_own));
            let mut browser = TcpStream::connect(place).await.unwrap();
            let asked = b"GET /callback?code=c&state=state HTTP/1.1\r\n\r\n";
            browser.write_all(asked).await.unwrap();

            if lets_in {
                assert_eq!(waits.await.unwrap().said, Ok("c".into()));
            } else {
                let mut said = String::new();
                let _ = timeout(READS, browser.read_to_string(&mut said)).await;
                assert!(said.starts_with("HTTP/1.1 400 "), "{said}");
                assert!(!waits.is_finished());
            }
        }
    }

    #[tokio::test]
    async fn the_page_is_not_waited_for_when_nobody_can_be_told_of_it() {
        let folder = tempfile::tempdir().unwrap();
        let login = Login {
            client_id: "client".into(),
            file: folder.path().join("token.json"),
        };
        let client = Client::new(Arc::new(Nowhere), "/nonexistent");
        let gone = |_: &str, _: &str| Err(io::Error::from_raw_os_error(32));

        let done = sign_in(open(0).await.unwrap(), login, client, false, gone).await;

        assert_eq!(done, Err("[Errno 32] Broken pipe".into()));
    }
}
