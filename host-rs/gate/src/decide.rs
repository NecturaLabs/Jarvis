//! The decision about one call, rule by rule.

use jarvis_grounding::{Side, Unsaid, amounts, named, owned, owns_effect, repeats, word_from};
use serde::Deserialize;
use serde_json::{Number, Value, json};

use crate::{
    Args, OwnerOnly, Place, Refusal, Request,
    facts::{FACTS, lists, reason},
    listing::is_printed,
    refusal::source,
    request::told,
    shown, workspace,
};

/// The argument that holds a path.
const PATH: &str = "path";
/// The origin of an earlier conversation that was read back.
const EARLIER: &str = "transcript";

/// What the gate knows of a tool, and of this call of it.
#[derive(Clone, Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Tool {
    pub name: String,
    /// Whether there is such a tool.
    pub known: bool,
    /// It changes something.
    pub side_effect: bool,
    /// All that it changes is the sandbox's, there.
    pub contained: bool,
    /// What it is given leaves the PC.
    pub sends_out: bool,
    /// The arguments that name what it acts on.
    pub targets: Vec<String>,
    /// This call acts on nothing that outside text could have named.
    pub unsteered: bool,
    /// Why this call is serious; empty when it is not.
    pub serious: String,
    /// The arguments of which the log keeps a digest.
    pub hashed: Vec<String>,
    /// The same, for this call alone.
    pub withheld: Vec<String>,
    /// The page was asked, and what this call types there is no password.
    pub typed_words: bool,
    #[serde(deserialize_with = "told")]
    pub owner_only: Option<OwnerOnly>,
}

/// Whether the user has a tool switched on.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Switch {
    Safe,
    Deny,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Profile {
    Live,
    Sandbox,
}

/// How many actions may run in a while, and whether that many did.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Room {
    pub limit: u64,
    pub window_s: Number,
    pub full: bool,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    pub class: Switch,
    pub profile: Profile,
    /// The workspace of a web chat; empty on the user's own PC.
    pub web_root: String,
    pub actions: Room,
}

/// One call, with all that decides about it.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Call {
    pub tool: Tool,
    /// As the model gave them.
    pub args: Args,
    /// With what the tool bound to them, once it has.
    #[serde(deserialize_with = "told")]
    pub bound: Option<Args>,
    /// The digest of the call as the model made it, for a line about a call that was never bound.
    pub asked: String,
    /// Where its path leads.
    #[serde(deserialize_with = "told")]
    pub place: Option<Place>,
    pub request: Request,
    pub settings: Settings,
}

/// Whether a call runs, and what the audit log keeps of that.
#[derive(Clone, Debug)]
pub struct Decision {
    /// What is said when it does not run.
    pub refusal: Option<Refusal>,
    /// Why, in a few words; the last line of the log has them too.
    pub reason: String,
    /// The lines of the log, without their time and the tool's name.
    pub lines: Vec<Value>,
}

impl Decision {
    pub fn runs(&self) -> bool {
        self.refusal.is_none()
    }

    fn refused(refusal: Refusal, event: &str, why: &str, more: &[(&str, &str)]) -> Self {
        let mut line = json!({"event": event, "reason": why});
        for (key, value) in more {
            line[key] = (*value).into();
        }
        Self {
            refusal: Some(refusal),
            reason: why.into(),
            lines: vec![line],
        }
    }

    /// Refused by a rule that reads nothing but who asked.
    fn denied(rule: &str, event: &str) -> Self {
        Self::refused(Refusal::new(rule, &[]), event, reason(rule), &[])
    }
}

/// Decides about a call. `salt` hides the words a call types into a page in its digest, and differs in
/// each process.
pub fn decide(call: &Call, salt: &[u8]) -> Decision {
    if !call.tool.known {
        return unknown(&call.tool.name);
    }
    let found = who(call);
    let found = found.or_else(|| match call.settings.class {
        Switch::Safe => steered(call),
        Switch::Deny => None,
    });
    found.unwrap_or_else(|| weighed(call, salt))
}

