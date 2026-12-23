//! The videos a request watches: `TurnVideos` of `webchat/videos.py` in Rust. The tools ask for each,
//! for their sandbox can open none.

use std::{
    path::PathBuf,
    sync::Arc,
    time::{Duration, Instant},
};

use jarvis_contracts::Json;
use jarvis_program::log::{Event as Log, Level};
use jarvis_tools_web::wire::Later;
use serde_json::{Map, Value, json};
use tokio::task::JoinSet;

type Object = Map<String, Value>;

const SAID: Json = Json::new(include_str!("../../../../../contracts/media.json"))
    .at("said")
    .at("watch");
const ENDED: &str = SAID.at("ended").words();
const TOO_MANY: &str = SAID.at("many").words();
/// Videos of one request.
const MOST: usize = 3;
/// The most that watching adds to a request's time.
const LONGEST: Duration = Duration::from_secs(2 * 3600);
/// The most a call may hold. It names a video and times in it.
const LONGEST_CALL: usize = 131_072;

/// What watches a video for a profile, and checks the call as it would any outside data.
pub trait Videos: Send + Sync {
    /// The answer for the tools: `text`, `note` and `looks`, or an `error`. Dropping it stops the
    /// watching.
    fn watch(&self, call: Value, workspace: PathBuf) -> Later<'static, Object>;
}

/// The tools asked for a second video while one was watched, or for something that is no call.
#[derive(Debug, PartialEq)]
pub struct NotTheTools;

pub struct Watched {
    host: Option<Arc<dyn Videos>>,
    workspace: PathBuf,
    count: usize,
    /// The one that is watched now, and since when.
    open: JoinSet<Object>,
    began: Option<(Value, Instant)>,
    spent: Duration,
    /// An answer that needed no watching.
    ready: Option<Value>,
}

/// The number of a call, by which the tools know its answer.
fn number(call: &mut Value) -> Value {
    let number = call.as_object_mut().and_then(|call| call.remove("id"));
    number
        .filter(|it| it.is_i64() || it.is_u64())
        .unwrap_or_default()
}

impl Watched {
    /// Without a `host` nothing is watched, and the tools offer no such tool.
    pub fn new(host: Option<Arc<dyn Videos>>, workspace: PathBuf) -> Self {
        Self {
            host,
            workspace,
            count: 0,
            open: JoinSet::new(),
            began: None,
            spent: Duration::ZERO,
            ready: None,
        }
    }

    pub fn ask(&mut self, mut call: Value) -> Result<(), NotTheTools> {
        let Some(host) = &self.host else {
            return Ok(());
        };
        if self.began.is_some() || self.ready.is_some() || call.to_string().len() > LONGEST_CALL {
            return Err(NotTheTools);
        }
        let number = number(&mut call);
        self.count += 1;
        if self.count > MOST {
            let error = TOO_MANY.replace("{most}", &MOST.to_string());
            self.ready = Some(json!({"id": number, "error": error}));
            return Ok(());
        }
        self.began = Some((number, Instant::now()));
        self.open.spawn(host.watch(call, self.workspace.clone()));
        Ok(())
    }

    /// The next answer for the tools. It waits for ever when nothing is watched.
    pub async fn next(&mut self) -> Value {
        if let Some(ready) = self.ready.take() {
            return ready;
        }
        let Some(done) = self.open.join_next().await else {
            return std::future::pending().await;
        };
        // An error says that whoever watched it ended.
        let mut answer =
            done.unwrap_or_else(|_| Object::from_iter([("error".to_owned(), ENDED.into())]));
        if let Some((number, began)) = self.began.take() {
            let took = began.elapsed();
            self.spent += took;
            let words = if answer.contains_key("error") {
                "A video of a web request could not be watched"
            } else {
                "A video of a web request was watched"
            };
            Log::new(Level::Info, "web.video.ended", words)
                .took(took)
                .write();
            answer.insert("id".to_owned(), number);
        }
        answer.into()
    }

    /// How long this request watched so far. That is not its own time.
    pub fn spent(&self) -> Duration {
        let now = self.began.as_ref().map(|(_, began)| began.elapsed());
        LONGEST.min(self.spent + now.unwrap_or_default())
    }

    /// Stops what is still watched.
    pub async fn end(&mut self) {
        self.open.shutdown().await;
        self.began = None;
    }
}

#[cfg(test)]
mod tests {
    use tokio::time::sleep;

    use super::*;

    struct Host;

    impl Videos for Host {
        fn watch(&self, call: Value, workspace: PathBuf) -> Later<'static, Object> {
            Box::pin(async move {
                assert_eq!(workspace, PathBuf::from("/files"));
                match call["source"].as_str() {
                    Some("breaks") => panic!("it breaks"),
                    Some("long") => sleep(Duration::from_secs(60)).await,
                    _ => {}
                }
                Object::from_iter([("text".to_owned(), call)])
            })
        }
    }

    fn watched() -> Watched {
        Watched::new(Some(Arc::new(Host)), "/files".into())
    }

    #[tokio::test]
    async fn a_request_watches_one_video_at_a_time_and_three_in_all() {
        let mut watched = watched();
        watched.ask(json!({"id": 1, "source": "a"})).unwrap();
        assert_eq!(watched.ask(json!({"id": 2})), Err(NotTheTools));
        assert_eq!(
            watched.next().await,
            json!({"id": 1, "text": {"source": "a"}})
        );
        watched.ask(json!({"id": "x", "source": "breaks"})).unwrap();
        assert_eq!(watched.next().await, json!({"id": null, "error": ENDED}));
        watched.ask(json!("what")).unwrap();
        assert_eq!(watched.next().await, json!({"id": null, "text": "what"}));
        watched.ask(json!({"id": 4})).unwrap();
        let error = "one reply watches at most 3 videos; answer from those.";
        assert_eq!(watched.next().await, json!({"id": 4, "error": error}));
        assert!(watched.spent() < Duration::from_secs(5));
    }

    #[tokio::test]
    async fn a_video_still_watched_ends_with_its_request() {
        let mut watched = watched();
        watched.ask(json!({"id": 1, "source": "long"})).unwrap();
        sleep(Duration::from_millis(20)).await;
        assert!(watched.spent() >= Duration::from_millis(20));
        watched.end().await;
        assert!(watched.open.is_empty());
        watched.spent = LONGEST * 2;
        assert_eq!(watched.spent(), LONGEST);
    }

    #[tokio::test]
    async fn without_a_host_nothing_is_watched() {
        let mut watched = Watched::new(None, "/files".into());
        watched.ask(json!({"id": 1})).unwrap();
        assert!(watched.open.is_empty() && watched.ready.is_none());
    }
}
