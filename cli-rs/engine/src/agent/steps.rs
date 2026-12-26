//! One request, step by step: ask the model, run what it calls, check what it answers.
use super::*;

/// The argument that holds a line for the user, in the calls that have one.
const PROGRESS: &str = "progress";
/// The longest that a call may ask to wait for its command.
const LONGEST_WAIT: Duration = Duration::from_secs(600);
/// Characters of what the other side adds to a result in its own words.
const MAX_NOTE: usize = 8000;
/// Bytes of file lists kept apart. What is longer counts as any other text.
const MAX_LISTED: usize = 200_000;
const NO_ANSWER: Ended = Ended {
    code: "no_words",
    text: "Jarvis gave no answer. Send the message again.",
};

/// Added words as the model reads them.
pub(super) fn steered(words: &Steer, said: bool) -> Value {
    json!({"role":"user","content":notes::joined(words, said)})
}
const REMINDER: &str = "(Automatic reminder, not from the user. Do not mention it.)";
/// Follows an answer the length limit cut in the middle of a call.
pub(super) const CUT_CALL: &str = "(Automatic reminder, not from the user. Do not mention it.) Your last tool call was too long for one answer and was cut off, so nothing in it ran. Write a long file in parts: write_file with the first part, then write_file in append mode for each further part. Split a long command the same way, or put it in a file.";

/// What one request may use.
#[derive(Clone)]
pub(super) struct Limits {
    pub(super) unlimited: bool,
    pub(super) time: Option<Duration>,
    pub(super) steps: usize,
    pub(super) calls: usize,
    /// 0 for any number.
    pub(super) lookups: usize,
}

/// A song in parts is longer than one answer. Each part gives the request a step, a call and the
/// time of its step, but no more than this many parts and seconds each.
const SOUNDS: usize = 16;
const SOUND_TIME: Duration = Duration::from_secs(60);
/// Look-ups that run side by side at most.
const SIDE_BY_SIDE: usize = 4;

/// Results of one message that asked for silence.
#[derive(Default, Serialize, Deserialize)]
#[serde(default)]
pub(super) struct Silence {
    /// Where each stands, and what the model reads there when another call failed.
    asked: Vec<(usize, String)>,
    failed: bool,
}

/// What a request got on top of its limits.
#[derive(Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub(super) struct More {
    steps: usize,
    calls: usize,
    lookups: usize,
    seconds: f64,
    sounds: usize,
}
impl More {
    /// What the other side allows with a result, such as for a thorough look.
    pub(super) fn allow(&mut self, more: &Value) {
        let count = |key: &str| more[key].as_u64().unwrap_or(0).min(1_000_000) as usize;
        self.steps += count("steps");
        self.calls += count("calls");
        self.lookups += count("lookups");
        self.seconds += more["seconds"].as_f64().unwrap_or(0.).clamp(0., 86_400.);
    }
    pub(super) fn sound(&mut self, took: Duration) {
        if self.sounds < SOUNDS {
            self.sounds += 1;
            self.steps += 1;
            self.calls += 1;
            self.seconds += took.min(SOUND_TIME).as_secs_f64();
        }
    }
}

/// The answer that ends a request, unless the user speaks over it.
pub(super) struct Answered {
    pub(super) words: String,
    /// Where the messages of the work end.
    pub(super) end: usize,
    /// It passed the claim checks as the model wrote it.
    pub(super) checked: bool,
    /// The user asked for silence.
    pub(super) quiet: bool,
}
impl Answered {
    fn new(words: String, end: usize) -> Self {
        Self {
            words,
            end,
            checked: false,
            quiet: false,
        }
    }
}

/// How often an answer goes back for the same fault. Whoever listens waits for each.
fn tries_for(speaks: bool) -> u8 {
    if speaks { 1 } else { 2 }
}
/// The same for what it claims. Whoever sees the steps can tell.
fn claim_tries(abilities: &Abilities) -> u8 {
    tries_for(abilities.speaks || abilities.shown)
}

/// What the model reads after a call that it wrote as text. Its words alone would end the request
/// with what was still to be done.
const UNMADE: &str = "A call in it was written as text, so it did not run. Make it as a tool call now. An example of one belongs in code marks.";

/// What the model reads after a call that the length limit cut.
fn cut_call(own: Option<&str>) -> String {
    own.map_or_else(|| CUT_CALL.to_owned(), |own| format!("{REMINDER} {own}"))
}

/// Whether this is a refusal of the engine, which says nothing in anyone else's words.
fn own_refusal(result: &Value) -> bool {
    let reason = result["reason"].as_str();
    reason.is_some_and(|reason| crate::given::word(reason) && *result == denial(reason))
}

/// The paths of a result that is a list of files. Its other words are anyone's.
fn listing(name: &str, defined: bool, result: &Value) -> Option<Vec<String>> {
    let texts = |rows: &Value, path: fn(&Value) -> &Value| {
        let rows = rows.as_array()?.iter();
        let paths = rows.filter_map(|row| path(row).as_str().map(str::to_owned));
        Some(paths.collect())
    };
    if defined {
        texts(&result["paths"], |row| row)
    } else if matches!(name, "list_files" | "search_files") {
        texts(&result["entries"], |row| &row["path"])
    } else {
        None
    }
}

/// Whether a result holds what is in the user's own files, commands or conversations. `from` is
/// where the words of a tool of the other side come from. What a page shows in a preview counts
/// as text from outside instead.
fn reads(name: &str, from: Option<&str>) -> bool {
    match from {
        Some(origin) => matches!(origin, "file" | "shell" | "pc_audio" | "transcript"),
        None => {
            matches!(
                name,
                "read_file"
                    | "list_files"
                    | "search_files"
                    | "run_command"
                    | "command_output"
                    | "stop_command"
                    | "disk_health"
            ) || tools::document(name)
                || name.starts_with("workspace_")
                || name.starts_with("artifact_")
        }
    }
}

impl<H: Host> Runtime<H> {
    /// The tools the next call to the model may use.
    pub(super) fn offered(&self, state: &Turn) -> Vec<Value> {
        let mut schemas = self.schemas(&state.loaded);
        schemas.retain(|schema| {
            schema["function"]["name"]
                .as_str()
                .is_some_and(|name| state.offered(name))
        });
        if state.report_only() {
            schemas.clear();
        }
        schemas
    }

    /// The model's answer as it is checked. Said aloud, it goes without a stock opener or offer.
    fn worded(&self, answer: &str) -> String {
        let answer = clean(answer);
        if !self.abilities.speaks {
            return answer;
        }
        let spoken = claims::spoken(&answer);
        let (words, lead, offer) = crate::openers::guarded(&spoken);
        if words.len() < spoken.trim_end().len() {
            let lost = json!({"event":"reply_trimmed","lead":lead,"offer":offer});
            let _ = self.host.audit(&lost);
        }
        words
    }

    /// When the request's time is up. What it waited for is not its time.
    fn deadline(&self, limits: &Limits) -> Option<Instant> {
        let waited = self.host.waited().saturating_sub(self.waited);
        let left = |time: Duration| time.saturating_sub(self.before) + waited;
        limits.time.map(|time| self.started + left(time))
    }

