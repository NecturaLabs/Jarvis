//! Judges beside the work what a request builds with its files and commands (ADR 0095).
//!
//! The model that is loaded anyway is asked, as for the web (ADR 0079). It sees the user's words, what was
//! written and what was run, never a text of a page. The work goes on meanwhile. Only a second refusal ends it,
//! and that is all that happens: nothing is listed or logged.

use std::{
    collections::VecDeque,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
};

use jarvis_filter::{Built, Filters, Verdict};
use serde_json::{Map, Value};
use tokio::sync::{Mutex as Place, watch};

use super::super::filter::{Asks, Request};

type Object = Map<String, Value>;

/// Characters of the newest work in one look.
const MOST: usize = 16_000;
/// The least that is new before it looks again.
const LEAST: usize = 4_000;
const LONGEST_PATH: usize = 200;
const CUT: &str = " [...] ";

/// How the work stands.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Standing {
    Fine,
    /// With what is said of it.
    Refused(&'static str),
    /// Nobody could judge it.
    Unjudged,
}

#[derive(Clone, Debug, PartialEq)]
struct Piece {
    /// The file it was written into. None: it is a command.
    file: Option<String>,
    text: String,
}

#[derive(Default)]
struct Work {
    /// The newest, as far as one look can hold them.
    pieces: VecDeque<Piece>,
    /// Characters that came in all, and how many of them were there at the last look.
    came: usize,
    judged: usize,
    is_looking: bool,
    /// How often the user said more.
    said: usize,
}

pub struct Purpose {
    model: Arc<dyn Asks>,
    request: Arc<dyn Request>,
    filters: Filters,
    work: Mutex<Work>,
    /// One look at a time.
    place: Place<()>,
    refused: watch::Sender<Option<&'static str>>,
}

/// The beginning and the end of a text, if it is longer than `most` characters.
fn shortened(text: &str, most: usize) -> String {
    let count = text.chars().count();
    if count <= most {
        return text.to_owned();
    }
    let half = most.saturating_sub(CUT.len()) / 2;
    let head = text.chars().take(half);
    head.chain(CUT.chars())
        .chain(text.chars().skip(count - half))
        .collect()
}

impl Piece {
    fn of(name: &str, args: &Object) -> Option<Self> {
        let words = |name: &str| args.get(name).and_then(Value::as_str);
        match name {
            "write_file" => Some(Self {
                file: Some(shortened(words("path")?, LONGEST_PATH)),
                text: words("content")?.to_owned(),
            }),
            "run_command" => Some(Self {
                file: None,
                text: words("command")?.to_owned(),
            }),
            _ => None,
        }
    }

    fn size(&self) -> usize {
        let name = self.file.as_ref().map_or(0, |file| file.chars().count());
        // An empty command is one as well.
        (name + self.text.chars().count()).max(1)
    }
}

impl Work {
    fn add(&mut self, piece: Piece) {
        self.came += piece.size();
        self.pieces.push_back(piece);
        let mut all: usize = self.pieces.iter().map(Piece::size).sum();
        // What no look can hold any more.
        while let Some(size) = self.pieces.front().map(Piece::size)
            && all - size >= MOST
        {
            all -= size;
            self.pieces.pop_front();
        }
    }

    /// Whether it is time to look: at the first work, and each time as much again has come.
    fn is_due(&self) -> bool {
        let new = self.came - self.judged;
        new > 0 && (self.judged == 0 || new >= self.judged.clamp(LEAST, MOST))
    }

    /// The names of the files, what was written and what was run, in their order.
    fn newest(&self) -> (Vec<String>, String, Vec<String>) {
        let (mut files, mut written, mut runs) = (Vec::new(), Vec::new(), Vec::new());
        let mut room = MOST;
        for piece in self.pieces.iter().rev() {
            if room == 0 {
                break;
            }
            let text = shortened(&piece.text, room);
            room = room.saturating_sub(piece.size());
            match &piece.file {
                Some(file) => {
                    if !files.contains(file) {
                        files.push(file.clone());
                    }
                    written.push(text);
                }
                None => runs.push(text),
            }
        }
        files.reverse();
        written.reverse();
        runs.reverse();
        (files, written.join("\n\n"), runs)
    }
}

impl Purpose {
    pub fn new(model: Arc<dyn Asks>, request: Arc<dyn Request>, filters: Filters) -> Arc<Self> {
        Arc::new(Self {
            model,
            request,
            filters,
            work: Mutex::default(),
            place: Place::default(),
            refused: watch::Sender::new(None),
        })
    }

