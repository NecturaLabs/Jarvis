//! What a request may do besides its tools, and what the program around the engine can show.

/// Everything is off by default. A program switches on what it supports.
#[derive(Clone, Debug, Default, serde::Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Abilities {
    /// What the instructions call this kind of chat. Nothing is decided by it.
    pub channel: String,
    /// The user's system, as the instructions name it.
    pub os: String,
    /// Whom the instructions work for, as the engine's own reminders say it: "the user" unless named.
    pub person: String,
    /// What `Settings` says about steps, calls and time does not end a request.
    pub unlimited: bool,
    /// Keep trying while the model answers others, and longer after a lost connection.
    pub waits: bool,
    /// When something in the background ends after an answer, a new turn begins by itself.
    pub wakes: bool,
    /// Somebody is there to answer: a question with choices, or whether an edit was meant.
    pub asks: bool,
    /// Nobody is there to approve an edit, so one the user asked for runs in Ask mode too.
    pub unattended: bool,
    /// The mode that accepts edits exists here.
    pub auto_edits: bool,
    pub changes_mode: bool,
    pub saves_notes: bool,
    pub reads_notes: bool,
    pub documents: bool,
    /// Serve a page of the project on this computer.
    pub serves_sites: bool,
    /// A command may name the port of its server, for the tools beside the engine to open.
    pub live_apps: bool,
    /// The user can send pictures, and the model sees what a preview shows.
    pub pictures: bool,
    /// Code written in a request goes through the project's linter before the answer. For a computer
    /// that has the user's own tools: in an empty sandbox the model would go looking for one.
    pub lints: bool,
    /// An answer names its sources.
    pub cites: bool,
    /// The model's reply arrives in parts.
    pub streams: bool,
    /// Show each phase, the words between calls and every call in detail.
    pub progress: bool,
    /// Tell when a call starts, and keep a list of the calls with the saved turn.
    pub activity: bool,
    /// Tell each step whole: a call with its arguments, its result, the thinking before an answer, a
    /// summary with its sizes and how full the window is.
    pub steps: bool,
    /// Whoever reads the answer sees what ran before it and how that ended, so the claims of an answer
    /// are not checked against it.
    pub shown: bool,
    /// Show the answer while it is written. Each part replaces what was shown from a position on.
    pub drafts: bool,
    /// Say the answer sentence by sentence while it is written, and nothing twice.
    pub speaks: bool,
    /// What a file or a command says names no target either: only the user does, or a list of files.
    pub strict_targets: bool,
    /// The user's words were heard, so they may not be what the user said.
    pub hears: bool,
    /// What an answer in another language than English ends with when an action did not go through.
    /// The checks of what an answer claims read English only.
    pub status: Option<Status>,
    /// Hand out the request's state at each step (`Store::checkpoint`).
    pub checkpoints: bool,
    /// What a saved turn calls the text from outside that it read: one lowercase word.
    pub outside: String,
}

/// Sentences on actions that did not go through, in the language of the answers.
#[derive(Clone, Debug, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Status {
    /// It is not known whether one did.
    pub maybe: String,
    /// Some did and some did not.
    pub not_all: String,
    pub undone: String,
}
