//! Whether a call runs, and what the audit log keeps of it. `jarvis-gate` decides.
//! Here is what it must know, what a call binds once it may run, and the place that an action takes.

use std::{
    fs::DirBuilder,
    io,
    os::unix::fs::DirBuilderExt as _,
    panic::{AssertUnwindSafe, catch_unwind},
    path::{Path, PathBuf},
};

use jarvis_gate::{Args, Call, Place, Profile, Room, Settings, Switch, Tool, decide, digest, kept};
use jarvis_operations::Operation;
use jarvis_records::{actions::Actions, bytes};
use jarvis_settings::folders::real;
use jarvis_system::inside::Inside;
use serde_json::{Value, json};

use crate::{
    audit::Audit,
    tool::{Asked, Done, Facts, Failed, Group, How, Moment, audited, reported},
};

/// What a refusal of the gate says when no group could tell whether a call is serious.
const UNCHECKED: &str = "its check failed";

/// The rules of a request: the settings, and how much was done lately.
pub struct Rules {
    is_sandbox: bool,
    actions: Actions,
    state: Inside,
    home: PathBuf,
    salt: Vec<u8>,
}

/// A call that may run, with what it acts on bound to its arguments.
#[derive(Clone, Debug)]
pub struct Ready {
    pub args: Args,
    pub digest: String,
}

/// A call that does not run.
pub struct Refused {
    pub done: Box<Done>,
    /// It was let through and could not be made ready. True when it was asked too early.
    pub unbound: Option<bool>,
}

impl From<Done> for Refused {
    fn from(done: Done) -> Self {
        Self {
            done: done.into(),
            unbound: None,
        }
    }
}

impl Rules {
    /// Of the settings of a mode. Jarvis's folder is made when it is missing.
    pub fn of(values: &Value, place: &jarvis_services::Place) -> io::Result<Self> {
        let state = Path::new(&place.state);
        DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(state)?;
        Ok(Self {
            is_sandbox: place.sandbox,
            actions: Actions::of(&values["boundaries"]),
            state: Inside::root(state)?,
            home: place.home().into(),
            salt: bytes::random::<32>().map_err(io::Error::other)?.to_vec(),
        })
    }

    /// The identity of one exact call.
    pub fn digest(&self, tool: &str, args: &Args) -> String {
        digest(tool, args, &self.salt)
    }

    /// Whether a call counts as the user's own, as all that it changes is the sandbox's.
    pub fn contains(&self, tool: &Operation, moment: &Moment) -> bool {
        self.is_sandbox && tool.contained && moment.request.foreign
    }

    /// Decides about a call that was asked for as `asked_for`, and makes it ready.
    pub fn decided(
        &self,
        asked: &Asked<'_>,
        group: &dyn Group,
        asked_for: &str,
        audit: &Audit<'_>,
    ) -> Result<Ready, Refused> {
        let op = asked.tool;
        let facts = caught(|| group.facts(asked)).unwrap_or_else(|_| Facts {
            serious: UNCHECKED.into(),
            // Nobody knows which of them the log may hold.
            withheld: asked.args.keys().cloned().collect(),
            ..Facts::default()
        });
        let tool = tool_of(asked, facts);
        let limits = self.actions.limits();
        let call = Call {
            place: self.place(asked),
            args: asked.args.clone(),
            bound: None,
            asked: String::new(),
            request: (*asked.moment.request).clone(),
            settings: Settings {
                // One that the settings switch off is not offered, and so never comes here.
                class: Switch::Safe,
                profile: if self.is_sandbox {
                    Profile::Sandbox
                } else {
                    Profile::Live
                },
                web_root: String::new(),
                actions: Room {
                    limit: limits["limit"].as_u64().unwrap_or_default(),
                    window_s: limits["window_s"].as_number().cloned().unwrap_or(0.into()),
                    full: op.side_effect && self.actions.is_full(&self.state),
                },
            },
            tool,
        };
        let decision = decide(&call, &self.salt);
        let runs = decision.runs();
        let refusal = decision.refusal.map(|refusal| Done {
            spoken: refusal.spoken,
            ..Done::not(refusal.text, &refusal.category)
        });
        let first = decision.lines.first().cloned().unwrap_or_default();
        if first["event"] != "tool_call" {
            let mut line = json!({"op": op.name});
            for name in ["reason", "arg", "origin"] {
                if let Some(value) = first.get(name) {
                    line[name] = value.clone();
                }
            }
            audit.record(first["event"].as_str().unwrap_or("tool_rejected"), line);
            return Err(refusal.unwrap_or_else(|| Done::not("", "")).into());
        }
        let is_full = decision.lines.len() > 1;
        let mut held: Option<Refused> = match (runs, is_full) {
            (false, false) => refusal.clone().map(Refused::from),
            _ => None,
        };
        let mut args = asked.args.clone();
        if held.is_none() && op.prepares {
            match caught(|| group.prepare(asked)) {
                Ok(bound) => args = bound,
                Err(failed) => {
                    held = Some(Refused {
                        unbound: Some(failed.how == How::Nudged),
                        done: self
                            .failed(
                                &failed,
                                &done_by(&failed, asked, group),
                                asked,
                                asked_for,
                                audit,
                            )
                            .into(),
                    });
                }
            }
        }
        let digest = self.digest(&op.name, &args);
        let mut line = json!({
            "op": op.name,
            "args": logged(op, group, &args, call.tool.withheld),
            "action": digest,
            "verdict": first["verdict"],
            "reason": first["reason"],
        });
        if held.is_some() {
            line["not_run"] = true.into();
        }
        for name in ["serious", "contained"] {
            if let Some(value) = first.get(name) {
                line[name] = value.clone();
            }
        }
        audit.record("tool_call", line);
        if let Some(held) = held {
            return Err(held);
        }
        if is_full {
            return Err(self.full(&op.name, &digest, audit).into());
        }
        Ok(Ready { args, digest })
    }

