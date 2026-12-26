//! Whether an edit or a command of the engine may begin.

use std::{collections::HashMap, sync::Arc};

use jarvis_contracts::TEXTS;
use serde_json::{Map, Value, json};
use tokio::task::{Id, JoinSet};

use super::{
    super::{
        network::Network,
        rooms::{Key, Rooms},
    },
    actions::Actions,
    allowed::Allowed,
    beside::enough,
    kept::Kept,
    lookups::Lookups,
    purpose::{Purpose, Standing},
    reads::UNCHECKED,
};

type Object = Map<String, Value>;

/// The engine asks one at a time.
const MOST: usize = 4;
const RUN: &str = "run_command";
const FULL: &str = TEXTS.at("command").at("full").words();

/// More questions are open than an engine ever asks at once, or one has this name.
#[derive(Debug, PartialEq)]
pub struct Refused;

/// Who decides, for one request.
pub struct Decides {
    pub allowed: Arc<Allowed>,
    pub actions: Arc<Actions>,
    pub lookups: Arc<Lookups>,
    pub network: Arc<Network>,
    /// The commands that go on beside chats, and this one.
    pub rooms: Arc<Rooms>,
    pub key: Key,
    /// Why no command may run, if so.
    pub no_command: Option<&'static str>,
    /// Judges what is built. None: nobody does.
    pub purpose: Option<Arc<Purpose>>,
}

/// The questions under way.
pub struct Checks {
    decides: Arc<Decides>,
    kept: Kept,
    open: JoinSet<Value>,
    /// The question of each task.
    asked: HashMap<Id, String>,
}

fn no(text: &str, reason: &str) -> Value {
    json!({"ok": false, "text": text, "reason": reason})
}

impl Decides {
    /// A yes only once the action has its place.
    async fn answer(&self, kept: &Kept, name: &str, args: &Object) -> Value {
        if ![RUN, "write_file"].contains(&name) {
            return no(UNCHECKED, "incomplete"); // A name of the sandbox's choosing reaches no log.
        }
        if let Some(says) = self.refusal() {
            return no(says, "blocked");
        }
        if let Some(why) = self.no_command.filter(|_| name == RUN) {
            return no(why, "blocked");
        }
        if let Some(why) = self.network.is_worked_out().filter(|_| name == RUN) {
            return no(&why, "blocked");
        }
        if name == RUN
            && (args.get("background") == Some(&true.into()) || args.contains_key("port"))
            && !self.rooms.has_room(&self.key)
        {
            return no(FULL, "blocked");
        }
        if let Some(why) = enough(&self.lookups, kept, name).await {
            return no(why, "blocked"); // The model need not read the user's words for this.
        }
        let allowed = self.allowed.answer(name, args);
        if allowed["ok"] != true {
            return allowed;
        }
        if let Some(why) = enough(&self.lookups, kept, name).await {
            return no(why, "blocked"); // Others looked up meanwhile.
        }
        if let Some(why) = kept.takes(&self.actions, name).await {
            return no(&why, "action_limit");
        }
        if let Some(says) = self.refusal() {
            return no(says, "blocked"); // It came meanwhile.
        }
        if name == RUN {
            let command = args.get("command").and_then(Value::as_str);
            self.network.runs(command.unwrap_or_default());
        }
        if let Some(purpose) = &self.purpose {
            purpose.takes(name, args); // The work goes on meanwhile.
        }
        allowed
    }

    fn refusal(&self) -> Option<&'static str> {
        self.purpose.as_ref()?.refusal()
    }
}

async fn next(
    open: &mut JoinSet<Value>,
    asked: &mut HashMap<Id, String>,
) -> Option<(String, Value)> {
    let (task, answer) = match open.join_next_with_id().await? {
        Ok(done) => done,
        // The engine waits for a word, whatever became of the check.
        Err(error) => (error.id(), no(UNCHECKED, "incomplete")),
    };
    Some((asked.remove(&task).unwrap_or_default(), answer))
}

impl Checks {
    pub fn new(decides: Decides, kept: Kept) -> Self {
        Self {
            decides: decides.into(),
            kept,
            open: JoinSet::new(),
            asked: HashMap::new(),
        }
    }

    pub fn allowed(&self) -> &Allowed {
        &self.decides.allowed
    }

    /// The user said more. What was allowed so far was for the words before.
    pub fn added(&self, words: &[String]) {
        self.decides.network.reworded();
        if let Some(purpose) = &self.decides.purpose {
            purpose.reworded();
        }
        for words in words {
            self.decides.allowed.added(words);
        }
    }

    /// Lets no command out to the web any more, also none that had its yes.
    pub fn shut(&self) {
        self.decides.network.shut();
    }

    /// Lets no command begin any more, while others go on beside the chat.
    pub fn rests(&self) {
        self.decides.network.rests();
    }

    /// How all that was built stands. Where nobody judges it, it is fine.
    pub fn stands(&self) -> impl Future<Output = Standing> + use<> {
        let purpose = self.decides.purpose.clone();
        async move {
            match purpose {
                Some(purpose) => purpose.stands().await,
                None => Standing::Fine,
            }
        }
    }

    /// Returns once what was built is refused, and never where nobody judges it.
    pub fn refused(&self) -> impl Future<Output = ()> + use<> {
        let purpose = self.decides.purpose.clone();
        async move {
            match purpose {
                Some(purpose) => purpose.refused().await,
                None => std::future::pending().await,
            }
        }
    }

    /// Puts a question. `next` gives the answer.
    pub fn begin(&mut self, question: String, name: String, args: Object) -> Result<(), Refused> {
        if self.asked.len() >= MOST || self.asked.values().any(|open| *open == question) {
            return Err(Refused);
        }
        let (decides, kept) = (self.decides.clone(), self.kept.clone());
        let task = async move { decides.answer(&kept, &name, &args).await };
        let task = self.open.spawn(task);
        self.asked.insert(task.id(), question);
        Ok(())
    }

    /// The next answer with its question. None: no question is open.
    pub async fn next(&mut self) -> Option<(String, Value)> {
        next(&mut self.open, &mut self.asked).await
    }

    /// Decides nothing any more, and keeps for the chat's next request whether the work is done.
    pub async fn end(&mut self, is_complete: bool) {
        self.open.shutdown().await;
        self.asked.clear();
        self.decides.allowed.ended(is_complete).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn each_question_has_its_own_answer_and_a_check_that_breaks_is_a_no() {
        let (mut open, mut asked) = (JoinSet::new(), HashMap::new());
        for n in 0..MOST {
            let check = open.spawn(async move {
                assert_ne!(n, 1, "this check breaks");
                json!({"ok": true, "of": n})
            });
            asked.insert(check.id(), n);
        }
        let mut asked = asked
            .into_iter()
            .map(|(id, n)| (id, n.to_string()))
            .collect();
        let mut answers = HashMap::new();
        while let Some((question, answer)) = next(&mut open, &mut asked).await {
            answers.insert(question, answer);
        }
        assert!(asked.is_empty());
        assert_eq!(answers.remove("1"), Some(no(UNCHECKED, "incomplete")));
        assert_eq!(answers.len(), MOST - 1);
        for (question, answer) in answers {
            assert_eq!(answer["of"].to_string(), question);
        }
    }
}