    /// Take in what was added since the request began.
    pub(super) fn steer(&mut self, progress: &mut Progress, words: Vec<Steer>) {
        let mut overheard = progress.state.overheard;
        for steer in words.iter().filter(|steer| steer.joins(&mut overheard)) {
            let heard = &mut progress.state.window.heard;
            heard.join(&mut progress.request, steer, &self.abilities.person);
        }
        self.pass_on(progress, words);
    }
    /// Let the model read words that already belong to the request.
    fn pass_on(&mut self, progress: &mut Progress, words: Vec<Steer>) {
        for mut steer in words {
            let mut overheard = progress.state.overheard;
            if !steer.joins(&mut overheard) {
                let refused = json!({"event":"steer_refused","origin":steer.origin});
                let _ = self.host.audit(&refused);
                continue;
            }
            // A rejected answer goes before these words come, or a later call would take them away
            // with it.
            if let Some(at) = progress.rejected.take() {
                progress.messages.truncate(at);
            }
            let heard = std::mem::take(&mut steer.heard);
            if steer.origin == Origin::Own {
                // No new words of anyone's, but what was asked for may be answered now.
                progress.state.rejected_batches = 0;
            } else {
                progress.continuation.clear();
                progress.continuations = 0;
                progress.speech.steered();
                progress.state.steered();
                if std::mem::take(&mut progress.state.lookups) > 0 && self.capped() {
                    progress.goes_on();
                }
                self.host.revisit_inspections();
                if std::mem::take(&mut progress.interrupted) || !heard.trim().is_empty() {
                    let note = notes::heard(&heard);
                    progress
                        .messages
                        .push(json!({"role":"user","content":note}));
                }
            }
            self.count(progress, &steer);
            let at = progress.messages.len() - WORK_BEGINS;
            progress.state.window.steers.push(at);
            progress
                .messages
                .push(steered(&steer, self.abilities.speaks));
            progress.steers.push(steer);
        }
    }
    /// Remember whose words these are, for what the request may act on.
    pub(super) fn count(&mut self, progress: &mut Progress, steer: &Steer) {
        let state = &mut progress.state;
        let theirs = match steer.origin {
            Origin::User => &steer.text,
            Origin::Own if !state.overheard => &steer.typed,
            _ => "",
        };
        if !theirs.is_empty() {
            self.host.user_words(theirs);
            progress.intent_words.push_str(&format!("\n{theirs}"));
        }
        match steer.origin {
            Origin::User if std::mem::take(&mut state.overheard) => {
                // From here on the request is the user's, and only their words name a target.
                state.window.heard.all = false;
                state.outside.append(&mut state.heard);
            }
            Origin::PcAudio => {
                state.private = true;
                if steer.granted {
                    state.heard.push(steer.text.clone());
                } else {
                    state.outside.push(steer.text.clone());
                }
            }
            Origin::Own if steer.outside => state.outside.push(String::new()),
            _ => {}
        }
    }

    /// Whether the user said something that goes before everything that has not begun.
    pub(super) fn words_wait(&self, ui: &dyn Interaction) -> bool {
        // Words of the program's own can wait until the next step.
        let theirs = |steer: &Steer| steer.origin != Origin::Own;
        self.abilities.speaks && (self.late.iter().any(theirs) || ui.steering())
    }

    /// Words over an answer get steps and time of their own, so the model may act on them.
    pub(super) fn renew(&mut self, progress: &mut Progress) {
        self.started = self.host.instant();
        self.waited = self.host.waited();
        self.before = Duration::ZERO;
        progress.step = 0;
        progress.state.stop = None;
        progress.goes_on();
    }
    /// Whether the look-ups of a request have an end.
    fn capped(&self) -> bool {
        self.host.settings().max_lookups > 0
    }

