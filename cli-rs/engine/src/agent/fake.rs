//! A program around the engine that allows everything, so a refusal can only be the engine's own.
use super::*;
use crate::{Clock, Model, Settings, Store, Tools, Workspace};
use std::{any::Any, cell::RefCell, collections::VecDeque, path::PathBuf, rc::Rc};

/// What a test can change while a request runs, also from inside an answer.
#[derive(Default)]
pub struct World {
    pub signed_out: AtomicBool,
    pub no_access: AtomicBool,
    pub edit_denied: AtomicBool,
    pub commands_blocked: AtomicBool,
    pub no_documents: AtomicBool,
    pub no_linter: AtomicBool,
    pub repeats: AtomicBool,
    pub cancel: AtomicBool,
    /// Every request for the model, and every tool call that reached the program.
    pub asked: RefCell<Vec<Value>>,
    pub ran: RefCell<Vec<(String, Value)>>,
    /// Every request for a summary that `Fake::notes` answered.
    pub noted: RefCell<Vec<Value>>,
    pub saved: RefCell<Vec<Value>>,
    /// Each checkpoint, with how many replies and tool calls came before it.
    pub kept: RefCell<Vec<(usize, usize, Value)>>,
}
type Script = VecDeque<Result<Value, ModelError>>;
/// Called with each tool call, for its result.
type Runs = Box<dyn FnMut(&World, &str, &Value) -> Value>;

pub struct Fake {
    pub world: Rc<World>,
    pub conv: Conversation,
    /// Answers every request for a summary, apart from the script.
    pub notes: Option<Value>,
    pub script: RefCell<Script>,
    pub runs: Runs,
    pub settings: Settings,
    pub now: f64,
    /// Called while the engine waits to try again.
    pub paused: Option<Box<dyn Fn()>>,
}

pub fn say(text: &str) -> Value {
    json!({"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":text}}]})
}
pub fn calls(names: &[(&str, Value)]) -> Value {
    let calls: Vec<_> = names
        .iter()
        .enumerate()
        .map(|(n, (name, args))| {
            json!({"id":format!("c{n}"),"type":"function",
                "function":{"name":name,"arguments":args.to_string()}})
        })
        .collect();
    json!({"choices":[{"finish_reason":"tool_calls","message":{"role":"assistant","content":"","tool_calls":calls}}]})
}

/// Everything the terminal can do.
pub fn everything() -> Abilities {
    Abilities {
        channel: "test".into(),
        unlimited: true,
        waits: true,
        asks: true,
        auto_edits: true,
        changes_mode: true,
        saves_notes: true,
        reads_notes: true,
        documents: true,
        serves_sites: true,
        pictures: true,
        lints: true,
        cites: true,
        streams: true,
        progress: true,
        outside: "web".into(),
        ..Abilities::default()
    }
}

/// A chat whose model gives these answers in turn.
pub fn chat(answers: Vec<Value>) -> (Runtime<Fake>, Rc<World>) {
    let world = Rc::new(World::default());
    let fake = Fake {
        world: world.clone(),
        conv: Conversation::new(std::path::Path::new("."), "low", 0.0),
        notes: None,
        script: RefCell::new(answers.into_iter().map(Ok).collect()),
        runs: Box::new(|_, _, _| json!({"ok":true,"text":"Done.","started":true})),
        settings: Settings::default(),
        now: 1000.0,
        paused: None,
    };
    let mut rt = Runtime::new(fake, everything(), "ask", "low");
    // A name the user chose, so no call asks for one.
    rt.host.conv.meta["title"] = json!("Named");
    (rt, world)
}

/// Answers each question with what the test decides.
pub struct Person<F>(pub F, pub Vec<Value>);
impl<F: FnMut(&Value) -> &'static str> Interaction for Person<F> {
    fn emit(&mut self, event: Value) {
        self.1.push(event);
    }
    fn approve(&mut self, request: Value) -> String {
        (self.0)(&request).into()
    }
}
pub fn person<F: FnMut(&Value) -> &'static str>(answer: F) -> Person<F> {
    Person(answer, vec![])
}

fn is(flag: &AtomicBool) -> bool {
    flag.load(Ordering::Acquire)
}