/// A tool there is none of. Its name goes into the log only when it is one.
fn unknown(name: &str) -> Decision {
    let rest = name.trim_start_matches(|c: char| c.is_ascii_alphabetic() || "_-".contains(c));
    let digits = rest.bytes().take_while(u8::is_ascii_digit).count();
    let end = rest[digits..].bytes();
    let is_name = name.len() <= 60
        && rest.len() < name.len()
        && digits <= 3
        && end
            .into_iter()
            .all(|c| c.is_ascii_alphabetic() || matches!(c, b'_' | b'-'));
    let named = if is_name {
        format!(" '{name}'")
    } else {
        String::new()
    };
    Decision::refused(
        Refusal::new("unanswered", &[]),
        "tool_rejected",
        &format!("unknown operation{named}"),
        &[],
    )
}

/// The rules about who asked: PC audio, a job, the sandbox.
fn who(call: &Call) -> Option<Decision> {
    let Call {
        tool,
        args,
        request,
        settings,
        ..
    } = call;
    let (tools, name) = (&FACTS.tools, &*tool.name);
    let on = settings.class == Switch::Safe;
    let sandbox = settings.profile == Profile::Sandbox;
    if request.foreign && lists(&tools.heard_never_changes, name) && !args.is_empty() {
        return Some(Decision::denied("volume", "tool_rejected"));
    }
    if !tool.serious.is_empty() {
        let rule = if request.foreign {
            Some("serious_heard")
        } else if request.overlap {
            Some("serious_overlap")
        } else if request.scheduled {
            Some("serious_scheduled")
        } else {
            None
        };
        if let Some(rule) = rule {
            return Some(Decision::denied(rule, "tool_rejected"));
        }
    }
    let contained = tool.contained && sandbox;
    let playback = lists(&tools.sandbox_playback, name) && sandbox;
    let acts = tool.side_effect && !(lists(&tools.heard_reads_bare, name) && args.is_empty());
    if on && acts && request.foreign && !request.delegated && !contained && !playback {
        return Some(Decision::denied("ungranted", "tool_denied"));
    }
    if on && sandbox && lists(&tools.sandbox_never, name) {
        return Some(Decision::denied("sandbox", "tool_denied"));
    }
    let open = tool.contained || playback || lists(&tools.sandbox_caller_reads, name);
    if on && sandbox && request.foreign && !open {
        return Some(Decision::denied("sandbox_caller", "tool_denied"));
    }
    let without_authority = request.foreign && !(request.delegated && !sandbox);
    if tool.sends_out && request.private && without_authority {
        return Some(Decision::denied("private", "tool_denied"));
    }
    None
}

/// The rules about outside text that the request read (ADR 0042). The user's words win.
pub fn steered(call: &Call) -> Option<Decision> {
    let Call {
        tool,
        args,
        request,
        settings,
        ..
    } = call;
    let first = request.first_outside.as_deref()?;
    if !tool.side_effect {
        return None;
    }
    let owner = request.owner();
    let later = tool.name == "schedule_add" && args.get("action").is_some_and(|what| what == "do");
    let before: &[Args] = request.before.get(&tool.name).map_or(&[], Vec::as_slice);
    if later && before.contains(args) {
        return None; // the very call that the request made before any outside text came in
    }
    let web = !settings.web_root.is_empty();
    let targets = if tool.unsteered {
        &[][..]
    } else {
        &tool.targets[..]
    };
    for key in targets {
        let Some(value) = args.get(key).and_then(Value::as_str) else {
            continue;
        };
        let is_path = key == PATH;
        let from = if web && is_path {
            workspace::source(value, &settings.web_root, request)
        } else {
            named_by(value, is_path, web, &owner, call)
        };
        if let Some(from) = from {
            let rule = if web {
                "web"
            } else if is_path {
                "path"
            } else {
                "target"
            };
            let more = [("arg", &**key), ("origin", from)];
            return Some(from_outside(rule, "not_grounded", from, web, &more));
        }
    }
    if later {
        return not_theirs(call, &owner, first);
    }
    let session = !(web && tool.name == "run_command")
        && tool.targets.is_empty()
        && request.heard.iter().any(|heard| heard.origin == EARLIER);
    let by_effect = lists(&FACTS.tools.by_effect, &tool.name);
    if (by_effect || session)
        && !repeats(Side::Host, args, before, &owner)
        && !owns_effect(Side::Host, args, &owner)
        && !follows_a_look(call)
    {
        let from = if by_effect { first } else { EARLIER };
        let rule = if web { "web" } else { "effect" };
        return Some(from_outside(
            rule,
            "after_outside",
            from,
            web,
            &[("origin", from)],
        ));
    }
    None
}

