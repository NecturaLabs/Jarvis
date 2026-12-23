//! `switch_model` and `switch_profile`: the model moves Jarvis between its modes, and between live and
//! the sandbox. Only for the user's own request.
//!
//! `jarvis-services` makes the switch, as for `jarvisctl`. Python is asked back under the locks: whether
//! the voice service is in a request, and to take its own mark back once requests may begin again.

use std::path::Path;

use jarvis_gate::{OwnerOnly, Request, remembered};
use jarvis_grounding::{Side, owns_effect};
use jarvis_local::auditlog::{AuditLog, Rules};
use jarvis_program::log::{Event, Level};
use jarvis_services::{
    Mode, Place,
    lifecycle::Talk,
    mode::By,
    profiles, sentence,
    switching::{self, Asker, Switcher},
    trouble,
};
use jarvis_settings::folders::Folders;
use jarvis_system::scope::Stop;
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Map, Value, json};
use tokio::runtime::Handle;

use crate::{Asks, Back};

const MODEL: &str = "switch_model";
const PROFILE: &str = "switch_profile";

pub fn knows(name: &str) -> bool {
    [MODEL, PROFILE].contains(&name)
}

/// The Jarvis that switches, and whose request it is. A request that is not told may switch nothing.
#[derive(Deserialize)]
struct Setting {
    /// The Python its units are started with, and where programs are looked for.
    python: String,
    search: String,
    sandbox: bool,
    request: Option<Request>,
    /// Its settings, for the model alone.
    #[serde(default)]
    values: Map<String, Value>,
}

#[derive(Deserialize)]
struct ToMode {
    mode: String,
}

#[derive(Deserialize)]
struct ToProfile {
    profile: String,
}

fn from<T: DeserializeOwned>(value: Value) -> Option<T> {
    serde_json::from_value(value).ok()
}

/// Does one call, and nothing when Python must. A switch of the model takes minutes when it loads.
pub fn call(
    name: &str,
    args: Value,
    setting: Value,
    stop: &Stop,
    asks: &Asks<'_>,
) -> Option<Value> {
    let setting: Setting = from(setting)?;
    let mut place = Place::new(
        &Folders::of_user()?,
        setting.sandbox,
        Path::new(&setting.python),
    )?;
    place.search = setting.search.clone().into();
    match name {
        MODEL => model(&place, from(args)?, &setting, stop, asks),
        PROFILE => Some(profile(
            &place,
            &from(args)?,
            setting.request.as_ref(),
            asks.request,
        )),
        _ => None,
    }
}

fn model(
    place: &Place,
    args: ToMode,
    setting: &Setting,
    stop: &Stop,
    asks: &Asks<'_>,
) -> Option<Value> {
    let error = |why: String| Some(json!({"done": {"error": why}}));
    let Some(to) = Mode::named(&args.mode) else {
        return error(sentence("switch_no_mode", &[("to", args.mode)]));
    };
    let owns = |request: &Request| !request.scheduled && (!request.foreign || request.delegated);
    if !setting.request.as_ref().is_some_and(owns) {
        return error(sentence("switch_not_owner", &[]));
    }
    if place.sandbox {
        return error(sentence("switch_sandbox", &[]));
    }
    if !switching::knows_server(place, &setting.values) {
        return None;
    }
    let mut asker = Python { asks, stop };
    let done = Switcher::new(place, &setting.values, &mut asker).switch(to, By::Model);
    match done {
        Ok(done) if done.stopped => error(sentence("switch_stopped", &[])),
        Ok(done) => error(done.error.unwrap_or_default()),
        Err(why) => error(trouble(&why, &format!("{}/mode.json", place.state))),
    }
}

/// Python, which waits for the call and shows its lines.
struct Python<'a> {
    asks: &'a Asks<'a>,
    stop: &'a Stop,
}

fn warned(what: &'static str) {
    Event::new(Level::Warning, "tools.switch", what).write();
}

impl Python<'_> {
    /// Its answer. Without one it is gone.
    fn asked(&self, what: &str) -> Option<bool> {
        let asked = self.asks.ask("own", json!({"what": what}));
        match Handle::current().block_on(asked) {
            Some(Back::Own(yes)) => Some(yes),
            _ => None,
        }
    }
}

impl Talk for Python<'_> {
    fn line(&mut self, line: &str) {
        self.asks
            .tell(json!({"type": "started", "text": line, "note": ""}));
    }

    /// What systemd says stays out of the program's log, which takes fixed words only.
    fn warn(&mut self, _line: &str) {
        warned("Systemd could not do what a switch needs");
    }
}

impl Asker for Python<'_> {
    fn busy(&mut self) -> bool {
        self.asked("busy").unwrap_or(true)
    }

    fn stopped(&self) -> bool {
        self.stop.is_set()
    }

    fn freed(&mut self) {
        self.asked("hold");
    }

    fn audit(&mut self, event: &str, about: Map<String, Value>) {
        let event = json!({"type": "own", "what": "audit", "event": event, "about": about});
        self.asks.tell(event);
    }
}

fn profile(place: &Place, args: &ToProfile, request: Option<&Request>, id: &str) -> Value {
    let failed = |kind: &str, text: String| json!({"failed": {"kind": kind, "text": text}});
    let known = [profiles::LIVE, profiles::SANDBOX];
    let Some(to) = known.into_iter().find(|one| *one == args.profile) else {
        return failed("operation", sentence("profile_failed", &[]));
    };
    let owner = OwnerOnly {
        action: "switch profiles".into(),
        allow_delegated: false,
        allow_scheduled: false,
        allow_overlap: false,
        // Text of earlier turns does not refuse it: voice and chat share one session. The user's words
        // must name the profile all the same.
        allowed_outside: Some(remembered()),
    };
    let Some(request) = request else {
        return failed("operation", sentence("profile_failed", &[]));
    };
    if let Some(why) = owner.refuses(request, false) {
        return failed("refused", why);
    }
    let about = [("to", to.to_owned())];
    let named = Map::from_iter([("profile".to_owned(), to.into())]);
    if !owns_effect(Side::Host, &named, &request.owner()) {
        // Stored text, such as a persona or a note, reaches the model in a later request of the user's
        // that never asked for this.
        return failed("refused", sentence("profile_not_named", &about));
    }
    if to == profiles::chosen(place) {
        return json!({"done": {"text": sentence("profile_same", &about), "spoken": ""}});
    }
    let mut audit = |state: &Path, event: &Value| {
        let mut event = event.clone();
        if !id.is_empty() {
            event["request_id"] = id.into();
        }
        let rules = Rules::default();
        if (AuditLog { state, rules }).record(&event).is_err() {
            warned("The switch of the profile could not be written to an audit log");
        }
    };
    let chosen = profiles::choose(place, to, "tool", &mut audit).is_ok();
    if !chosen || profiles::leave_note(place).is_err() {
        return failed("operation", sentence("profile_failed", &[]));
    }
    let text = sentence("profile_switched", &about);
    json!({"done": {"text": text, "spoken": sentence("profile_spoken", &about)}})
}
