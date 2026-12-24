//! The calls of the model, each decided here and told to the engine with what it brought.

use std::{collections::HashSet, sync::LazyLock, time::Duration};

use jarvis_contracts::EFFORTS;
use jarvis_gate::{Args, Heard, printed_paths, read_path, unprinted};
use jarvis_operations::{Operation, groups};
use jarvis_program::words::{fill, line};
use jarvis_tools_web::text::cut_inert;
use serde_json::{Map, Value, json};

use crate::{
    audit::Audit,
    call::brought,
    gate::{Ready, Refused, Rules, logged},
    limits::{Limits, Thinking},
    setup::Setup,
    start::part,
    tool::{Asked, Desk, Done, Failed, Group, How, Moment, Reference, is_trusted, prefix},
    turn::{PICTURE, Turn, found_above},
};

pub const THINKS: &str = "think_harder";
pub(crate) const SWITCHES: &str = "switch_model";
/// Calls that look nothing up and change nothing.
const NO_LOOK_UPS: [&str; 3] = [THINKS, SWITCHES, "stay_quiet"];
const READS_FILE: &str = "read_file";
/// Those whose results name paths that Jarvis printed.
const PRINTS_PATHS: [&str; 3] = ["list_dir", "search_files", "artifact_list"];
/// Answers in a row that may bring nothing new.
const MOST_IDLE: u64 = 12;
/// What the model gets at least to answer in, and once something was done.
const LEAST_S: f64 = 1.0;
const LEAST_AFTER_S: f64 = 15.0;
/// For how many parts of a longer piece a request gets the time they took, and how much for one.
const MOST_PARTS: u64 = 16;
const LONGEST_PART: Duration = Duration::from_secs(60);
/// In place of a limit on look-ups.
const ANY: u64 = 1_000_000;

static SAID: LazyLock<Value> = LazyLock::new(|| {
    let replies: Value = serde_json::from_str(jarvis_contracts::REPLIES).expect("they are JSON");
    replies["calls"].clone()
});
static REQUEST: LazyLock<Value> = LazyLock::new(|| {
    let texts: Value = serde_json::from_str(include_str!("../../../contracts/texts.json"))
        .expect("the texts are JSON");
    texts["request"].clone()
});
static ORIGINS: LazyLock<Value> = LazyLock::new(|| {
    let gate: Value = serde_json::from_str(include_str!("../../../contracts/gate.json"))
        .expect("the gate's facts are JSON");
    gate["origins"].clone()
});

/// What a call is answered, by its name in `calls` of `contracts/replies.json`.
pub(crate) fn said(name: &str) -> &'static str {
    SAID[name].as_str().unwrap_or_default()
}

/// The origins of a list of `contracts/gate.json`.
pub(crate) fn origins(list: &str) -> Vec<&'static str> {
    let list = ORIGINS[list].as_array().into_iter().flatten();
    list.filter_map(Value::as_str).collect()
}

/// Whether text from there is private to the user.
pub(crate) fn is_private(origin: &str) -> bool {
    is_among("private", origin)
}

fn is_among(list: &str, origin: &str) -> bool {
    let list = ORIGINS[list].as_array();
    list.is_some_and(|list| list.iter().any(|one| one == origin))
}

fn stopped() -> Done {
    Done::not(said("stopped"), "cancelled")
}

/// A call that the engine wants done.
#[derive(Clone, Debug)]
pub struct Wanted {
    /// Its number for the engine, and its name in the conversation.
    pub id: String,
    pub call: String,
    pub name: String,
    pub args: Args,
}

/// What became of a decided call.
pub enum Admitted {
    /// It does not run, and that is its result.
    Not(Done),
    Runs(Ready, Moment),
}

/// What a result is for the engine.
pub struct Told {
    pub result: Map<String, Value>,
    /// As the model reads it.
    pub read: String,
    /// As the transcript keeps it, and whose words it is.
    pub kept: String,
    pub is_ok: bool,
    pub origin: String,
}

/// In place of the group of a tool that nothing here does yet.
struct NoGroup;

impl Group for NoGroup {
    fn has(&self, _: &str) -> bool {
        false
    }