fn from_outside(rule: &str, why: &str, from: &str, web: bool, more: &[(&str, &str)]) -> Decision {
    let refusal = Refusal {
        source: from.into(),
        category: if web { "target".into() } else { String::new() },
        ..Refusal::new(rule, &[("source", source(from))])
    };
    Decision::refused(refusal, "tool_rejected", reason(why), more)
}

/// Where the text came from that names a target the user did not.
fn named_by<'a>(
    value: &str,
    is_path: bool,
    web: bool,
    owner: &str,
    call: &'a Call,
) -> Option<&'a str> {
    let request = &call.request;
    let unsaid = Unsaid::new(Side::Host, value, owner);
    let printed = is_path && is_printed(value, &request.printed);
    let heard = request.heard.iter();
    let texts: Vec<_> = heard
        .map(|heard| match printed {
            true => heard.besides(value, call.place.as_ref()),
            false => &heard.text,
        })
        .collect();
    if let Some(at) = unsaid.first_in(&texts) {
        return Some(&request.heard[at].origin);
    }
    // What it no longer keeps may have named it. Jarvis Web has a rule of its own for its files.
    let lost = request.lost.first().filter(|_| !web);
    lost.filter(|_| !named(value, owner, is_path))
        .map(String::as_str)
}

/// Whether a call goes a small step after a look at the very thing it changes: "turn it down" needs the
/// volume there is now. The user's own words must have asked, no other outside text may be in the
/// request, and that of the look may hold none of the numbers.
fn follows_a_look(call: &Call) -> bool {
    let Call {
        tool,
        args,
        request,
        ..
    } = call;
    let Some(step) = FACTS.tools.after_a_look.get(&tool.name) else {
        return false;
    };
    let mut others = request.outside.iter().filter(|at| **at != step.look);
    let is_alone = others.all(|origin| lists(&FACTS.origins.remembered, origin));
    let asked = !request.scheduled && !request.owner().trim().is_empty();
    // What steered a request before it began is noted without its text.
    let is_read = !request.heard.is_empty() && request.heard.iter().all(|at| !at.text.is_empty());
    let is_small = args
        .get(&step.number)
        .and_then(Value::as_i64)
        .is_some_and(|by| by.unsigned_abs() <= step.most);
    let mut set = args.iter().chain(call.bound.iter().flatten());
    is_alone
        && asked
        && is_read
        && is_small
        && request.lost.is_empty()
        && set.all(|(name, value)| {
            // The volume there is now is what the look is for.
            let number = value.as_i64().map(i64::unsigned_abs);
            name == "current"
                || number.is_some_and(|number| {
                    let mut heard = request.heard.iter();
                    !heard.any(|heard| holds(&heard.text, number))
                })
        })
}

/// Whether a text may hold a number, however it is written: the digits are compared, and a digit that
/// is no ASCII one counts as any.
fn holds(text: &str, number: u64) -> bool {
    text.chars().any(|one| one.is_numeric() && !one.is_ascii())
        || text
            .split(|one: char| !one.is_ascii_digit())
            .filter(|digits| !digits.is_empty())
            .any(|digits| digits.parse() == Ok(number))
        || i64::try_from(number).is_ok_and(|number| {
            let said = amounts(Side::Host, text);
            said.contains(&number) || said.contains(&-number)
        })
}