impl Host for Fake {
    fn settings(&self) -> Settings {
        self.settings.clone()
    }
    fn active(&self) -> bool {
        !is(&self.world.signed_out)
    }
}
impl Model for Fake {
    fn complete(
        &self,
        body: Value,
        _cancel: &AtomicBool,
        delta: &mut dyn FnMut(Value),
        _timeout: Duration,
    ) -> Result<Value, ModelError> {
        if let Some(notes) = &self.notes
            && body["messages"][0]["content"]
                .as_str()
                .is_some_and(|text| text.starts_with("Write the notes"))
        {
            self.world.noted.borrow_mut().push(body);
            return Ok(notes.clone());
        }
        self.world.asked.borrow_mut().push(body);
        let answer = self
            .script
            .borrow_mut()
            .pop_front()
            .unwrap_or_else(|| Ok(say("Out of answers.")))?;
        delta(answer["choices"][0]["message"].clone());
        Ok(answer)
    }
}
impl Tools for Fake {
    fn available(&self, _name: &str) -> bool {
        true
    }
    fn execute(
        &mut self,
        call: Call<'_>,
        _cancel: &AtomicBool,
        _approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<Value> {
        let seen = (call.name.to_owned(), call.args.clone());
        self.world.ran.borrow_mut().push(seen);
        Ok((self.runs)(&self.world, call.name, call.args))
    }
    fn built(&mut self, _output: &str) {}
    fn read_page(
        &mut self,
        args: &Value,
        _cancel: &AtomicBool,
        _searches: &mut SearchLimits,
    ) -> Value {
        let seen = ("web_read".to_owned(), args.clone());
        self.world.ran.borrow_mut().push(seen);
        (self.runs)(&self.world, "web_read", args)
    }
    fn read_results(
        &self,
        _found: &str,
        _query: &str,
        _count: usize,
        _cancel: &AtomicBool,
    ) -> Vec<(String, String)> {
        vec![]
    }
}
impl Workspace for Fake {
    fn access(&self) -> bool {
        true
    }
    fn allowed(&self) -> bool {
        !is(&self.world.no_access)
    }
    fn set_mode(&mut self, _mode: &str) {}
    fn begin_turn(&mut self) {}
    fn user_words(&mut self, _words: &str) {}
    fn begin_message(&mut self) {}
    fn set_timeout(&mut self, _command: Duration, _longest: Duration) {}
    fn revisit_inspections(&mut self) {}
    fn finish_turn(&mut self, _interrupted: bool) -> Result<()> {
        Ok(())
    }
    fn edit_denied(&self) -> bool {
        is(&self.world.edit_denied)
    }
    fn commands_blocked(&self) -> bool {
        is(&self.world.commands_blocked)
    }
    fn repeats(&self, _name: &str) -> bool {
        is(&self.world.repeats)
    }
    fn unrestricted(&self, _name: &str) -> bool {
        false
    }
    fn automatic_file_command(&self, _args: &Value) -> bool {
        false
    }
    fn named_outside(&self, value: &str, outside: &[String]) -> bool {
        outside.iter().any(|text| text.contains(value))
    }
    fn document_allowed(&self, args: &Value, outside: &[String]) -> bool {
        let output = args["output"].as_str().unwrap_or_default();
        !is(&self.world.no_documents) && !self.named_outside(output, outside)
    }
    fn has_linter(&self, _path: &str) -> bool {
        !is(&self.world.no_linter)
    }
    fn starts_project(&self, _path: &str) -> bool {
        false
    }
    fn revision_key(&self, path: &str) -> Option<String> {
        Some(path.to_owned())
    }
    fn shown_args(&self, args: &Value) -> Value {
        args.clone()
    }
    fn recovery(&self) -> Value {
        Value::Null
    }
    fn interrupted_changes(&self) -> String {
        String::new()
    }
    fn preferences(&self) -> Value {
        Value::Null
    }
    fn saved_notes(&self) -> String {
        String::new()
    }
    fn remember(&mut self, _args: &Value, _seen: &[String]) -> Value {
        json!({"ok":true,"text":"Saved."})
    }
    fn has_scratch(&self) -> bool {
        false
    }
    fn stage_attachment(&self, _original: &Original) -> Option<String> {
        None
    }
    fn persist_output(&self, _call: &str, _text: &str) -> Option<PathBuf> {
        None
    }
}
impl Store for Fake {
    fn conversation(&self) -> &Conversation {
        &self.conv
    }
    fn conversation_mut(&mut self) -> &mut Conversation {
        &mut self.conv
    }
    fn retained(&self) -> bool {
        true
    }
    fn verify_revision(&self) -> Result<()> {
        Ok(())
    }
    fn save(&mut self) -> Result<()> {
        Ok(())
    }
    fn save_turn(&mut self, _media: &[Original]) -> Result<()> {
        let last = self.conv.turns().last().cloned();
        self.world.saved.borrow_mut().extend(last);
        Ok(())
    }
    fn checkpoint(&mut self, state: Value) {
        let world = &self.world;
        let before = (world.asked.borrow().len(), world.ran.borrow().len());
        world.kept.borrow_mut().push((before.0, before.1, state));
    }
    fn compact_lease(&self) -> Result<Box<dyn Any>> {
        Ok(Box::new(()))
    }
    fn check_compaction_claim(&self, _input: &str) -> Result<bool> {
        Ok(true)
    }
    fn record_compaction_attempt(&self, _input: &str) -> Result<()> {
        Ok(())
    }
    fn backup_for_compaction(&self) -> Result<()> {
        Ok(())
    }
    fn audit(&self, _event: &Value) -> Result<()> {
        Ok(())
    }
}
impl Clock for Fake {
    fn now(&self) -> f64 {
        self.now
    }
    fn retry_pause(&self, _tries: u32) -> Duration {
        if let Some(paused) = &self.paused {
            paused();
        }
        Duration::ZERO
    }
}
