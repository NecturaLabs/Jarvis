//! Sums a chat up because its user asked: `/compact`, by the engine and so by the rules of the terminal
//! client. Automatic summaries are the same code within a request.
//!
//! The engine gets no tool and no instructions, and the chat's transcript nothing: a summary is no exchange.

use std::{
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use jarvis_model::spent::Spent;
use jarvis_program::log::{Event as Log, Level};
use serde_json::{Value, json};
use tokio::sync::{mpsc, watch};

use super::{
    Ends, How, PROTOCOL, Replied, Server, TurnAsked, TurnEnd, TurnEvent, Turns, Waits, Why, ended,
    is_set, reads,
    start::{self, Start},
    workspace,
};
use crate::engine::{
    calls::{Calls, Told},
    chat,
    childlog::{ChildLog, Speaker},
    lines::{self, Line},
    sandbox::Engine,
    tools::Object,
};

/// What one summary takes at most in calls: each reads as much as fits, and is asked again once.
const MOST_CALLS: usize = 1000;

/// Ends with an empty reply. Its `stats` say whether the chat was summed up (`compacted`), and with how many
/// tokens it began and ended (`before`, `after`).
pub async fn sums_up(
    server: &Server,
    asked: &TurnAsked,
    focus: &str,
    events: mpsc::Sender<TurnEvent>,
    turns: Arc<dyn Turns>,
    stop: watch::Receiver<bool>,
) -> TurnEnd {
    let mut end = TurnEnd::from(How::Stopped { memory: None });
    let done = talk(server, asked, focus, &events, turns, stop, &mut end).await;
    end.how = match done {
        Ok(stats) => How::Reply(Box::new(Replied {
            stats,
            ..Replied::default()
        })),
        Err(Ends::Stopped) => How::Stopped { memory: None },
        Err(Ends::Failed(why)) => How::Failed { why, memory: None },
    };
    end
}

async fn talk(
    server: &Server,
    asked: &TurnAsked,
    focus: &str,
    events: &mpsc::Sender<TurnEvent>,
    turns: Arc<dyn Turns>,
    stop: watch::Receiver<bool>,
    end: &mut TurnEnd,
) -> Result<Object, Ends> {
    let (chat, folded) = asked.chat().map_err(|error| workspace(&error))?;
    let prepared = server.programs.engine(asked, Vec::new()).await;
    let prepared = prepared.map_err(|error| workspace(&error))?;
    let speaker = Speaker {
        program: "jarvis-engine",
        request: asked.logged.clone(),
        account: asked.account.clone(),
        modules: None,
    };
    let (log, said) = ChildLog::new(speaker).map_err(|error| workspace(&error.into()))?;
    let engine = prepared.start(said).await;
    let engine = engine.map_err(|error| workspace(&error.into()))?;
    let (told, model_said) = mpsc::unbounded_channel();
    let (waiting, _waits) = mpsc::unbounded_channel();
    let turns = Arc::new(Waits {
        turns,
        told: waiting,
        waited: Mutex::default(),
        held: watch::Sender::new(None),
    });
    let began = Instant::now();
    let mut talk = Talk {
        engine,
        calls: Calls::new(server.model.clone(), turns.clone(), told),
        turns,
        model_said,
        events,
        request: &asked.request,
        asked: 0,
        ends: began + Duration::from_secs_f64(start::longest_s(&server.limits)),
        sizes: Object::new(),
    };
    let budgets = start::Budgets::of(&server.limits);
    let line = Start {
        request: &asked.request,
        logged: &asked.logged,
        session: &asked.session,
        words: Vec::new(),
        beside: Vec::new(),
        pictures: &[],
        effort: start::starts_at(&asked.effort, false),
        timezone: &asked.timezone,
        window: start::window(asked.window),
        sees: false,
        shell_s: server.limits.shell_s,
        chat: &chat,
        known: &asked.known,
        compact: Some(focus),
        background_s: None,
        news: Vec::new(),
        shut: &prepared.shut,
        resume: None,
    };
    let hello = json!({"type": "hello", "versions": [PROTOCOL], "log_level": server.log_level});
    let line = line.line(&budgets, &Object::new());
    let finish = talk.until_finish(&[hello, line], stop).await;
    talk.calls.close().await;
    let has_ended = talk.engine.end().await;
    if !has_ended {
        super::rooms::stays_behind();
    }
    log.close().await;
    ended(began.elapsed());
    let finish = finish?;
    if finish.chat.is_object() {
        end.known = Some(chat::known(&finish.chat));
    }
    if finish.outcome != "completed" {
        let words = "A chat could not be summed up";
        Log::new(Level::Warning, "web.compact.failed", words)
            .request(&asked.logged)
            .write();
        return Err(Ends::Failed(Why::Model));
    }
    let mut stats = talk.sizes;
    end.summary = reads::summed(&finish.chat, &chat, folded).filter(|_| finish.compacted);
    stats.insert("compacted".to_owned(), end.summary.is_some().into());
    Ok(stats)
}

struct Talk<'a> {
    engine: Engine,
    calls: Arc<Calls>,
    turns: Arc<Waits>,
    model_said: mpsc::UnboundedReceiver<Told>,
    events: &'a mpsc::Sender<TurnEvent>,
    request: &'a str,
    /// How many calls to the model it asked for.
    asked: usize,
    /// When it is out of time, the waiting for the model not counted.
    ends: Instant,
    /// The tokens of the chat before and after.
    sizes: Object,
}

