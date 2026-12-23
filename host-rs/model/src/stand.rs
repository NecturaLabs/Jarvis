//! A stand-in for the model server, for tests.

use std::{
    collections::VecDeque,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
};

use anyhow::Context as _;
use jarvis_tools_web::wire::Later;
use serde_json::{Value, json};
use tokio::{
    io::{AsyncReadExt as _, AsyncWriteExt as _},
    net::{TcpListener, TcpStream},
    sync::{
        Semaphore,
        mpsc::{UnboundedReceiver, unbounded_channel},
    },
};

use crate::{
    calls::{Calls, Told, Turns},
    client::{Client, Served},
    server::{self, Model},
};

const CASES: &str = include_str!("../../../contracts/cases/web_engine.json");

/// A key that is no part of a word, for tests that look for it in what is said.
pub const KEY: &str = "k3y-0f-a-test";

pub fn cases(part: &str) -> anyhow::Result<Vec<Value>> {
    let cases = serde_json::from_str::<Value>(CASES)?[part].take();
    let cases = cases.as_array().context("the cases are missing")?;
    assert!(!cases.is_empty());
    Ok(cases.clone())
}

/// What a stand-in for the model server does with a question.
#[derive(Clone, Debug)]
pub enum Does {
    Says(u64, String),
    /// This much of an answer, and then nothing.
    Hangs(String),
    /// This much, and then the connection ends.
    Drops(String),
    /// This over and over, for as long as somebody reads it.
    Floods(u64, String),
}

#[derive(Default)]
struct Seen {
    asked: Vec<Value>,
    /// Connections that ended before the answer was whole.
    left: usize,
}

/// A stand-in for the model server. It does what it is told, one after the other.
#[derive(Clone)]
pub struct Stand {
    does: Arc<Mutex<VecDeque<Does>>>,
    /// What it says of its models.
    lists: Arc<Mutex<(u64, String)>>,
    seen: Arc<Mutex<Seen>>,
    /// How many bytes it sends at once.
    piece: usize,
    pub(crate) port: u16,
}

impl Stand {
    pub async fn new(does: impl IntoIterator<Item = Does>, piece: usize) -> Self {
        let door = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let stand = Self {
            does: Arc::new(Mutex::new(does.into_iter().collect())),
            lists: Arc::new(Mutex::new((200, "{}".to_owned()))),
            seen: Arc::default(),
            piece,
            port: door.local_addr().unwrap().port(),
        };
        let own = stand.clone();
        tokio::spawn(async move {
            while let Ok((stream, _)) = door.accept().await {
                let own = own.clone();
                tokio::spawn(async move { own.serves(stream).await });
            }
        });
        stand
    }

    async fn serves(&self, mut stream: TcpStream) {
        let mut head = Vec::new();
        while !head.ends_with(b"\r\n\r\n") {
            let Ok(byte) = stream.read_u8().await else {
                return;
            };
            head.push(byte);
        }
        let head = String::from_utf8(head).unwrap().to_lowercase();
        if head.starts_with("get /v1/models ") {
            let (status, said) = lock(&self.lists).clone();
            let length = said.len();
            let said = format!("HTTP/1.1 {status} X\r\nContent-Length: {length}\r\n\r\n{said}");
            let _ = stream.write_all(said.as_bytes()).await;
            return;
        }
        assert!(head.starts_with("post /v1/chat/completions "), "{head}");
        let has = |key: &str| head.contains(&format!("\r\nauthorization: bearer {key}\r\n"));
        assert!(has("k") || has(KEY), "{head}");
        let length = head.split("content-length: ").nth(1).unwrap();
        let length = length.split("\r\n").next().unwrap().parse().unwrap();
        let mut body = vec![0; length];
        stream.read_exact(&mut body).await.unwrap();
        let asked = serde_json::from_slice(&body).unwrap();
        self.seen.lock().unwrap().asked.push(asked);
        let does = self.does.lock().unwrap().pop_front();
        let does = does.expect("a question nobody expected");
        if let Does::Floods(status, words) = does {
            let head = format!("HTTP/1.1 {status} X\r\n\r\n");
            let mut next = head.as_bytes();
            while stream.write_all(next).await.is_ok() {
                next = words.as_bytes();
            }
            return;
        }
        let waits = matches!(does, Does::Hangs(_));
        let (status, words, length) = match does {
            Does::Says(status, words) => (status, words.clone(), words.len()),
            Does::Hangs(words) | Does::Drops(words) if words.is_empty() => (0, words, 0),
            Does::Hangs(words) => (200, words, usize::MAX >> 8),
            Does::Drops(words) => (200, words.clone(), words.len() + 9),
            Does::Floods(..) => unreachable!("it was done above"),
        };
        if status != 0 {
            let head = format!("HTTP/1.1 {status} X\r\nContent-Length: {length}\r\n\r\n");
            stream.write_all(head.as_bytes()).await.unwrap();
        }
        for piece in words.as_bytes().chunks(self.piece) {
            if stream.write_all(piece).await.is_err() {
                break;
            }
            stream.flush().await.unwrap();
            tokio::task::yield_now().await;
        }
        if waits {
            // It ends when nobody waits for the answer any more.
            let _ = stream.read(&mut [0]).await;
            self.seen.lock().unwrap().left += 1;
        }
    }