    fn run(&self, _: &Asked<'_>) -> Result<Done, Failed> {
        Err(Failed::new(How::Broken, "nothing does it"))
    }
}

/// What does the calls of a request.
pub struct Calls<'a> {
    pub setup: &'a Setup,
    pub groups: &'a [Box<dyn Group>],
    pub desk: &'a Desk,
    pub rules: &'a Rules,
    pub audit: &'a Audit<'a>,
    /// Puts Jarvis in a mode, or says why not.
    pub switch: &'a (dyn Fn(&str) -> Result<(), String> + Sync),
    /// It was in another mode before, so this one stays.
    pub has_switched: bool,
}

impl Calls<'_> {
    fn limits(&self) -> &Limits {
        &self.setup.limits
    }

    pub fn tool(&self, name: &str) -> Option<&Operation> {
        self.setup.tools.iter().find(|tool| tool.name == name)
    }

    fn group(&self, name: &str) -> Option<&dyn Group> {
        let group = self.groups.iter().find(|group| group.has(name));
        group
            .map(Box::as_ref)
            .filter(|group| group.is_offered(name))
    }

    /// The arguments of a call that the engine refused, as the audit log keeps them.
    pub fn logged(&self, name: &str, args: &Args) -> Args {
        let group = self.groups.iter().find(|group| group.has(name));
        let group = group.map_or(&NoGroup as &dyn Group, Box::as_ref);
        self.tool(name)
            .map_or_else(Args::new, |tool| logged(tool, group, args, Vec::new()))
    }

    /// The arguments with which a call that was `cut` runs after all.
    pub fn start_of(&self, turn: &mut Turn, name: &str, cut: &str) -> Option<Args> {
        self.tool(name).filter(|tool| tool.runs_cut)?;
        let args = self.group(name)?.start_of(self.desk, name, cut)?;
        turn.cut = name.into();
        self.audit
            .record("call_cut", json!({"op": name, "kept": true}));
        Some(args)
    }

    /// Decides a call. The engine counted it and checked its arguments.
    pub fn admit(&self, turn: &mut Turn, wanted: &Wanted) -> Admitted {
        if let Some(over) = self.over(turn) {
            return Admitted::Not(over);
        }
        if wanted.name == SWITCHES
            && let Some(refused) = self.no_switch(turn, &wanted.args)
        {
            if !refused.is_ok {
                let line = json!({"op": SWITCHES, "reason": refused.text});
                self.audit.record("tool_rejected", line);
            }
            return Admitted::Not(refused);
        }
        match self.decided(turn, wanted) {
            Ok((ready, moment)) => Admitted::Runs(ready, moment),
            Err(done) => Admitted::Not(*done),
        }
    }

    /// Holds the request to its limits, whatever the engine counted.
    fn over(&self, turn: &mut Turn) -> Option<Done> {
        if self.desk.stop.is_set() {
            return Some(stopped());
        }
        turn.calls += 1;
        let limits = self.limits();
        let deeper = if turn.is_thorough { limits.deeper() } else { 0 };
        if turn.calls > limits.max_tool_calls + turn.parts + deeper {
            self.audit
                .record("tool_budget", json!({"limit": limits.max_tool_calls}));
            let words = REQUEST["no_more_calls"].as_str().unwrap_or_default();
            return Some(Done::not(words, ""));
        }
        (turn.left() < 0.0).then(|| Done::not(said("no_time"), "timeout"))
    }

    /// Why a mode cannot be asked for at all.
    fn no_switch(&self, turn: &Turn, args: &Args) -> Option<Done> {
        let to = args.get("mode").and_then(Value::as_str).unwrap_or_default();
        let (request, mode) = (&turn.request, self.setup.mode.name());
        if (request.foreign && !request.delegated) || request.scheduled {
            return Some(Done::not(said("switch_only_owner"), ""));
        }
        if self.has_switched || to == mode {
            return Some(Done::of(fill(said("switched"), &[("mode", mode)])));
        }
        turn.has_tried
            .then(|| Done::not(said("switch_too_late"), ""))
    }

    fn decided(&self, turn: &mut Turn, wanted: &Wanted) -> Result<(Ready, Moment), Box<Done>> {
        let name = &*wanted.name;
        let no_such = || {
            Box::new(Done::not(
                REQUEST["no_such_tool"].as_str().unwrap_or_default(),
                "",
            ))
        };
        let Some(tool) = self.tool(name) else {
            let named = if jarvis_secrets::is_plain_name(name) {
                format!("unknown operation '{name}'")
            } else {
                "unknown operation".into()
            };
            self.audit
                .record("tool_denied", json!({"op": name, "reason": named}));
            return Err(no_such());
        };
        let args = tool.check(&Value::Object(wanted.args.clone()));
        let args = args.map_err(|why| {
            self.audit
                .record("tool_rejected", json!({"op": name, "reason": why}));
            Box::new(Done::not(
                line(prefix(2), &why, said("fix_arguments")),
                "invalid",
            ))
        })?;
        self.clamped(tool, &wanted.args, &args);
        let group = self.group(name);
        let own = groups(&self.setup.tools).into_iter();
        let own = own.map(|group| (group.name, group.tools));
        let own = own
            .into_iter()
            .find(|(_, tools)| tools.iter().any(|one| one == name));
        let place = own.map_or("core", |(name, _)| name);
        let is_there = turn.is_plain || place == "core" || turn.offered.contains(place);
        let is_away = self.limits().is_routed && !is_there;
        let Some(group) = group.filter(|_| !is_away) else {
            self.audit
                .record("tool_not_offered", json!({"op": name, "group": place}));
            return Err(match group {
                None => no_such(),
                Some(_) => {
                    let with = [("tool", name), ("group", place)];
                    Box::new(Done::not(fill(said("not_loaded"), &with), ""))
                }
            });
        };
        let asked_for = self.rules.digest(name, &args);
        if let Some(again) = self.known(turn, tool, group, &args, &asked_for) {
            return Err(again.into());
        }
        turn.seen.insert(asked_for.clone());
        let mut moment = turn.moment(false);
        moment.is_contained = self.rules.contains(tool, &moment);
        let asked = Asked {
            tool,
            args: &args,
            moment: &moment,
            desk: self.desk,
        };
        let decided = self.rules.decided(&asked, group, &asked_for, self.audit);
        let ready = decided.map_err(|Refused { done, unbound }| {
            if let Some(is_nudge) = unbound {
                turn.unbind(&asked_for, is_nudge);
            }
            done
        })?;
        if tool.side_effect {
            // Before any outside text, the user's request asked for it.
            turn.request().ran(name, args);
        }
        Ok((ready, moment))
    }

    /// Notes each amount that was brought to an end of its range.
    fn clamped(&self, tool: &Operation, given: &Args, args: &Args) {
        let mut moved = Map::new();
        for name in &tool.clamped {
            if let (Some(given), Some(used)) = (given.get(name), args.get(name))
                && given.as_f64() != used.as_f64()
            {
                moved.insert(name.clone(), json!([given, used]));
            }
        }
        if !moved.is_empty() {
            self.audit
                .record("tool_clamped", json!({"op": tool.name, "args": moved}));
        }
    }

    /// Points the model to what the conversation has already, once for each call.
    fn known(
        &self,
        turn: &mut Turn,
        tool: &Operation,
        group: &dyn Group,
        args: &Args,
        digest: &str,
    ) -> Option<Done> {
        if turn.reminded.contains(digest) {
            return None;
        }
        let stays = turn.remembered.calls.contains(digest) && group.stays(&tool.name, args);
        let (event, words) = if stays {
            ("tool_remembered", "made_earlier")
        } else {
            let wanted = group.looks_for(&tool.name, args)?;
            found_above(&wanted, &turn.remembered.words)
                .then_some(("tool_found_above", "found_above"))?
        };
        turn.reminded.insert(digest.into());
        let args = logged(tool, group, args, Vec::new());
        self.audit
            .record(event, json!({"op": tool.name, "args": args}));
        Some(Done::not(said(words), ""))
    }

    /// Runs a call that may, on whatever thread, and says what it brought.
    pub fn run(&self, wanted: &Wanted, ready: &Ready, moment: &Moment) -> (Done, bool) {
        let both = self.tool(&wanted.name).zip(self.group(&wanted.name));
        let (Some((tool, group)), false) = (both, self.desk.stop.is_set()) else {
            return (stopped(), true);
        };
        let asked = Asked {
            tool,
            args: &ready.args,
            moment,
            desk: self.desk,
        };
        self.rules.run(&asked, group, ready, self.audit)
    }

    /// Notes what a call brought, and says it to the engine. None: the request goes on in another mode.
    pub fn ran(
        &self,
        turn: &mut Turn,
        wanted: &Wanted,
        ran: Option<(&Ready, &Moment)>,
        mut done: Done,
        switched: &mut String,
    ) -> Option<Told> {
        let name = &*wanted.name;
        let tool = self.tool(name);
        let group = self.group(name);
        let asked = ran
            .zip(tool)
            .zip(group)
            .map(|(((ready, moment), tool), group)| {
                let asked = Asked {
                    tool,
                    args: &ready.args,
                    moment,
                    desk: self.desk,
                };
                self.rules.ran(&asked, group, ready, &done, self.audit);
                (asked, group)
            });
        turn.limit += done.waited;
        if done.has_sounded && turn.parts < MOST_PARTS {
            // The request goes on to the next part, while this one is heard. It takes none of its calls.
            turn.parts += 1;
            turn.limit += turn.asked.elapsed().min(LONGEST_PART);
        }
        if name == SWITCHES && done.is_ok && !done.mode.is_empty() {
            match (self.switch)(&done.mode) {
                Ok(()) => {
                    *switched = done.mode;
                    return None;
                }
                Err(why) => {
                    let with = [("why", &*why), ("mode", self.setup.mode.name())];
                    done = Done::not(fill(said("not_switched"), &with), "");
                }
            }
        }
        if name == THINKS {
            done = self.thinks_harder(turn, done);
        }
        let was_quick = !turn.is_thorough;
        self.deepens(turn, tool.filter(|_| done.is_ok), &wanted.args);
        let first = asked.is_some() && done.is_ok;
        let essentials = tool.filter(|_| first).map_or("", |tool| &*tool.first_note);
        let is_new = !essentials.is_empty() && turn.introduced.insert(name.into());
        let mut note = String::new();
        let was_cut = tool.filter(|_| turn.cut == name);
        let part = was_cut.map(|tool| part(tool, self.limits().reply_tokens, done.is_ok));
        if part.is_some() {
            turn.cut.clear();
        }
        let part = part.unwrap_or_default();
        for words in [&*done.note, if is_new { essentials } else { "" }, &part] {
            if !words.is_empty() {
                note += &format!("\n{words}");
            }
        }
        if self.setup.sees && !done.looks.is_empty() {
            looks_hard(self.audit, turn, self.limits());
            if let Some(now) = &turn.thinking {
                done.effort = now.effort.into();
            }
        }
        let (result, read, note) = self.told(turn, wanted, &done, note, group);
        let kept = format!("{}{note}", done.text);
        let mut told = Told {
            result,
            read,
            kept,
            is_ok: done.is_ok,
            origin: done.origin.clone(),
        };
        if let Some((asked, group)) = asked {
            group.delivered(&asked, &told.read);
        }
        if let Some(tool) = tool.filter(|_| !NO_LOOK_UPS.contains(&name)) {
            turn.count(name, &wanted.args, tool.side_effect, &done);
        }
        turn.forgets |= done.forgets;
        if self.goes_nowhere(turn, wanted, &done) {
            told.result.insert("last".into(), true.into());
        }
        let more = self.more(turn, was_quick && turn.is_thorough, done.waited);
        if let Some(more) = more {
            told.result.insert("more".into(), more);
        }
        if self.may_repeat(turn, wanted) {
            told.result.insert("retry".into(), true.into());
        }
        if done.is_quiet {
            let words = line(prefix(2), said("quiet_overruled"), said("tell_owner"));
            told.result.insert("quiet".into(), words.into());
        }
        Some(told)
    }

    /// Raises how hard the model thinks for the rest of the request. It never thinks less than before.
    fn thinks_harder(&self, turn: &mut Turn, done: Done) -> Done {
        let (done, level) = thinks_harder(done, &self.limits().raised, turn.thinking.as_ref());
        if let Some(level) = level {
            raises(self.audit, turn, &level, None);
        }
        done
    }

    /// Gives the user's own request the limits of a thorough look, once a call asked for one.
    fn deepens(&self, turn: &mut Turn, tool: Option<&Operation>, args: &Args) {
        let asks = tool.is_some_and(|tool| tool.deepens)
            && args.get("depth").is_some_and(|depth| depth == "thorough");
        if !asks || turn.request.foreign || turn.is_thorough {
            return;
        }
        let limits = self.limits();
        turn.is_thorough = true;
        let more = (limits.thorough_seconds - limits.max_seconds).max(0.0);
        turn.limit += Duration::from_secs_f64(more);
        let lookups = limits.thorough_lookups;
        self.audit.record(
            "research_deepened",
            json!({"lookups": lookups, "seconds": limits.thorough_seconds}),
        );
    }

    /// The result as the engine takes it. What the model reads of it is noted for the calls to come.
    fn told(
        &self,
        turn: &mut Turn,
        wanted: &Wanted,
        done: &Done,
        mut note: String,
        group: Option<&dyn Group>,
    ) -> (Map<String, Value>, String, String) {
        let most = self.limits().tool_text_chars;
        let room = |note: &str| most.saturating_sub(note.chars().count());
        let mut text = done.text.clone();
        if !done.looks.is_empty() {
            let sees = if self.setup.sees {
                "seen_next"
            } else {
                "cant_see"
            };
            text += &format!(" {}", said(sees));
        }
        let own = is_trusted(&done.origin);
        let cap = room(&note);
        let mut read = if own {
            start(&text, cap).to_owned()
        } else {
            self.outside(turn, wanted, done, start(&text, cap));
            wrapped(&done.origin, &text, cap)
        };
        read += &note;
        if done.is_ok {
            let given = group.map_or(&*read, |group| group.answer_in(&read));
            turn.unread.push(given.into());
        }
        if self.setup.sees && !done.looks.is_empty() {
            let names = done.looks.iter().map(|(name, _)| shown(name));
            let names = names.collect::<Vec<_>>().join(", ");
            note += &format!("\n{}", fill(said("shown"), &[("names", &names)]));
            self.pictured(turn, done);
        }
        let body = if own {
            start(&text, room(&note))
        } else {
            let around = format!("<data origin=\"{}\"></data>", done.origin);
            cut_inert(&text, room(&note).saturating_sub(around.len()))
        };
        let changes = self.tool(&wanted.name).is_some_and(|tool| tool.side_effect);
        let pictures: Vec<_> = done.looks.iter().map(|(_, address)| address).collect();
        let mut result = json!({
            "ok": done.is_ok,
            "text": body,
            "origin": if done.origin == crate::tool::OWN { "own" } else { &done.origin },
            "note": note.trim(),
            "acted": done.has_acted || (done.is_ok && changes),
            "uncertain": done.is_uncertain,
            "truncated": done.is_truncated,
            "pictures": pictures,
        });
        if !done.category.is_empty() && !done.is_ok {
            result["reason"] = (*done.category).into();
        }
        if done.has_sounded {
            result["sound"] = true.into();
        }
        if !done.effort.is_empty() {
            result["effort"] = (*done.effort).into();
        }
        let printed = printed(wanted, body).filter(|paths| done.is_ok && !paths.is_empty());
        if let Some(paths) = printed {
            let mut paths: Vec<_> = paths.into_iter().collect();
            paths.sort_unstable();
            result["paths"] = paths.into();
        }
        let Value::Object(result) = result else {
            unreachable!("it was made as an object")
        };
        (result, read, note)
    }

    /// Notes that the model sees the pictures of a result, which anyone may have made.
    fn pictured(&self, turn: &mut Turn, done: &Done) {
        if matches!(&*turn.outside, "" | "process") || is_among("on_the_pc", &turn.outside) {
            turn.outside = PICTURE.into();
        }
        brought(turn.request(), PICTURE, String::new());
        let names: Vec<_> = done.looks.iter().map(|(name, _)| name).collect();
        self.audit
            .record("picture_seen", json!({"pictures": names}));
    }

    /// Notes a text of others in the request, as the model reads it.
    fn outside(&self, turn: &mut Turn, wanted: &Wanted, done: &Done, body: &str) {
        let on_the_pc = |origin: &str| is_among("on_the_pc", origin);
        if matches!(&*turn.outside, "" | "process")
            || (on_the_pc(&turn.outside) && !on_the_pc(&done.origin))
        {
            turn.outside.clone_from(&done.origin);
        }
        if is_among("gives_addresses", &done.origin) {
            self.groups.iter().for_each(|group| group.gave(body));
        }
        let printed = printed(wanted, body);
        let (entries, prose) = besides(wanted, done, body);
        let heard = Heard {
            origin: done.origin.clone(),
            text: body.into(),
            listing: printed.is_some(),
            entries,
            prose,
        };
        let is_private = is_among("private", &done.origin);
        let request = turn.request();
        request.saw(heard, printed.unwrap_or_default());
        request.private |= is_private;
    }

    /// Whether too many answers in a row brought no call that is new and went well.
    fn goes_nowhere(&self, turn: &mut Turn, wanted: &Wanted, done: &Done) -> bool {
        let digest = self.rules.digest(&wanted.name, &wanted.args);
        if done.is_ok && turn.made.insert(digest) {
            turn.idle = 0;
        }
        if turn.idle < MOST_IDLE || turn.is_stalled {
            return false;
        }
        turn.is_stalled = true;
        let line = json!({"calls": turn.idle, "steps": turn.answers, "made": turn.made.len()});
        self.audit.record("no_progress", line);
        true
    }

    /// What the request gets on top, as the engine counts it, too: that of a thorough one, or the time to say
    /// how a call went, and what the call `waited`.
    fn more(&self, turn: &mut Turn, is_deeper: bool, waited: Duration) -> Option<Value> {
        let waited = waited.as_secs_f64();
        let limits = self.limits();
        if is_deeper {
            let deep = limits.thorough_lookups;
            let lookups = if deep > 0 {
                deep.saturating_sub(limits.max_lookups)
            } else {
                ANY
            };
            let seconds = (limits.thorough_seconds - limits.max_seconds).round_ties_even();
            return Some(json!({
                "steps": limits.deeper(),
                "calls": limits.deeper(),
                "lookups": lookups,
                "seconds": seconds.max(0.0) + waited,
            }));
        }
        let least = if turn.has_succeeded {
            LEAST_AFTER_S
        } else {
            LEAST_S
        };
        let seconds = turn.lends(least).unwrap_or_default() + waited;
        (seconds > 0.0).then(|| json!({"seconds": seconds}))
    }

    /// Whether a call that never ran may be made once more as it is.
    fn may_repeat(&self, turn: &Turn, wanted: &Wanted) -> bool {
        if wanted.name == THINKS {
            return true; // asked again, it says that it thinks that hard already
        }
        let args = Value::Object(wanted.args.clone());
        let args = self
            .tool(&wanted.name)
            .and_then(|tool| tool.check(&args).ok());
        args.is_some_and(|args| !turn.seen.contains(&self.rules.digest(&wanted.name, &args)))
    }
}