impl Talk<'_> {
    async fn write(&mut self, line: &Value) -> Result<(), Ends> {
        let line = format!("{line}\n");
        let written = self.engine.input.write(line.as_bytes()).await;
        written.map_err(|_| Ends::Failed(Why::Model))
    }

    async fn until_finish(
        &mut self,
        begins: &[Value],
        mut stop: watch::Receiver<bool>,
    ) -> Result<lines::Finish, Ends> {
        for line in begins {
            self.write(line).await?;
        }
        let turns = self.turns.clone();
        let held = turns.is_held_too_long();
        tokio::pin!(held);
        loop {
            self.engine.output.until(self.ends + turns.waited());
            tokio::select! {
                biased;
                () = is_set(&mut stop) => return Err(Ends::Stopped),
                () = &mut held => return Err(Ends::Failed(Why::Model)),
                Some(told) = self.model_said.recv() => self.answered(told).await?,
                line = self.engine.output.next() => {
                    let Ok(Some(line)) = line else {
                        return Err(Ends::Failed(Why::Model));
                    };
                    let line = lines::read(&line, self.request, false);
                    let line = line.map_err(|_| Ends::Failed(Why::Workspace))?;
                    if let Some(finish) = self.reads(line)? {
                        return Ok(finish);
                    }
                }
            }
        }
    }

    async fn answered(&mut self, told: Told) -> Result<(), Ends> {
        match told {
            Told::Spent(spent) => self.spends(spent).await,
            Told::Answered { id, said, .. } => {
                if let Ok(answer) = &said {
                    self.spends(Spent::read(&answer["usage"])).await?;
                }
                self.write(&reads::model_said(self.request, id, &said))
                    .await
            }
        }
    }

    async fn spends(&self, spent: Spent) -> Result<(), Ends> {
        let told = self.events.send(TurnEvent::Spent(spent)).await;
        told.map_err(|_| Ends::Stopped)
    }

    /// Does what a line asks for. A summary needs the model and nothing else.
    fn reads(&mut self, line: Option<Line>) -> Result<Option<lines::Finish>, Ends> {
        match line {
            Some(Line::ModelCall {
                id,
                body,
                timeout_ms,
            }) if self.asked < MOST_CALLS => {
                self.asked += 1;
                let patience = match timeout_ms {
                    0 => Duration::MAX,
                    limit => Duration::from_millis(limit),
                };
                let asked = self.calls.ask(&id, body.into(), patience);
                asked.map_err(|_| Ends::Failed(Why::Workspace))?;
            }
            Some(Line::Cancel { id }) => self.calls.cancel(&id),
            Some(Line::Event { event }) => {
                if event.get("type").is_some_and(|it| it == "compacted") {
                    for name in ["before", "after"] {
                        let size = event.get(name).and_then(Value::as_u64);
                        self.sizes.insert(name.to_owned(), size.into());
                    }
                }
            }
            Some(Line::Finish(finish)) => return Ok(Some(*finish)),
            None | Some(Line::Audit { .. } | Line::Checkpoint { .. } | Line::Alive {}) => {}
            Some(_) => return Err(Ends::Failed(Why::Workspace)),
        }
        Ok(None)
    }
}