    /// Runs a call that may, and says what it brought. An action takes its place right before.
    pub fn run(
        &self,
        asked: &Asked<'_>,
        group: &dyn Group,
        ready: &Ready,
        audit: &Audit<'_>,
    ) -> (Done, bool) {
        if asked.tool.side_effect && !self.actions.take(&self.state) {
            return (self.full(&asked.tool.name, &ready.digest, audit), false);
        }
        match caught(|| group.run(asked)) {
            Ok(done) => (done, true),
            Err(mut failed) => {
                // It may have done it before it broke, so nobody is told that it did not. What it was may
                // hold words from outside, and a tool that broke does not say so.
                let broke = failed.how == How::Broken && asked.tool.side_effect;
                if broke {
                    failed.how = How::Uncertain;
                }
                let what = if broke {
                    String::new()
                } else {
                    done_by(&failed, asked, group)
                };
                let said = self.failed(&failed, &what, asked, &ready.digest, audit);
                (said, false)
            }
        }
    }

    /// Keeps what a call that ran brought: its text only where the tool allows that.
    pub fn ran(
        &self,
        asked: &Asked<'_>,
        group: &dyn Group,
        ready: &Ready,
        done: &Done,
        audit: &Audit<'_>,
    ) {
        let mut line = json!({"op": asked.tool.name, "action": ready.digest, "ok": done.is_ok});
        if asked.tool.audit_text {
            let text = jarvis_secrets::masked(&group.kept(&done.text));
            line["text"] = audited(&text).into();
        } else {
            line["text_sha256"] = bytes::hex(&bytes::sha256(done.text.as_bytes())).into();
            line["chars"] = done.text.chars().count().into();
        }
        if let Some((name, words)) = &done.picture {
            line["picture"] = (**name).into();
            line["caption"] = (**words).into();
        }
        if done.has_acted {
            line["acted"] = true.into();
        }
        audit.record("tool_result", line);
    }

    fn failed(
        &self,
        failed: &Failed,
        what: &str,
        asked: &Asked<'_>,
        digest: &str,
        audit: &Audit<'_>,
    ) -> Done {
        let told = reported(failed, what);
        let (field, words) = told.field;
        let line = json!({"op": asked.tool.name, "action": digest, field: words});
        audit.record(told.event, line);
        told.done
    }

    fn full(&self, tool: &str, digest: &str, audit: &Audit<'_>) -> Done {
        let mut line = json!({"op": tool, "action": digest});
        for (name, value) in self.actions.limits() {
            line[name] = value;
        }
        audit.record("action_limit", line);
        let refusal = self.actions.refusal();
        Done {
            spoken: refusal.spoken,
            ..Done::not(refusal.text, "")
        }
    }