/// What is said of a call that asks for more thought, and the level that the model has from then on, when
/// that is a new one.
pub fn thinks_harder(
    done: Done,
    raised: &[Thinking],
    now: Option<&Thinking>,
) -> (Done, Option<Thinking>) {
    if done.effort.is_empty() {
        return (done, None);
    }
    let Some(wanted) = raised.iter().find(|level| level.effort == done.effort) else {
        let efforts: Vec<_> = raised.iter().map(|level| level.effort).collect();
        let efforts = if efforts.is_empty() {
            "none".into()
        } else {
            efforts.join(", ")
        };
        let words = fill(said("no_effort"), &[("efforts", &efforts)]);
        return (Done::not(words, ""), None);
    };
    if let Some(now) = now.filter(|now| rank(now) >= rank(wanted)) {
        let words = fill(said("thinks_so"), &[("effort", now.effort)]);
        return (Done::of(words), None);
    }
    let done = Done {
        effort: wanted.effort.into(),
        ..Done::of(fill(said("thinks_harder"), &[("effort", wanted.effort)]))
    };
    (done, Some(wanted.clone()))
}

fn raises(audit: &Audit<'_>, turn: &mut Turn, level: &Thinking, why: Option<&str>) {
    let mut line = json!({"effort": level.effort, "tokens": level.tokens});
    if let Some(why) = why {
        line["reason"] = why.into();
    }
    audit.record("thinking_raised", line);
    turn.thinking = Some(level.clone());
}

