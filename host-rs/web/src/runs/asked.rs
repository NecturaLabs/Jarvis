//! What the Python server asks about the requests that are kept here, while it still answers a page or a
//! computer itself. `webchat/program_line.py` is its side.
//!
//! Each question comes with a socket. The answer is a line of JSON on it, and never waits for the Python
//! server. What is held meanwhile, a turn of the model or an account's files, is free again once that
//! end of the socket closes.

use std::sync::Arc;

use serde::Deserialize;
use serde_json::{Value, json};
use tokio::{
    io::{AsyncReadExt as _, AsyncWriteExt as _},
    net::UnixStream,
    task::block_in_place,
};

use super::{
    life::Life,
    line::{Asked, Refused},
};
use crate::link::FromPython;

#[derive(Deserialize)]
#[serde(tag = "what", rename_all = "snake_case")]
enum Question {
    /// How many run and wait, and the account's own place.
    Line {
        profile: String,
    },
    /// Whether the account has a request, or changes its files.
    Holds {
        profile: String,
    },
    /// A turn of the model for a call that no page follows.
    Claim {
        profile: String,
    },
    /// The account's files, for one change while no request of it runs.
    Edit {
        profile: String,
    },
    /// Ends what the account runs, and forgets what waits when that `clears`.
    StopProfile {
        profile: String,
        clears: bool,
    },
    EndSession {
        profile: String,
        session: String,
    },
    /// The request that runs, as a page that opens is told of it.
    Run {
        profile: String,
    },
    /// The chats that are not kept yet.
    Chats {
        profile: String,
    },
    /// What runs and waits in a chat.
    Chat {
        profile: String,
        chat: String,
    },
    /// Sets everything aside for a restart.
    Drain,
}

fn why(refused: &Refused) -> Value {
    json!({"why": match refused {
        Refused::Stopped => "stopped",
        Refused::Draining => "restarting",
        Refused::Elsewhere(_) | Refused::Busy => "busy",
    }})
}

async fn say(socket: &mut UnixStream, answer: &Value) {
    // It may be gone by now.
    let _ = socket
        .write_all((answer.to_string() + "\n").as_bytes())
        .await;
}

/// Waits until the other end closes: it says nothing.
async fn closes(socket: &mut UnixStream) {
    let _ = socket.read(&mut [0]).await;
}

impl Life {
    pub async fn tell(self: Arc<Self>, (asked, mut socket): FromPython) {
        let Ok(asked) = serde_json::from_slice(&asked) else {
            return; // the end of the socket says that there is no answer
        };
        let answer = match asked {
            Question::Line { profile } => {
                let line = self.line.shown(&profile);
                json!({
                    "slots": line.slots,
                    "running": line.running,
                    "waiting": line.waiting,
                    "place": line.place,
                    "mine_running": line.is_running,
                    "last": self.last(&profile),
                })
            }
            Question::Holds { profile } => self.line.holds(&profile).into(),
            Question::Claim { profile } => return self.lend_turn(profile, socket).await,
            Question::Edit { profile } => match self.line.edit(&profile) {
                Ok(kept) => {
                    say(&mut socket, &json!({})).await;
                    closes(&mut socket).await;
                    drop(kept); // before the socket, whose end says so
                    return;
                }
                Err(refused) => why(&refused),
            },
            Question::StopProfile { profile, clears } => {
                block_in_place(|| {
                    if clears {
                        self.queues.clear(&profile);
                    }
                    self.stop_profile(&profile);
                });
                Value::Null
            }
            Question::EndSession { profile, session } => {
                block_in_place(|| self.end_session(&profile, &session));
                Value::Null
            }
            Question::Run { profile } => {
                let run = self.run_of(&profile, None);
                run.map(|run| run.feed.info()).into()
            }
            Question::Chats { profile } => block_in_place(|| self.unsaved(&profile)),
            Question::Chat { profile, chat } => self.going_on(&profile, &chat).await,
            Question::Drain => self.drain().await.into(),
        };
        say(&mut socket, &answer).await;
    }

    async fn lend_turn(&self, profile: String, mut socket: UnixStream) {
        let asked = Asked {
            profile,
            ..Asked::default()
        };
        let ticket = match self.line.admit(asked, false).await {
            Ok(ticket) => ticket,
            Err(refused) => return say(&mut socket, &why(&refused)).await,
        };
        let seated = tokio::select! {
            seated = ticket.seat(|_| ()) => seated,
            () = closes(&mut socket) => return, // it left while it waited
        };
        match seated {
            Ok(()) => {
                say(&mut socket, &json!({})).await;
                closes(&mut socket).await;
            }
            Err(refused) => say(&mut socket, &why(&refused)).await,
        }
        drop(ticket);
    }
}