    /// Where the path of a call leads.
    fn place(&self, asked: &Asked<'_>) -> Option<Place> {
        let path = asked.args.get("path")?.as_str()?.trim();
        let entries = asked
            .moment
            .request
            .heard
            .iter()
            .flat_map(|heard| &heard.entries);
        let root = entries
            .map(|entry| &*entry.namespace)
            .find(|root| !root.is_empty());
        let named = match path.strip_prefix('~') {
            Some("") => self.home.clone(),
            Some(rest) => self.home.join(rest.strip_prefix('/')?),
            None => path.into(),
        };
        let whole = match root {
            Some(root) => Path::new(root).join(named),
            None if named.is_absolute() => named,
            None => return None,
        };
        Some(Place {
            root: root.unwrap_or_default().into(),
            at: real(&whole).to_str()?.into(),
        })
    }
}

/// A tool as the gate takes it, with what is known of this call alone.
fn tool_of(asked: &Asked<'_>, facts: Facts) -> Tool {
    let op = asked.tool;
    let mut free = asked.args.clone();
    jarvis_secrets::typed::untyped(&op.name, &mut free);
    Tool {
        name: op.name.clone(),
        known: true,
        side_effect: op.side_effect,
        contained: op.contained,
        sends_out: op.sends_out,
        targets: op
            .target_arguments()
            .into_iter()
            .map(str::to_owned)
            .collect(),
        unsteered: facts.is_unsteered,
        serious: facts.serious,
        hashed: op.hashed.clone(),
        withheld: facts.withheld,
        typed_words: jarvis_secrets::typed::types(&op.name) && free == *asked.args,
        owner_only: None,
    }
}

/// Why a call of Jarvis Web does not run that text of others may have steered, with the event and its line
/// for the audit log. `root` is the user's folder there.
pub fn steered(asked: &Asked<'_>, group: &dyn Group, root: &str) -> Option<(Done, String, Value)> {
    let facts = caught(|| group.facts(asked)).unwrap_or_default();
    let call = Call {
        tool: tool_of(asked, facts),
        args: asked.args.clone(),
        bound: None,
        asked: String::new(),
        place: None,
        request: (*asked.moment.request).clone(),
        settings: Settings {
            class: Switch::Safe,
            profile: Profile::Live,
            web_root: root.into(),
            actions: Room {
                limit: 0,
                window_s: 0.into(),
                full: false,
            },
        },
    };
    let decision = jarvis_gate::steered(&call)?;
    let refusal = decision.refusal?;
    let mut line = json!({"op": asked.tool.name});
    let first = decision.lines.first().cloned().unwrap_or_default();
    for name in ["reason", "arg", "origin"] {
        if let Some(value) = first.get(name) {
            line[name] = value.clone();
        }
    }
    let event = first["event"]
        .as_str()
        .unwrap_or("tool_rejected")
        .to_owned();
    Some((Done::not(refusal.text, &refusal.category), event, line))
}

/// The arguments of a call as the audit log keeps them. `withheld` are those that its group named before
/// it was bound (`audit_args` in `jarvis/failures.py`).
pub fn logged(tool: &Operation, group: &dyn Group, args: &Args, mut withheld: Vec<String>) -> Args {
    let mut free = args.clone();
    jarvis_secrets::typed::untyped(&tool.name, &mut free);
    withheld.extend(group.withheld(&tool.name, args));
    let tool = Tool {
        name: tool.name.clone(),
        hashed: tool.hashed.clone(),
        withheld,
        typed_words: jarvis_secrets::typed::types(&tool.name) && free == *args,
        ..Tool::default()
    };
    kept(&tool, args)
}

/// A fault of a tool ends its call alone.
pub fn caught<T>(run: impl FnOnce() -> Result<T, Failed>) -> Result<T, Failed> {
    catch_unwind(AssertUnwindSafe(run))
        .unwrap_or_else(|_| Err(Failed::new(How::Broken, "PanicException")))
}

/// What a call was to do. It may have to be asked for, and only what may have been done is told with it.
fn done_by(failed: &Failed, asked: &Asked<'_>, group: &dyn Group) -> String {
    match failed.how {
        How::Uncertain => group.summary(asked),
        _ => String::new(),
    }
}