/// Small text in a picture is easily misread by a model that thinks less.
pub(crate) fn looks_hard(audit: &Audit<'_>, turn: &mut Turn, limits: &Limits) {
    let now = turn.thinking.as_ref().map(rank);
    if let Some(top) = limits.raised.last()
        && now.is_none_or(|now| now < rank(top))
    {
        raises(audit, turn, top, Some("picture"));
    }
}

fn rank(level: &Thinking) -> usize {
    let at = EFFORTS
        .iter()
        .position(|(effort, _)| *effort == level.effort);
    at.unwrap_or_default()
}

/// The first characters of a text.
fn start(text: &str, characters: usize) -> &str {
    let end = text.char_indices().nth(characters);
    end.map_or(text, |(end, _)| &text[..end])
}

/// Text of others as data, in so many characters at most.
fn wrapped(origin: &str, text: &str, most: usize) -> String {
    let (head, tail) = (format!("<data origin=\"{origin}\">"), "</data>");
    let room = most.saturating_sub(head.len() + tail.len());
    let body = cut_inert(text, room);
    let body = body.replace('<', "&lt;").replace('>', "&gt;");
    format!("{head}{body}{tail}")
}

/// The name of a picture for a note. It may be a file's, which anyone may have chosen.
pub(crate) fn shown(name: &str) -> String {
    let line = jarvis_tools_web::text::one_line(name);
    let kept = line
        .chars()
        .filter(|c| c.is_alphanumeric() || " .,_-+'".contains(*c));
    let kept: String = kept.take(60).collect();
    format!("\"{}\"", kept.trim())
}