    /// Ask the model once and act on its reply. Returns the answer when the request is done.
    pub(super) fn step(
        &mut self,
        progress: &mut Progress,
        base: &Limits,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<Option<Answered>> {
        let limits = &base.with(&progress.more);
        self.step_began = self.host.instant();
        let late = |end| self.host.instant() >= end;
        if self.words_wait(ui) && (progress.state.over || self.deadline(limits).is_some_and(late)) {
            self.renew(progress);
        }
        // What the last step found still gets an answer.
        ensure!(
            limits.unlimited || progress.step <= limits.steps || !progress.state.over,
            "Step limit reached"
        );
        ensure!(
            self.active(),
            "Sign-in, trust, project or saved session changed"
        );
        ensure!(!cancel.load(Ordering::Acquire), Cancelled("Cancelled"));
        ensure!(
            self.deadline(limits)
                .is_none_or(|end| self.host.instant() < end),
            Ended {
                code: "timed_out",
                text: "Request timed out"
            }
        );
        for report in self.host.notices() {
            // It quotes a command of the model's own, and is no more from outside than its output is
            // where the chat waits for it.
            if self.abilities.strict_targets {
                progress.state.outside.push(report.clone());
            }
            progress.state.private = true;
            progress
                .messages
                .push(json!({"role":"user","content":notes::report(&report)}));
        }
        let late = std::mem::take(&mut self.late);
        self.pass_on(progress, late);
        self.steer(progress, ui.steer());
        let last_step = limits.last(progress.step);
        let looked = limits.lookups_left(&progress.state) == Some(0);
        progress.state.over |= (last_step || looked) && progress.messages.len() > WORK_BEGINS;
        // It can have gone with a rejected answer.
        if progress.state.over && !progress.messages.iter().any(is_last) {
            let note = if looked && !last_step {
                let enough = json!({"event":"lookups_capped","lookups":progress.state.lookups});
                let _ = self.host.audit(&enough);
                notes::LOOKED_ENOUGH
            } else {
                notes::LAST
            };
            progress
                .messages
                .push(json!({"role":"user","content":note}));
        }
        self.checkpoint(progress);
        let schemas = self.offered(&progress.state);
        let Progress {
            state, messages, ..
        } = &mut *progress;
        if state.window.crowded(self, messages, &schemas) {
            state.window.history_tried = true;
            self.compact_earlier(cancel, ui)?;
            self.checkpoint(progress); // A stop from now on does not lose the summary.
        }
        progress.step += 1;
        let Progress {
            state,
            messages,
            request,
            asked,
            intent_words,
            continuation,
            continuations,
            step,
            corrections,
            blanks,
            cuts,
            rejected,
            guard,
            speech,
            interrupted,
            ..
        } = &mut *progress;
        let rehydration = state.rehydration(self.host.conversation());
        let through = state.window.through;
        // What is written of a long answer is never lost, whatever keeps the rest of it away.
        let written = !continuation.is_empty();
        let body = state.window.request(
            self,
            messages,
            &schemas,
            continuation,
            request,
            &rehydration,
            cancel,
            ui,
        );
        let ended = written && body.is_err() && !cancel.load(Ordering::Acquire);
        let mut body = if ended { json!({}) } else { body? };
        if std::mem::take(&mut state.window.lost) || state.window.through != through {
            state.condensed();
            self.host.revisit_inspections();
        }
        if std::mem::take(&mut state.must_look) {
            body["tool_choice"] = match state.look_with.take() {
                Some(name) => json!({"type":"function","function":{"name":name}}),
                None => json!("required"),
            };
        }
        state.visible_guides(&body["messages"]);
        let request_timeout = self.host.settings().request_timeout;
        *asked = true;
        let offers = |names: &[&str]| {
            let mut offered = schemas.iter().map(|s| s["function"]["name"].as_str());
            offered.any(|name| name.is_some_and(|name| names.contains(&name)))
        };
        let may_guess = !state.guess_asked
            && !state.overheard
            && !last_step
            && !written
            && state.seen.is_empty()
            && offers(&["time_now", "weather", "web_search"]);
        let unlooked = self.unlooked(state, last_step);
        let mut tries = 0;
        let mut response = loop {
            if ended {
                break replies::nothing_more();
            }
            let timeout = self.deadline(limits).map_or(request_timeout, |end| {
                end.saturating_duration_since(self.host.instant())
                    .min(request_timeout)
            });
            let speaks = self.abilities.speaks;
            let answer = if self.abilities.progress || self.abilities.drafts || speaks {
                speech.begin(written, tries > 0);
                let checks = speech::Checks {
                    guard,
                    earlier: continuation,
                    guesses: may_guess.then_some(&body["messages"]),
                    unlooked,
                    replies: offers(&["no_action"]),
                };
                let mut writing = Writing {
                    draft: Draft::new(guard, continuation),
                    speech: speaks.then_some((&mut *speech, checks)),
                };
                let answer = measured_completion(
                    &self.host,
                    body.clone(),
                    cancel,
                    timeout,
                    &self.abilities,
                    &mut writing,
                    ui,
                );
                self.drafted |= writing.draft.shown();
                answer.map(|(response, rate)| {
                    self.estimated_tps = rate;
                    response
                })
            } else {
                self.host
                    .complete(body.clone(), cancel, &mut |_| {}, timeout)
            };
            let waits = self.abilities.waits;
            let most = if waits { 10 } else { 3 };
            let reason = answer
                .as_ref()
                .err()
                .and_then(|error| Some((error.passing?, error.busy)))
                // An editor or a script waits for its turn in its own way. After a drop,
                // what keeps Jarvis busy may be the lost call itself.
                .filter(|(_, busy)| waits || tries > 0 || !busy);
            if answer.as_ref().is_err_and(|error| error.steered) {
                // Set aside. The model answers again once it has read the words.
                *interrupted |= !speech.so_far().is_empty();
                progress.step -= 1;
                return Ok(None);
            }
            match (answer, reason) {
                (Err(_), Some((reason, _))) if tries < most => {
                    let pause = self.host.retry_pause(tries);
                    tries += 1;
                    ui.emit(json!({
                        "type":"progress","phase":"retrying","reason":reason,
                        "attempt":tries,"limit":most,"wait_ms":pause.as_millis() as u64,
                    }));
                    let resume = self.host.instant() + pause;
                    while self.host.instant() < resume {
                        ensure!(
                            !cancel.load(Ordering::Acquire),
                            Cancelled("Cancelled or session changed")
                        );
                        self.host.sleep(pause.min(Duration::from_millis(20)));
                    }
                    ensure!(self.active(), "Cancelled or session changed");
                }
                (Err(_), _) if written && !cancel.load(Ordering::Acquire) => {
                    break replies::nothing_more();
                }
                (Err(error), Some((_, false))) => {
                    return Err(error.error.context(
                            "Jarvis cannot be reached. The work so far is kept. Send a message to continue.",
                        ));
                }
                (answer, _) => break answer.map_err(|failed| failed.error)?,
            }
        };
        if let Some(warning) = response["usage_warning"].as_str() {
            ui.emit(json!({"type":"notice","text":clean(warning)}));
        }
        ensure!(
            !cancel.load(Ordering::Acquire),
            Cancelled("Cancelled or session changed")
        );
        ensure!(self.active(), "Cancelled or session changed");
        if self.words_wait(ui) {
            *interrupted |= !speech.so_far().is_empty();
            progress.step -= 1;
            return Ok(None);
        }
        // A steer received during generation supersedes every unstarted call.
        let mut steers = ui.steer();
        if steers.is_empty()
            && continuation.is_empty()
            && state.edit_requested.is_none()
            && !state.denied
            && !self.host.edit_denied()
            && self.automatic_write(&response, &schemas)
        {
            state.edit_requested = Some(self.edit_requested(intent_words, cancel, ui));
            ensure!(
                !cancel.load(Ordering::Acquire),
                Cancelled("Cancelled or session changed")
            );
            ensure!(self.active(), "Cancelled or session changed");
            steers = ui.steer();
        }
        if !steers.is_empty() {
            self.steer(progress, steers);
            if last_step {
                progress.step -= 1;
            }
            return Ok(None);
        }
        if let Some(count) = response["usage"]["prompt_tokens"].as_u64() {
            state.window.calibrate(count);
            if let Some(ratio) = state.window.ratio {
                self.host.conversation_mut().meta["token_ratio"] = json!(ratio);
            }
        }
        if let Some(metrics) = &mut state.window.metrics
            && metrics["next_input"].is_null()
            && let Some(count) = response["usage"]["prompt_tokens"].as_u64()
        {
            metrics["next_input"] = json!(count);
        }
        if let Some(used) = response["usage"]["total_tokens"]
            .as_u64()
            .or_else(|| response["usage"]["prompt_tokens"].as_u64())
        {
            ui.emit(json!({"type":"status","background":true,"context_pct":(used.saturating_mul(100)/self.context.max(1) as u64).min(100)}));
            if self.abilities.steps {
                ui.emit(json!({"type":"context","used":used,"window":self.context}));
            }
        }
        let speaks = self.abilities.speaks;
        let looped = |text: &str| {
            let sentences = speaks.then(|| crate::sentences::looped_at(text));
            sentences.flatten().or_else(|| looped_at(text))
        };
        let length = response["choices"][0]["finish_reason"] == "length";
        if speaks
            && (length || written)
            && let Some(words) = part_of_reply(&response["choices"][0]["message"], written)
        {
            // An answer in a call goes on like any other.
            let message = &mut response["choices"][0]["message"];
            message["content"] = json!(words);
            message["tool_calls"] = Value::Null;
        }
        if length && !written && !state.over {
            self.keep_part(&mut response["choices"][0]);
        }
        let choice = &response["choices"][0];
        let cut = choice["finish_reason"] == "length";
        let acted = has_calls(&choice["message"]);
        if cut
            && !acted
            && *continuations < MAX_PARTS
            && let Some(part) = choice["message"]["content"]
                .as_str()
                .filter(|s| !s.trim().is_empty())
        {
            let so_far = joined(continuation, part);
            if looped(&so_far).is_none() {
                *continuation = so_far;
                *continuations += 1;
                let on = json!({"event":"answer_went_on","part":*continuations});
                let _ = self.host.audit(&on);
                // Going on takes no step that the work needs.
                *step -= 1;
                return Ok(None);
            }
        }
        // No tool was offered for the rest of an answer, so a call in its place is none of it.
        let mut nothing = replies::nothing_more();
        nothing["choices"][0]["message"]["content"] = choice["message"]["content"].clone();
        let (choice, cut, acted) = if written && acted {
            (&nothing["choices"][0], true, false)
        } else {
            (choice, cut, acted)
        };
        let msg = &choice["message"];
        if cut && acted {
            // Its arguments never arrived whole, so nothing in it may run.
            if state.over {
                return self.give_up(progress).map(Some);
            }
            ensure!(
                *cuts < tries_for(speaks) && !last_step,
                Ended {
                    code: "call_cut",
                    text: "A file or command was too long to write in one answer. Ask for it in smaller parts."
                }
            );
            *cuts += 1;
            if let Some(at) = rejected.take() {
                messages.truncate(at);
            }
            *rejected = Some(messages.len());
            let name = msg["tool_calls"].as_array().and_then(|calls| calls.last());
            let name = name.and_then(|call| call["function"]["name"].as_str());
            let note = cut_call(name.and_then(|name| self.given.cut(name)));
            messages.push(json!({"role":"user","content":note}));
            self.sent_back("cut_call");
            return Ok(None);
        }
        if acted {
            *cuts = 0;
        }
        let part = msg["content"].as_str().unwrap_or_default();
        let mut text = joined(&std::mem::take(continuation), part);
        *continuations = 0;
        if cut && !text.trim().is_empty() {
            if let Some(at) = looped(&text) {
                text.truncate(at);
            }
            text.truncate(text.trim_end().len());
            replies::close_code(&mut text);
            text.push_str("\n\nThat is as far as one reply goes. Ask me to go on.");
        }
        let thought = msg["reasoning_content"].as_str().filter(|s| !s.is_empty());
        state.thought = thought.unwrap_or_default().to_owned();
        if self.abilities.steps
            && let Some(thought) = thought
        {
            ui.emit(json!({"type":"thinking","text":redacted(thought)}));
        }
        let mut tools = msg["tool_calls"].as_array().map_or(&[][..], Vec::as_slice);
        if speaks
            && let [first, copies @ ..] = tools
            && first["function"]["name"] == "no_action"
            && copies.iter().all(|c| c["function"] == first["function"])
        {
            tools = &tools[..1]; // The same answer again is no other one.
        } else if speaks && !tools.is_empty() {
            speech.stop(ui);
        }
        if tools.is_empty() {
            // Told that it made a figure up, the model insists it looked. So the draft goes,
            // and the same step runs again with a tool call required.
            if may_guess && guessed(&text, &body["messages"]).is_some() {
                state.guess_asked = true;
                state.must_look = true;
                self.sent_back("unlooked");
                return Ok(None);
            }
            if let Some(note) = unlooked.note(&text) {
                state.guess_asked = true;
                if let Some(at) = rejected.take() {
                    messages.truncate(at);
                }
                *rejected = Some(messages.len());
                messages.push(json!({"role":"assistant","content":text}));
                messages.push(json!({"role":"user","content":note}));
                self.sent_back("unlooked");
                return Ok(None);
            }
            // Now and then the model stops before it says or calls anything. After an action that
            // went well a voice says so at once.
            let done = speaks && guard.went_well();
            if text.trim().is_empty() && *blanks < tries_for(speaks) && !last_step && !done {
                *blanks += 1;
                if rejected.is_none() {
                    *rejected = Some(messages.len());
                    messages.push(json!({"role":"user","content":"(Automatic reminder, not from the user. Do not mention it.) Your last reply was empty. Make the next tool call or give the answer."}));
                }
                return Ok(None);
            }
            if text.trim().is_empty() {
                if let Some(at) = rejected.take() {
                    messages.truncate(at);
                }
                let words = guard.wordless();
                let words = words.or_else(|| state.over.then(|| cut_short(guard)));
                let words = words.ok_or(NO_ANSWER)?;
                return Ok(Some(Answered::new(words, messages.len())));
            }
            self.check_limits(state, intent_words, last_step, cancel, ui);
            if state.carry_on(&text, None, last_step, messages) {
                let idx = messages.len().saturating_sub(2);
                if let Some(thought) = thought
                    && let Some(asst) = messages.get_mut(idx)
                    && asst["role"] == "assistant"
                {
                    asst["reasoning_content"] = json!(thought);
                }
                return Ok(None);
            }
            if self.abilities.progress {
                ui.emit(json!({"type":"progress","phase":"checking"}));
            }
            let draft = self.worded(&text);
            if let Some(at) = rejected.take() {
                messages.truncate(at);
            }
            // What a voice said has been heard, so there it stands.
            if !speaks
                && claims::has_unmade_call(&text)
                && *corrections < claim_tries(&self.abilities)
                && !last_step
                && !state.over
            {
                *corrections += 1;
                *rejected = Some(messages.len());
                let [said, note] = second_try(&claims::spoken(&text), UNMADE);
                messages.extend((said["content"] != "").then_some(said));
                messages.push(note);
                self.sent_back("claim");
                return Ok(None);
            }
            match guard.review(&draft) {
                Ok(words) => {
                    return Ok(Some(Answered {
                        words,
                        end: messages.len(),
                        checked: true,
                        quiet: false,
                    }));
                }
                Err(correction) if *corrections < claim_tries(&self.abilities) && !last_step => {
                    *corrections += 1;
                    *rejected = Some(messages.len());
                    messages.extend(second_try(&draft, &correction));
                    self.sent_back("claim");
                    return Ok(None);
                }
                Err(_) => {
                    self.replaced();
                    return Ok(Some(Answered::new(guard.caveat(&draft), messages.len())));
                }
            }
        }
        if let Some(at) = rejected.take() {
            messages.truncate(at);
        }
        let mut assistant = json!({"role":"assistant","content":text,"tool_calls":tools});
        if let Some(thought) = thought {
            assistant["reasoning_content"] = json!(thought);
        }
        messages.push(assistant);
        // Shown next to the calls themselves. The final answer is the one checked for claims.
        if self.abilities.progress && !tools.iter().any(|c| c["function"]["name"] == "no_action") {
            let words = claims::cited(&claims::spoken(&clean(&text)), &self.places);
            if !words.trim().is_empty() {
                ui.emit(json!({"type":"message","text":words}));
            }
        }
        self.run_calls(progress, &schemas, base, &HashMap::new(), cancel, ui)
    }

    /// Note that an answer was no answer yet, and why. The audit has no words of it.
    fn sent_back(&self, why: &str) {
        let _ = self
            .host
            .audit(&json!({"event":"answer_sent_back","why":why}));
    }

    /// Note that the model said again what nothing shows, so its words were changed.
    fn replaced(&self) {
        let _ = self.host.audit(&json!({"event":"answer_replaced"}));
    }

    /// What an answer may not say yet, where programs can be opened. Someone heard in PC audio does
    /// not get this second try.
    fn unlooked(&self, state: &Turn, last: bool) -> Unlooked {
        let open = !last
            && !state.guess_asked
            && !state.overheard
            && self.given.defined("open_app").is_some();
        Unlooked {
            state: open && !state.looked,
            question: open && !state.tried && self.abilities.hears,
        }
    }

    /// Send an answer that came in a call back, if nothing stands behind it. A guessed reading
    /// is dropped, and the tool that knows it comes next. True when it went back.
    fn sent_to_look(
        &self,
        state: &mut Turn,
        messages: &mut Vec<Value>,
        rejected: &mut Option<usize>,
        schemas: &[Value],
        (reply, last): (&str, bool),
    ) -> bool {
        let offered = |tool: &&str| schemas.iter().any(|s| s["function"]["name"] == **tool);
        let tool = if state.guess_asked || state.overheard || last || !state.seen.is_empty() {
            None
        } else {
            // The figures that the user wrote before count too.
            let mut asked = self.host.conversation().messages(self.memory_budget() * 3);
            asked.extend_from_slice(messages);
            guessed(reply, &json!(asked)).filter(offered)
        };
        let note = self.unlooked(state, last).note(reply);
        if tool.is_none() && note.is_none() {
            return false;
        }
        state.guess_asked = true;
        self.sent_back("unlooked");
        messages.pop();
        if let Some(tool) = tool {
            state.must_look = true;
            state.look_with = Some(tool.to_owned());
        } else if let Some(note) = note {
            *rejected = Some(messages.len());
            messages.push(json!({"role":"assistant","content":reply}));
            messages.push(json!({"role":"user","content":note}));
        }
        true
    }

    /// Where the start of a call that the length limit cut can stand alone, take that start as the
    /// call.
    fn keep_part(&self, choice: &mut Value) {
        let calls = choice["message"]["tool_calls"].as_array_mut();
        let Some(function) = calls.and_then(|calls| calls.last_mut()) else {
            return;
        };
        let function = &mut function["function"];
        let name = function["name"].as_str().unwrap_or_default();
        if self.given.marked(name, "partial")
            && let Some(args) = function["arguments"].as_str()
            && let Some(part) = self.host.whole_part(name, args)
        {
            function["arguments"] = json!(part.to_string());
            choice["finish_reason"] = json!("tool_calls");
        }
    }

    /// Hand on the line the model wrote for the user beside these calls, before they run.
    fn narrate(&self, progress: &Progress, calls: &[Value], ui: &mut dyn Interaction) {
        // Whoever is only heard in the computer's sound gets no words of ours into it.
        if progress.state.overheard || self.words_wait(ui) {
            return;
        }
        let mut lines = calls.iter().filter_map(|call| {
            let name = call["function"]["name"].as_str()?;
            let args = call["function"]["arguments"].as_str()?;
            let args = serde_json::from_str::<Value>(args).ok()?;
            let line = args[PROGRESS].as_str()?.trim();
            (self.given.marked(name, "narrated") && !line.is_empty())
                .then(|| (name, line.to_owned()))
        });
        let Some((name, line)) = lines.next() else {
            return;
        };
        match progress.guard.sayable(&line) {
            Ok(line) => {
                let outside = !progress.state.outside.is_empty();
                ui.emit(json!({"type":"working","name":name,"line":line,"outside":outside}));
            }
            Err(why) => {
                let dropped = json!({"event":"narration_dropped","op":name,"reason":why});
                let _ = self.host.audit(&dropped);
            }
        }
    }

    /// The look-ups from the first of these calls on that can begin at once: neighbours that would
    /// all run, whatever the ones before them bring.
    fn side_by_side(
        &self,
        progress: &Progress,
        calls: &[Value],
        schemas: &[Value],
        limits: &Limits,
    ) -> Vec<(String, Value)> {
        let state = &progress.state;
        let most = limits.lookups_left(state).unwrap_or(usize::MAX);
        let most = most.min(SIDE_BY_SIDE);
        let mut group: Vec<(String, Value)> = vec![];
        if state.stop.is_some() {
            return group;
        }
        for call in calls {
            let name = call["function"]["name"].as_str().unwrap_or_default();
            let refused = !limits.unlimited && progress.calls + group.len() >= limits.calls;
            if group.len() >= most
                || refused
                || !self.given.marked(name, "concurrent")
                || state.vetoed(name)
                || state.denied && state.blocked_after_denial(name)
                || state.searches.exhausted(self.given.kind(name))
            {
                break;
            }
            let mut args = self.arguments(name, call);
            if !(validate(schemas, name, &mut args) || self.given.amounts_fit(name, &args))
                || state.made(name, &args)
                || group.iter().any(|(n, a)| n == name && *a == args)
            {
                break;
            }
            group.push((name.to_owned(), args));
        }
        group
    }

    /// The arguments of a call, without what is not for its tool.
    fn arguments(&self, name: &str, call: &Value) -> Value {
        let args = call["function"]["arguments"].as_str();
        let args = args.and_then(|s| serde_json::from_str::<Value>(s).ok());
        let mut args = args.unwrap_or(Value::Null);
        if self.given.marked(name, "narrated")
            && let Some(fields) = args.as_object_mut()
        {
            fields.remove(PROGRESS);
        }
        args
    }

    /// Run the calls of the model's last message that have no result yet.
    #[allow(clippy::too_many_arguments)]
    pub(super) fn run_calls(
        &mut self,
        progress: &mut Progress,
        schemas: &[Value],
        limits: &Limits,
        finished: &HashMap<String, Value>,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<Option<Answered>> {
        let ended = self.each_call(progress, schemas, limits, finished, cancel, ui);
        self.host.begins("");
        ended
    }

    #[allow(clippy::too_many_arguments)]
    fn each_call(
        &mut self,
        progress: &mut Progress,
        schemas: &[Value],
        base: &Limits,
        finished: &HashMap<String, Value>,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<Option<Answered>> {
        let step = progress.step;
        let limits = &base.with(&progress.more);
        let last_step = limits.last(step - 1);
        let (at, done) = pending(&progress.messages).context("No calls to run")?;
        let batch = progress.messages[at]["tool_calls"].clone();
        let tools = batch.as_array().map_or(&[][..], Vec::as_slice);
        self.host.begin_message();
        let mut screenshots = Vec::new();
        let mut observed = "Current browser observation.";
        if progress.state.report_only() {
            return self.give_up(progress).map(Some);
        }
        if done == 0 {
            let names = tools.iter().filter_map(|c| c["function"]["name"].as_str());
            // Copies of one call are no others.
            if tools
                .iter()
                .any(|call| call["function"] != tools[0]["function"])
                && let Some(text) = { names }.find_map(|name| self.given.alone(name))
            {
                // Nothing beside it may have run, so none of them does.
                progress.messages.extend(
                    tools.iter().map(
                        |call| json!({"role":"tool","tool_call_id":call["id"],"content":text}),
                    ),
                );
                return Ok(None);
            }
            if progress.running.is_none() {
                self.narrate(progress, tools, ui);
            }
        }
        let mut rejected_batch = true;
        // Calls up to this one began together, at this time.
        let mut together = (0, self.host.instant());
        if done == 0 && progress.running.is_none() {
            progress.silence = Silence::default();
        }
        // Those refused before a restart count too.
        let mut spent = !limits.unlimited && progress.calls > limits.calls;
        let mut reminder = None;
        for (at, call) in tools.iter().enumerate().skip(done) {
            ensure!(
                !cancel.load(Ordering::Acquire),
                Cancelled("Cancelled or session changed")
            );
            ensure!(self.active(), "Cancelled or session changed");
            let name = call["function"]["name"]
                .as_str()
                .context("Missing tool name")?;
            let uid = call["id"]
                .as_str()
                .filter(|v| !v.is_empty())
                .context("Missing tool call identifier")?;
            self.host.begins(uid);
            // It was running when the last checkpoint was made, and Jarvis started again since.
            let kept = (progress.running.as_deref() == Some(uid)).then(|| {
                progress.running = None;
                let result = finished.get(uid).cloned().unwrap_or_else(interrupted);
                // The process that heard the no is gone.
                progress.state.denied |= matches!(
                    result["reason"].as_str(),
                    Some("denied" | "edit_denied" | "refused")
                );
                result
            });
            let early = at < together.0;
            let mut waits = kept.is_none() && !early && self.words_wait(ui);
            if !waits && kept.is_none() && self.abilities.checkpoints && self.given.acts(name) {
                progress.running = Some(uid.to_owned());
                self.checkpoint(progress);
                waits = self.words_wait(ui);
            }
            if waits {
                // The model reads them first. A call that never began was not tried.
                progress.running = None;
                progress
                    .messages
                    .push(json!({"role":"tool","tool_call_id":uid,"content":notes::STEERED_FIRST}));
                rejected_batch = false;
                progress.silence.failed = true;
                continue;
            }
            let limits = &base.with(&progress.more);
            if kept.is_none()
                && !early
                && name != "no_action"
                && limits.lookups_left(&progress.state) == Some(0)
            {
                progress.running = None;
                progress
                    .messages
                    .push(json!({"role":"tool","tool_call_id":uid,"content":notes::LOOKED_ENOUGH}));
                rejected_batch = false;
                progress.silence.failed = true;
                continue;
            }
            let mut early = early;
            if kept.is_none() && !early {
                let group = self.side_by_side(progress, &tools[at..], schemas, limits);
                if group.len() > 1 {
                    early = true;
                    together = (at + group.len(), self.host.instant());
                    if self.abilities.steps {
                        for ((name, args), call) in group.iter().zip(&tools[at..]) {
                            let args = masked(&self.host.shown_args(args));
                            ui.emit(json!({"type":"call","id":call["id"],"name":name,"args":args}));
                        }
                    }
                    let ids = tools[at..].iter().map(|call| call["id"].as_str());
                    let calls: Vec<_> = group
                        .iter()
                        .zip(ids)
                        .map(|((name, args), id)| {
                            (
                                id.unwrap_or_default(),
                                Call {
                                    name,
                                    args,
                                    outside: &progress.state.outside,
                                    reviewed: false,
                                    automatic: self.automatic(),
                                    early: true,
                                },
                            )
                        })
                        .collect();
                    self.host.ahead(&calls);
                }
            }
            let Progress {
                state,
                messages,
                request,
                intent_words,
                corrections,
                calls,
                rejected,
                guard,
                running,
                speech,
                more,
                silence,
                ..
            } = &mut *progress;
            // A terminal stop cancels the rest of this batch. Each call still gets a receipt.
            let stopped = state.stop.is_some();
            let counted = !stopped && Turn::counts_call(name, self.host.unrestricted(name));
            *calls += usize::from(counted);
            let refused = !limits.unlimited
                && *calls > limits.calls
                && Turn::counts_call(name, self.host.unrestricted(name));
            spent |= refused;
            let mut args = self.arguments(name, call);
            let fits = validate(schemas, name, &mut args) || self.given.amounts_fit(name, &args);
            let allowed = !stopped && !refused && fits;
            let vetoed = state.vetoed(name);
            if name == "read_file"
                && state.made(name, &args)
                && let Some(path) = args["path"].as_str()
                && self.host.reads_anew(path)
            {
                // Somebody else changed the file meanwhile, so none of its pages is as it was.
                state.forget_call(name, &args);
                if let Some(file) = self.host.revision_key(path) {
                    state.forget_reads(&file);
                }
            }
            // Counted as made even if its result is unknown, so the same action is refused.
            let fresh = (kept.is_some() || allowed && !vetoed)
                && (state.new_call(name, &args) || kept.is_some() || self.host.repeats(name));
            let timeout = self.host.settings().command_seconds.clamp(1, 3600);
            let shell_timeout = Duration::from_secs(timeout as u64);
            let left = self.deadline(limits);
            let left = left.map(|end| end.saturating_duration_since(self.host.instant()));
            let longest = left.unwrap_or(shell_timeout.max(LONGEST_WAIT));
            self.host.set_timeout(shell_timeout, longest);
            let tool_started = if early {
                together.1
            } else {
                self.host.instant()
            };
            if self.abilities.progress && allowed && fresh && name != "no_action" {
                ui.emit(json!({"type":"progress","phase":"tool","name":name}));
            }
            if self.abilities.steps && kept.is_none() && !early && name != "no_action" {
                let args = masked(&self.host.shown_args(&args));
                ui.emit(json!({"type":"call","id":uid,"name":name,"args":args}));
            }
            if self.abilities.activity && name != "no_action" {
                ui.emit(json!({"type":"tool_start","name":name,"path":args["path"],"mode":args["mode"],"trusted":self.host.access() && self.host.allowed()}));
            }
            let given = self.given.clone();
            let mut new_project = false;
            // Whether it got past the engine, so its result can hold words of someone else.
            let mut went = kept.is_some();
            let result = if let Some(kept) = kept {
                kept
            } else if stopped {
                denial("blocked")
            } else if refused {
                denial("limit")
            } else if !allowed {
                // A tool this mode does not offer was refused. Bad arguments were a mistake.
                let offered = schemas.iter().any(|s| s["function"]["name"] == name);
                let mut refusal = denial(if offered {
                    "invalid_arguments"
                } else {
                    "denied"
                });
                let load = self.how_to_load(schemas, name);
                if let Some(why) = load.or_else(|| invalid_reason(schemas, name, &args)) {
                    refusal["text"] = json!(why);
                }
                if name == "no_action"
                    && let Some(limit) = tools::lookup(name).and_then(|spec| {
                        spec["schema"]["function"]["parameters"]["properties"]["reply"]["maxLength"]
                            .as_u64()
                    })
                    && args["reply"]
                        .as_str()
                        .is_some_and(|text| text.chars().count() as u64 > limit)
                {
                    refusal["text"] = json!(format!(
                        "The reply exceeded {limit} characters. Answer in a plain assistant message without a tool call, or shorten it."
                    ));
                }
                refusal
            } else if vetoed && state.edit_requested == Some(intent::Vote::Incomplete) {
                let mut refused = denial("scope_check_incomplete");
                refused["text"] =
                    json!("The edit check could not complete. No change was made by this call.");
                refused
            } else if vetoed {
                let mut refused = denial("edit_scope");
                refused["text"] = json!(
                    "No clear request for a file change. Leave the project unchanged and answer the user."
                );
                refused
            } else if !fresh && name == "todo_write" {
                // After a compaction the model often sends the list it already has.
                json!({"ok":true,"text":"The list already says this. Go on with the work."})
            } else if !fresh && !self.host.unrestricted(name) {
                denial("duplicate")
            } else if name == "no_action" {
                if let Some(reply) = explicit_answer(&args, tools.len()) {
                    if self.abilities.speaks
                        && self.sent_to_look(state, messages, rejected, schemas, (reply, last_step))
                    {
                        if self.abilities.speaks {
                            speech.stop(ui);
                        }
                        return Ok(None);
                    }
                    self.check_limits(state, intent_words, last_step, cancel, ui);
                    if state.carry_on(reply, Some(uid), last_step, messages) {
                        if self.abilities.speaks {
                            speech.stop(ui);
                        }
                        return Ok(None);
                    }
                    let draft = self.worded(reply);
                    match guard.review(&draft) {
                        Ok(answer) => {
                            return Ok(Some(Answered::new(answer, messages.len() - 1)));
                        }
                        Err(correction)
                            if *corrections < claim_tries(&self.abilities) && !last_step =>
                        {
                            *corrections += 1;
                            messages.pop();
                            *rejected = Some(messages.len());
                            messages.extend(second_try(&draft, &correction));
                            self.sent_back("claim");
                            return Ok(None);
                        }
                        Err(_) => {
                            self.replaced();
                            let words = guard.caveat(&draft);
                            return Ok(Some(Answered::new(words, messages.len() - 1)));
                        }
                    }
                }
                if tools.len() == 1 {
                    if state.wordless {
                        let words = guard.wordless().ok_or(NO_ANSWER)?;
                        return Ok(Some(Answered::new(words, messages.len() - 1)));
                    }
                    state.wordless = true;
                    messages
                        .push(json!({"role":"tool","tool_call_id":uid,"content":ANSWER_RECORDED}));
                    messages.push(json!({"role":"user","content":notes::NO_WORDS}));
                    return Ok(None);
                }
                json!({"ok":true,"text":ANSWER_RECORDED})
            } else if early {
                went = true;
                let call = Call {
                    name,
                    args: &args,
                    outside: &state.outside,
                    reviewed: false,
                    automatic: self.automatic(),
                    early,
                };
                self.host.execute(call, cancel, &mut |_| "deny".into())?
            } else {
                new_project = !state.setup_known
                    && matches!(given.kind(name), "list_files" | "write_file")
                    && !matches!(self.mode.as_str(), "plan" | "read_only")
                    && !self.host.settings().denies("read_guide")
                    && self
                        .host
                        .starts_project(args["path"].as_str().unwrap_or_default());
                went = true;
                ui.settling(true);
                let execution = self.execute(name, &args, state, cancel, ui);
                ui.settling(false);
                let result = execution?;
                if result == steered_first() {
                    // The words came while it was decided, so it was not tried either.
                    *running = None;
                    *calls -= usize::from(counted);
                    state.forget_call(name, &args);
                    if self.abilities.steps {
                        ui.emit(json!({"type":"result","id":uid,"name":name,"ok":false,
                            "outcome":"blocked","reason":result["reason"],"exit_code":null,
                            "text":result["text"],"seconds":0}));
                    }
                    messages
                        .push(json!({"role":"tool","tool_call_id":uid,"content":result["text"]}));
                    rejected_batch = false;
                    continue;
                }
                result
            };
            if name == "no_action" && self.abilities.speaks {
                speech.stop(ui); // It did not end the request.
            }
            let kind = given.kind(name);
            let defined = given.defined(name);
            let shows = name.starts_with("preview_") || defined.is_some();
            if self.abilities.pictures && self.vision && shows {
                let before = screenshots.len();
                screenshots.extend(
                    result["images"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(Value::as_str)
                        .take(6 - screenshots.len())
                        .map(str::to_owned),
                );
                if defined.is_some() && screenshots.len() > before {
                    // Whatever its text is, nobody can say what the picture holds.
                    observed = "Pictures from the last tool calls.";
                    state.outside.push(String::new());
                }
            }
            if kind == "run_command" {
                self.report_tests(&result, ui);
            }
            if fresh {
                state.file_revision(&|path| self.host.revision_key(path), name, &args, &result);
            }
            if result["ok"] == true {
                state.worked(name, &args);
            } else if fresh && result["started"] != true && result["uncertain"] != true {
                state.turned_away(name, &args);
            }
            let call_stagnant = state.stagnant(kind, &args, &result);
            rejected_batch &= call_stagnant;
            let web_hint = state.web_retry_hint(kind, &args, &result, call_stagnant);
            let hint = web_hint.or(state.fruitless_hint(kind, &args, &result));
            guard.observe(name, &args, &result);
            let known = given.lookup(name).is_some();
            let offered = schemas.iter().any(|s| s["function"]["name"] == name);
            // One that is not offered yet was not tried, and how hard to think is no action.
            if !matches!(name, "no_action" | "use_tools")
                && (offered || !known)
                && result["effort"].is_null()
            {
                state.looked = true;
                if !known || given.acts(name) {
                    state.tried = true;
                    guard.tried(if known { name } else { "other" }, &result);
                }
            }
            state.note_lint(kind, &args, &result);
            if state.unlinted && kind == "write_file" {
                let path = args["path"].as_str().unwrap_or_default();
                state.unlinted = self.abilities.lints && self.host.has_linter(path);
            }
            let ok = result["ok"] == true;
            if ok && self.given.acts(name) {
                state.actions.push(name.to_owned());
                // A document is read from its path and written to its output.
                let path = args["output"].as_str().or(args["path"].as_str());
                if let Some(path) = path.map(str::trim).filter(|s| !s.is_empty())
                    && self.given.writes(name)
                {
                    state.touched.push(path.to_owned());
                }
            }
            state.observe(name, &result, fresh);
            if defined.is_some() && result["retry"] == true {
                state.forget_call(name, &args);
            }
            // The other side saw that the work goes nowhere: only its answer is left.
            spent |= defined.is_some() && result["last"] == true;
            if defined.is_some() {
                let web = result["origin"]
                    .as_str()
                    .or(given.defined(name).and_then(|t| t["origin"].as_str()));
                // A call that never began has read nothing.
                let read = went && result["started"] != false;
                state.transcript |= read && web == Some("transcript");
                state.lookups += usize::from(ok && !given.acts(name) && web == Some("web"));
                more.allow(&result["more"]); // also to say why it failed
                if ok && result["sound"] == true {
                    let began = self.step_began;
                    more.sound(self.host.instant().duration_since(began));
                    speech.sounds();
                }
            }
            if let Some(text) = result["quiet"].as_str().filter(|_| defined.is_some()) {
                silence.asked.push((messages.len(), text.to_owned()));
            } else {
                silence.failed |= !ok;
            }
            // A long task shows its own name from the start.
            if name == "todo_write" && ok && self.abilities.progress && !state.titled {
                state.titled = true;
                if let Some(title) = self.retitle(Some(request), cancel) {
                    ui.emit(json!({"type":"status","title":title}));
                }
            }
            let raw_text = result["text"].as_str().unwrap_or("Tool failed");
            let length = raw_text.chars().count();
            let room = self.host.settings().result_chars;
            let most = room.min(COMMAND_CHARS); // of a command
            let long = kind == "run_command" && length > most;
            let persisted_path = if long || result["model_text"].is_null() && length > room {
                self.host.persist_output(uid, raw_text)
            } else {
                None
            };
            let mut content = raw_text.chars().take(room).collect::<String>();
            if own_refusal(&result) {
                content = notes::named(&content, &self.abilities.person);
            }
            let mut source = None;
            if matches!(kind, "read_file" | "web_read" | "reddit_read")
                && ok
                && result["snippets_only"] != true
            {
                self.sources
                    .push(redacted(&content).chars().take(8192).collect());
                self.places.push(claims::place(name, &args));
                source = Some(self.sources.len());
                content = format!("[S{}] {content}", self.sources.len());
            }
            // That there is no such tool is the engine's own word, however the name sounds.
            let is_there = went || schemas.iter().any(|s| s["function"]["name"] == name);
            let from = given.origin(name, &result);
            let from = if is_there { from } else { Some("own") };
            if from != Some("own")
                && (from.is_some()
                    || !matches!(
                        name,
                        "use_tools"
                        | "todo_write"
                        | "no_action"
                        | "calculate"
                        | "remember"
                        // Built from numbers and checked names, never from someone's text.
                        | "time_now"
                        | "weather"
                    ))
            {
                state.results.push(raw_text.to_owned());
                let origin = from.unwrap_or_else(|| tools::origin(name));
                // A refusal in the engine's own words says nothing of anyone else's.
                let refused = !went || own_refusal(&result);
                state.private |= !refused && reads(name, from);
                if !refused
                    && self.abilities.strict_targets
                    && origin == "file"
                    && let Some(paths) = listing(name, defined.is_some(), &result)
                    && state.listings.iter().map(String::len).sum::<usize>() < MAX_LISTED
                {
                    state.outside.push(String::new());
                    state.listings.push(raw_text.to_owned());
                    state.paths.extend(paths);
                } else if !refused
                    && (!matches!(origin, "file" | "shell")
                        || self.abilities.strict_targets
                        || defined.is_none()
                            && (name.starts_with("preview_") && result["own_words"] != true
                                || name.starts_with("workspace_")
                                || name.starts_with("artifact_")))
                {
                    state.outside.push(raw_text.to_owned());
                } else if result["persisted_output"] == true {
                    state.outside.push(content.clone());
                }
                content = format!("<data origin=\"{origin}\">{}</data>", inert(&content));
            }
            let saved = persisted_path.map(|saved| {
                    let safe_path = inert(&saved.display().to_string()).replace('"', "&quot;");
                    format!(
                        "\n<persisted-output path=\"{safe_path}\">Full output saved to {safe_path}; use read_file to inspect.</persisted-output>"
                    )
                });
            content.push_str(saved.as_deref().unwrap_or_default());
            let receipt = if result["tool_outcome"].is_object() {
                local_receipt(&result, ui).clone()
            } else {
                let took = self.host.instant().duration_since(tool_started);
                self.recorded(name, &args, &result, took)?
            };
            if self.abilities.activity && name != "no_action" {
                state.activity.push(json!({"name":name,"ok":ok}));
            }
            self.receipts.push(public_receipt(&receipt));
            if let Some(checks) = result["checks"].as_array() {
                self.checks = checks.clone();
            }
            if self.abilities.steps && name != "no_action" {
                let seconds = self
                    .host
                    .instant()
                    .duration_since(tool_started)
                    .as_secs_f64();
                let text: String = raw_text.chars().take(20000).collect();
                let mut event = json!({"type":"result","id":uid,"name":name,"ok":ok,
                    "outcome":display_outcome(&receipt),"reason":receipt["reason"],
                    "exit_code":result["exit_code"],"text":redacted(&text),
                    "seconds":(seconds * 10.).round() / 10.});
                if let Some(text) = result["project_notes"]["text"].as_str() {
                    event["project_notes"] = json!(text);
                }
                if kind == "read_file" && ok && result["whole"] == true && length <= room {
                    event["read"] = json!({"path":result["path"],"revision":result["revision"]});
                }
                ui.emit(event);
            }
            let interrupted = self.abilities.progress && cancel.load(Ordering::Acquire);
            if !self.abilities.progress {
                ui.emit(json!({"type":"tool","id":uid,"name":name,"source":source,"exit_code":result["exit_code"],"reason":result["reason"],"text":format!("{} {name}",if ok{"✓"}else{"×"}),"detail":redacted(&content),"ok":ok}));
            } else if result["background"] != true
                && (!interrupted || display_outcome(&receipt) != "cancelled")
            {
                ui.emit(tool_event(
                    uid,
                    &self.host.shown_args(&args),
                    &result,
                    &receipt,
                    &self.host.settings().number_format,
                ));
            }
            ensure!(!interrupted, Cancelled("Cancelled"));
            if let Some(model) = result["model_text"].as_str() {
                content = model.to_owned();
                if long {
                    content = summary::cut(model, most);
                    content.push_str(saved.as_deref().unwrap_or_default());
                }
                if kind == "read_file" && ok {
                    content = format!("[S{}] {content}", self.sources.len());
                }
            }
            if let Some(path) = result["project_notes"]["path"].as_str() {
                let text = result["project_notes"]["text"].as_str();
                state.outside.extend(text.map(str::to_owned));
                content.push_str(&notes::project(path, text));
            }
            if ok
                && defined.is_some()
                && let Some(effort) = result["effort"].as_str()
            {
                self.raise(effort);
            }
            if defined.is_some()
                && let Some(note) = result["note"].as_str().filter(|note| !note.is_empty())
            {
                content.push('\n');
                content.extend(note.chars().take(MAX_NOTE));
            }
            if let Some(hint) = hint {
                content.push('\n');
                content.push_str(hint);
            }
            if ok
                && let Some(list) =
                    state.stale_list(kind, at + 1 == tools.len(), self.host.conversation())
            {
                reminder = Some(list);
            }
            state.setup_known |= ok && name == "read_guide" && args["id"] == "project_setup";
            if ok && new_project && !state.setup_known {
                state.setup_known = true;
                reminder = Some(notes::NEW_PROJECT.to_owned());
            }
            if name == "read_guide" && defined.is_none() && ok {
                state.guide_delivered(&args, uid, &content);
            }
            messages.push(json!({"role":"tool","tool_call_id":uid,"content":content}));
            if running.take().is_some() {
                self.checkpoint(progress);
            }
        }
        let Progress {
            state,
            messages,
            silence,
            ..
        } = &mut *progress;
        state.rejected_batches = if rejected_batch {
            state.rejected_batches + 1
        } else {
            0
        };
        let idle = self.host.settings().idle_answers;
        if state.stalls(idle) {
            let made = state.made.len();
            self.host
                .audit(&json!({"event":"no_progress","calls":state.idle,"made":made}))?;
        }
        if spent {
            state.over = true;
            messages.push(json!({"role":"user","content":notes::LAST}));
        } else if state.stalled {
            messages.push(json!({"role":"user","content":notes::stalled(state.idle)}));
        } else if state.report_only() {
            messages.push(json!({"role":"user","content":notes::NO_EVIDENCE}));
        }
        if let Some(reply) = &state.stop {
            return Ok(Some(Answered::new(reply.clone(), messages.len())));
        }
        let silence = std::mem::take(silence);
        if !silence.asked.is_empty() {
            if !silence.failed {
                let mut answer = Answered::new(String::new(), messages.len());
                answer.quiet = true;
                return Ok(Some(answer));
            }
            // Silence never hides a failure.
            for (row, text) in silence.asked {
                if row > at
                    && let Some(message) = messages.get_mut(row)
                    && message["role"] == "tool"
                {
                    message["content"] = json!(text);
                }
            }
            let _ = self.host.audit(&json!({"event":"quiet_overruled"}));
        }
        // Results are data to the model. A reminder there was read and ignored.
        if let Some(reminder) = reminder {
            messages.push(json!({"role":"user","content":reminder}));
        }
        if !screenshots.is_empty() {
            state.pictures = true;
            messages.push(picture_message(observed, &screenshots));
        }
        Ok(None)
    }

    /// The receipt of a call that no tool wrote one for.
    fn recorded(&self, name: &str, args: &Value, result: &Value, took: Duration) -> Result<Value> {
        let mut receipt = tool_receipt(name, args, result, took);
        if self.given.defined(name).is_some() {
            receipt["op"] = json!(name);
            receipt["environment"] = json!("remote");
        }
        self.host.audit(&receipt)?;
        Ok(receipt)
    }

    /// The model may only answer, and still wants more or lost its answer in a call.
    fn give_up(&mut self, progress: &mut Progress) -> Result<Answered> {
        let Progress {
            state,
            messages,
            guard,
            rejected,
            ..
        } = progress;
        if let Some(at) = rejected.take() {
            messages.truncate(at);
        }
        let mut words = if state.over {
            cut_short(guard)
        } else if state.stalled {
            format!(
                "I stopped because my last steps made nothing new. {}",
                guard.fallback()
            )
        } else {
            guard.fallback()
        };
        let mut end = messages.len();
        if let Some((at, done)) = pending(messages) {
            end = at;
            let calls = messages[at]["tool_calls"].as_array();
            let calls = calls.map_or(&[][..], Vec::as_slice);
            let refused = denial(if state.over { "limit" } else { "blocked" });
            for call in &calls[done..] {
                let name = call["function"]["name"].as_str().unwrap_or_default();
                let args = call["function"]["arguments"].as_str().unwrap_or_default();
                let args = serde_json::from_str(args).unwrap_or(Value::Null);
                if name != "no_action" {
                    let receipt = self.recorded(name, &args, &refused, Duration::ZERO)?;
                    self.receipts.push(public_receipt(&receipt));
                } else if let Some(reply) = explicit_answer(&args, calls.len()) {
                    let reply = self.worded(reply);
                    words = guard
                        .review(&reply)
                        .unwrap_or_else(|_| guard.caveat(&reply));
                }
            }
        }
        Ok(Answered::new(words, end))
    }
}
/// The answer of a request that reached its limit and has no other words.
fn cut_short(guard: &claims::Guard) -> String {
    let words = guard.fallback();
    format!("That needed more steps than one request may take, so I stopped. {words}")
}
/// Whether this tells the model that it may only answer now.
fn is_last(message: &Value) -> bool {
    // The same words can be the result of a call that came too late.
    message["role"] == "user"
        && (message["content"] == notes::LAST || message["content"] == notes::LOOKED_ENOUGH)
}
impl Progress {
    /// Nothing before the user's new words was the last step any more.
    fn goes_on(&mut self) {
        self.state.over = false;
        let kept = WORK_BEGINS + self.state.window.through;
        if let Some(at) = self.messages.iter().rposition(is_last)
            && at >= kept
        {
            self.messages.remove(at);
        }
    }
}
impl Limits {
    pub(super) fn with(&self, more: &More) -> Self {
        let mut all = self.clone();
        all.steps += more.steps;
        all.calls += more.calls;
        if all.lookups > 0 {
            all.lookups += more.lookups;
        }
        let time = Duration::from_secs_f64(more.seconds.clamp(0., 86_400.));
        all.time = all.time.map(|limit| limit + time);
        all
    }
    /// None where any number is allowed.
    fn lookups_left(&self, state: &Turn) -> Option<usize> {
        (self.lookups > 0).then(|| self.lookups.saturating_sub(state.lookups))
    }
    pub(super) fn last(&self, step: usize) -> bool {
        !self.unlimited && step + 1 >= self.steps
    }
}