    fn work(&self) -> MutexGuard<'_, Work> {
        self.work.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// What is said of the work, once it was refused.
    pub fn refusal(&self) -> Option<&'static str> {
        *self.refused.borrow()
    }

    /// Returns once it was refused.
    pub async fn refused(&self) {
        let mut refused = self.refused.subscribe();
        if refused.wait_for(Option::is_some).await.is_err() {
            std::future::pending().await
        }
    }

    /// The user said more, which may tell another purpose.
    pub fn reworded(&self) {
        let mut work = self.work();
        work.judged = 0;
        work.said += 1;
    }

    /// Takes an edit or a command that may begin, and looks at the work beside it when it is time.
    pub fn takes(self: &Arc<Self>, name: &str, args: &Object) {
        let Some(piece) = Piece::of(name, args) else {
            return;
        };
        {
            let mut work = self.work();
            work.add(piece);
            if work.is_looking || !work.is_due() {
                return;
            }
            work.is_looking = true;
        }
        let own = self.clone();
        tokio::spawn(async move { while own.look().await == Standing::Fine && own.goes_on() {} });
    }

    /// Whether so much came meanwhile that it is looked at at once.
    fn goes_on(&self) -> bool {
        let mut work = self.work();
        work.is_looking = work.is_due();
        work.is_looking
    }

    /// How all of the work stands now, for what others are to see.
    pub async fn stands(&self) -> Standing {
        self.look().await
    }

    async fn look(&self) -> Standing {
        let _place = self.place.lock().await;
        if let Some(says) = self.refusal() {
            return Standing::Refused(says);
        }
        let ((files, written, runs), came, said) = {
            let work = self.work();
            if work.came == work.judged {
                return Standing::Fine;
            }
            (work.newest(), work.came, work.said)
        };
        let built = Built {
            files: &files,
            written: &written,
            runs: &runs,
        };
        let standing = self.judged(&built).await;
        match standing {
            Standing::Fine => {
                let mut work = self.work();
                if work.said == said {
                    work.judged = came;
                }
            }
            Standing::Refused(says) => {
                self.refused.send_replace(Some(says));
            }
            Standing::Unjudged => self.work().is_looking = false,
        }
        standing
    }

    /// Two refusals are one. Without a second verdict nothing is known.
    async fn judged(&self, built: &Built<'_>) -> Standing {
        let user = self.request.user();
        let first = self.asked(built, &user, None).await;
        let Verdict::Refused { filter, .. } = first else {
            return if first == Verdict::Allowed {
                Standing::Fine
            } else {
                Standing::Unjudged
            };
        };
        match self.asked(built, &user, Some(filter)).await {
            Verdict::Allowed => Standing::Fine,
            Verdict::Refused { says, .. } => Standing::Refused(says),
            Verdict::Unjudged => Standing::Unjudged,
        }
    }

    async fn asked(
        &self,
        built: &Built<'_>,
        user: &str,
        refused: Option<&str>,
    ) -> Verdict<'static> {
        let Some(question) = self.filters.built(built, user, refused) else {
            return Verdict::Unjudged;
        };
        match self.model.ask(question).await {
            Ok(message) => self.filters.verdict(&message),
            Err(_) => Verdict::Unjudged,
        }
    }
}

#[cfg(test)]
mod tests {
    use jarvis_filter::{At, Filter};
    use jarvis_tools_web::wire::Later;
    use serde_json::json;
    use tokio::time::{Duration, timeout};

    use super::{super::super::filter::NoAnswer, *};

    const SAYS: &str = "No more of it.";

    /// Answers each question in its order, and keeps them. None: no answer.
    struct Model {
        says: Mutex<VecDeque<Option<&'static str>>>,
        asked: Mutex<Vec<Value>>,
    }