    /// Has it say this of its models.
    pub fn lists(&self, status: u64, said: &str) {
        *lock(&self.lists) = (status, said.to_owned());
    }

    /// Where it is asked.
    pub fn address(&self) -> String {
        format!("http://127.0.0.1:{}/v1", self.port)
    }

    pub fn asked(&self) -> Vec<Value> {
        self.seen.lock().unwrap().asked.clone()
    }

    pub fn left(&self) -> usize {
        self.seen.lock().unwrap().left
    }

    pub fn client(&self, served: Served, is_lasting: bool) -> Client {
        let model = Model::try_from(server::Told {
            address: self.address(),
            key: "k".to_owned(),
            patience_s: 5.0,
            connect_s: 2.0,
            is_remote: false,
            certificates: std::path::PathBuf::new(),
        });
        let model = Arc::new(model.unwrap());
        Client::new(model, served, Box::new(move |_| is_lasting))
    }
}

pub fn served(case: &Value) -> Served {
    let words = |name: &str, usual: [&str; 3]| -> Vec<String> {
        let given = case[name].as_array();
        given.map_or_else(
            || usual.map(str::to_owned).to_vec(),
            |given| {
                let given = given.iter().filter_map(Value::as_str);
                given.map(str::to_owned).collect()
            },
        )
    };
    let efforts = ["low", "medium", "high"];
    let own = words("efforts", efforts);
    Served {
        name: "served".to_owned(),
        temperature: case["temperature"].as_f64(),
        thinking_temperature: case["thinking_temperature"].as_f64(),
        logit_bias: case["logit_bias"].as_object().cloned().unwrap_or_default(),
        efforts: efforts.map(str::to_owned).into_iter().zip(own).collect(),
        patience_s: 5.0,
        is_remote: false,
    }
}

/// The line of all requests, with a turn for one.
pub struct Line {
    pub(crate) free: Semaphore,
    /// Whether this request wants a turn, and whether it has one.
    pub(crate) is_in: Mutex<(bool, bool)>,
    pub(crate) turns: Mutex<usize>,
}

impl Line {
    fn new(free: usize) -> Arc<Self> {
        Arc::new(Self {
            free: Semaphore::new(free),
            is_in: Mutex::default(),
            turns: Mutex::default(),
        })
    }
}

impl Turns for Line {
    fn want(&self) {
        let mut is_in = lock(&self.is_in);
        assert_eq!(*is_in, (false, false), "one call at a time");
        is_in.0 = true;
    }

    fn turn(&self) -> Later<'_, ()> {
        Box::pin(async {
            self.free.acquire().await.unwrap().forget();
            *lock(&self.is_in) = (false, true);
            *lock(&self.turns) += 1;
        })
    }

    fn leaves(&self) {
        let (_, has_turn) = std::mem::take(&mut *lock(&self.is_in));
        self.free.add_permits(usize::from(has_turn));
    }
}

pub async fn calls(
    does: impl IntoIterator<Item = Does>,
    free: usize,
) -> (Arc<Calls>, UnboundedReceiver<Told>, Stand, Arc<Line>) {
    let stand = Stand::new(does, 1 << 20).await;
    let client = Arc::new(stand.client(served(&json!({})), false));
    let (line, (told, comes)) = (Line::new(free), unbounded_channel());
    (Calls::new(client, line.clone(), told), comes, stand, line)
}

fn lock<T>(of: &Mutex<T>) -> MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}