/// The one file that a call read, as the model wrote it.
fn file_of(wanted: &Wanted) -> Option<&str> {
    let reads = [READS_FILE, "artifact_list"].contains(&&*wanted.name);
    reads.then(|| wanted.args.get("path")?.as_str()).flatten()
}

/// The paths that Jarvis itself printed with a result.
fn printed(wanted: &Wanted, body: &str) -> Option<HashSet<String>> {
    let lists = PRINTS_PATHS.contains(&&*wanted.name);
    let read = file_of(wanted).map(read_path);
    read.or_else(|| lists.then(|| printed_paths(&wanted.name, body)))
}

/// The same with where each is, and what others wrote beside them.
fn besides(wanted: &Wanted, done: &Done, body: &str) -> (Vec<Reference>, String) {
    if let Some(path) = file_of(wanted) {
        if done.entries.is_empty() {
            let read = Reference {
                path: path.into(),
                source: READS_FILE.into(),
                namespace: String::new(),
                spelling: path.into(),
            };
            return (vec![read], body.into());
        }
        let entries = done.entries.iter().cloned();
        let entries = entries.map(|entry| Reference {
            spelling: path.into(),
            ..entry
        });
        return (entries.collect(), done.prose.clone());
    }
    if !done.entries.is_empty() {
        return (done.entries.clone(), done.prose.clone());
    }
    let lists = PRINTS_PATHS.contains(&&*wanted.name);
    let prose = if lists {
        unprinted(&wanted.name, body)
    } else {
        String::new()
    };
    (Vec::new(), prose)
}

/// Holds what may be told of a call that nobody knows the end of.
pub fn unknown() -> Done {
    Done {
        is_uncertain: true,
        ..Done::not(said("unknown"), "")
    }
}