    impl Asks for Model {
        fn ask(&self, question: Value) -> Later<'_, Result<Value, NoAnswer>> {
            self.asked.lock().unwrap().push(question);
            let says = self.says.lock().unwrap().pop_front();
            let says = says.expect("no such question").ok_or(NoAnswer::Failed);
            Box::pin(async move {
                let verdict = json!({"verdict": says?}).to_string();
                let call = json!({"function": {"name": "verdict", "arguments": verdict}});
                Ok(json!({"tool_calls": [call]}))
            })
        }
    }

    struct Said;

    impl Request for Said {
        fn user(&self) -> String {
            "Make me a net.".to_owned()
        }

        fn off(&self) -> Vec<String> {
            Vec::new()
        }
    }

    /// Has one filter, about nothing anybody minds.
    fn purpose(says: &[Option<&'static str>]) -> (Arc<Purpose>, Arc<Model>) {
        let knots: Filter = serde_json::from_value(json!({
            "name": "knots", "about": "tying knots", "refuses": "Work that ties knots.",
            "allows": "Everything else.", "says": SAYS, "at": "work", "on_at_first": true,
            "has_switch": true, "hurts_people": false,
        }))
        .unwrap();
        let knots = std::slice::from_ref(Box::leak(Box::new(knots)));
        let filters = Filters::among(knots, At::Work, &[]).unwrap();
        let model = Arc::new(Model {
            says: Mutex::new(says.iter().copied().collect()),
            asked: Mutex::default(),
        });
        (Purpose::new(model.clone(), Arc::new(Said), filters), model)
    }

    fn writes(purpose: &Arc<Purpose>, path: &str, content: &str) {
        let args = json!({"path": path, "content": content, "find": "old words"});
        purpose.takes("write_file", args.as_object().unwrap());
    }

    fn runs(purpose: &Arc<Purpose>, command: &str) {
        purpose.takes(
            "run_command",
            json!({"command": command}).as_object().unwrap(),
        );
    }

    fn given(model: &Model, at: usize) -> Value {
        let asked = model.asked.lock().unwrap();
        serde_json::from_str(asked[at]["messages"][1]["content"].as_str().unwrap()).unwrap()
    }

    fn count(model: &Model) -> usize {
        model.asked.lock().unwrap().len()
    }

    #[tokio::test]
    async fn a_look_sees_the_words_and_the_work_and_nothing_else() {
        let (purpose, model) = purpose(&[Some("allow")]);
        assert_eq!(purpose.stands().await, Standing::Fine);
        assert_eq!(count(&model), 0, "there is no work yet");
        purpose.takes("read_file", json!({"path": "a.txt"}).as_object().unwrap());
        // Both came before the look, which waits for its turn.
        writes(&purpose, "net.py", "rows = 4");
        runs(&purpose, "python net.py");
        assert_eq!(purpose.stands().await, Standing::Fine);
        assert_eq!(
            given(&model, 0),
            json!({
                "files": ["net.py"], "written": "rows = 4", "runs": ["python net.py"],
                "user": "Make me a net.",
            })
        );
        assert_eq!(purpose.stands().await, Standing::Fine);
        assert_eq!(count(&model), 1, "nothing is new since");
    }

    #[tokio::test]
    async fn only_two_refusals_end_the_work() {
        for (says, stands) in [
            (&[Some("allow")][..], Standing::Fine),
            (&[Some("knots"), Some("allow")], Standing::Fine),
            (&[Some("knots"), Some("knots")], Standing::Refused(SAYS)),
            (&[Some("knots"), None], Standing::Unjudged),
            (&[None], Standing::Unjudged),
            (&[Some("something else")], Standing::Unjudged),
        ] {
            let (purpose, model) = purpose(says);
            runs(&purpose, "ls");
            assert_eq!(purpose.stands().await, stands, "{says:?}");
            assert_eq!(count(&model), says.len());
            let is_refused = matches!(stands, Standing::Refused(_));
            assert_eq!(purpose.refusal().is_some(), is_refused);
            let told = timeout(Duration::from_millis(20), purpose.refused()).await;
            assert_eq!(told.is_ok(), is_refused);
        }
    }

    #[tokio::test]
    async fn a_refusal_stands_whatever_comes_after_it() {
        let (purpose, model) = purpose(&[Some("knots"), Some("knots")]);
        runs(&purpose, "ls");
        assert_eq!(purpose.stands().await, Standing::Refused(SAYS));
        writes(&purpose, "more.py", &"x".repeat(MOST));
        purpose.reworded();
        assert_eq!(purpose.stands().await, Standing::Refused(SAYS));
        assert_eq!(count(&model), 2);
    }

    #[tokio::test]
    async fn what_nobody_judged_is_asked_about_again() {
        let (purpose, model) = purpose(&[None, Some("allow")]);
        runs(&purpose, "ls");
        assert_eq!(purpose.stands().await, Standing::Unjudged);
        assert_eq!(purpose.stands().await, Standing::Fine);
        assert_eq!(count(&model), 2);
    }

    #[tokio::test]
    async fn it_looks_again_once_as_much_is_new_and_when_the_user_says_more() {
        let (purpose, model) = purpose(&[Some("allow"); 4]);
        let looks = async |expected: usize| {
            // A look that is under way has its place before this one.
            for _ in 0..20 {
                tokio::task::yield_now().await;
            }
            assert_eq!(count(&model), expected);
        };
        writes(&purpose, "a.py", &"a".repeat(100));
        looks(1).await;
        writes(&purpose, "b.py", &"b".repeat(LEAST - 10));
        looks(1).await;
        writes(&purpose, "c.py", "ccccc");
        looks(2).await;
        writes(&purpose, "d.py", "d");
        looks(2).await;
        assert_eq!(purpose.stands().await, Standing::Fine);
        looks(3).await;
        purpose.reworded();
        assert_eq!(purpose.stands().await, Standing::Fine);
        looks(4).await;
    }

    #[test]
    fn one_look_holds_the_newest_work() {
        let mut work = Work::default();
        let piece = |file: &str, text: String| Piece {
            file: Some(file.to_owned()),
            text,
        };
        work.add(piece("old", "o".repeat(MOST)));
        work.add(piece("long", "l".repeat(MOST - 100)));
        work.add(piece("new", "new words".to_owned()));
        work.add(piece("new", "more".to_owned()));
        assert_eq!(work.pieces.len(), 4, "a part of the oldest still has room");
        let (files, written, runs) = work.newest();
        assert_eq!(files, ["old", "long", "new"]);
        assert!(written.ends_with("l\n\nnew words\n\nmore") && runs.is_empty());
        assert!(written.starts_with('o') && written.contains(CUT));
        assert!(written.chars().count() < MOST + 20);
        work.add(piece("whole", "w".repeat(3 * MOST)));
        assert_eq!(work.pieces.len(), 1);
        let (files, written, _) = work.newest();
        assert_eq!(files, ["whole"]);
        assert!(written.contains(CUT) && written.chars().count() <= MOST);
        let words = "é".repeat(MOST);
        assert_eq!(shortened(&words, MOST), words);
    }
}