/// Refuses a request for later that is not in the user's words, as it would act on its own.
fn not_theirs(call: &Call, owner: &str, first: &str) -> Option<Decision> {
    let request = &call.request;
    let text = match call.args.get("text") {
        Some(Value::String(text)) => text.clone(),
        Some(other) => shown::text(other),
        None => String::new(),
    };
    if owned(Side::Host, &text, owner, false) {
        return None;
    }
    let texts: Vec<_> = request.heard.iter().map(|heard| &heard.text).collect();
    if let Some(at) = word_from(Side::Host, &text, owner, &texts) {
        let from = &*request.heard[at].origin;
        let more = [("arg", "text"), ("origin", from)];
        return Some(from_outside("target", "not_grounded", from, false, &more));
    }
    let refusal = Refusal::new("later", &[("source", source(first))]);
    let why = reason("after_outside");
    Some(Decision::refused(
        refusal,
        "tool_rejected",
        why,
        &[("origin", first)],
    ))
}

/// The switch, what only the user may do, and how many actions may run, with the line of the log that
/// every call gets which came this far.
fn weighed(call: &Call, salt: &[u8]) -> Decision {
    let Call {
        tool,
        args,
        request,
        settings,
        ..
    } = call;
    let on = settings.class == Switch::Safe;
    let contained = request.foreign && tool.contained && settings.profile == Profile::Sandbox;
    let mut refusal = (!on).then(|| Refusal::new("switched_off", &[]));
    let mut lines = vec![];
    let mut why = if on { "class safe" } else { "class deny" }.to_owned();
    if let Some(because) = tool.owner_only.as_ref().filter(|_| on)
        && let Some(said) = because.refuses(request, contained)
    {
        let web = !settings.web_root.is_empty();
        let kept: String = said
            .chars()
            .take(jarvis_grounding::COMPARED.audited)
            .collect();
        let event = if web { "tool_blocked" } else { "tool_failed" };
        lines.push(json!({"event": event, "action": call.asked, "error": kept}));
        refusal = Some(Refusal {
            text: format!("Refused: {said}"),
            category: if web { "denied".into() } else { String::new() },
            ..Refusal::default()
        });
        why = said;
    }
    let args = call.bound.as_ref().unwrap_or(args);
    let digest = shown::digest(&tool.name, args, salt);
    let mut line = json!({
        "event": "tool_call",
        "args": shown::kept(tool, args),
        "action": digest,
        "verdict": if on { "run" } else { "deny" },
        "reason": if on { "class safe" } else { "class deny" },
    });
    if refusal.is_some() {
        line["not_run"] = true.into();
    }
    if !tool.serious.is_empty() {
        line["serious"] = tool.serious.clone().into();
    }
    if contained {
        line["contained"] = true.into();
    }
    lines.push(line);
    if refusal.is_none() && tool.side_effect && settings.actions.full {
        let Room {
            limit, window_s, ..
        } = &settings.actions;
        lines.push(json!({
            "event": "action_limit", "action": digest, "limit": limit, "window_s": window_s,
        }));
        refusal = Some(limited(*limit, window_s));
        why = "action_limit".into();
    }
    Decision {
        refusal,
        reason: why,
        lines,
    }
}

/// Why an action does not run that had no place among those of a while.
pub fn limited(limit: u64, window: &Number) -> Refusal {
    let with = [("limit", &*limit.to_string()), ("span", &span(window))];
    Refusal::new("limit", &with)
}

/// A while as it is said: "10 minutes", "45 seconds".
fn span(window: &Number) -> String {
    let window = window.as_f64().unwrap_or_default();
    let (count, unit) = if window >= 60.0 {
        (window / 60.0, "minute")
    } else {
        (window, "second")
    };
    let count = count.round_ties_even();
    let more = if count == 1.0 { "" } else { "s" };
    format!("{count} {unit}{more}")
}
