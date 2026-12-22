//! One request, step by step: ask the model, run what it calls, check what it answers.
use super::*;

/// Characters of what the other side adds to a result in its own words.
const MAX_NOTE: usize = 8000;
/// Bytes of file lists kept apart. What is longer counts as any other text.
const MAX_LISTED: usize = 200_000;
const NO_ANSWER: &str = "Jarvis gave no answer. Send the message again.";

/// Added words as the model reads them.
pub(super) fn steered(words: &Steer, said: bool) -> Value {
    json!({"role":"user","content":notes::joined(words, said)})
}
/// Follows an answer the length limit cut in the middle of a call.
pub(super) const CUT_CALL: &str = "(Automatic reminder, not from the user. Do not mention it.) Your last tool call was too long for one answer and was cut off, so nothing in it ran. Write a long file in parts: write_file with the first part, then write_file in append mode for each further part. Split a long command the same way, or put it in a file.";

/// What one request may use.
pub(super) struct Limits {
    pub(super) unlimited: bool,
    pub(super) time: Option<Duration>,
    pub(super) steps: usize,
    pub(super) calls: usize,
}

/// The answer that ends a request, unless the user speaks over it.
pub(super) struct Answered {
    pub(super) words: String,
    /// Where the messages of the work end.
    pub(super) end: usize,
    /// It passed the claim checks as the model wrote it.
    pub(super) checked: bool,
}
impl Answered {
    fn new(words: String, end: usize) -> Self {
        Self {
            words,
            end,
            checked: false,
        }
    }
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
                "read_file" | "list_files" | "search_files" | "run_command"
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
        if self.abilities.speaks {
            crate::openers::trimmed(&claims::spoken(&answer))
        } else {
            answer
        }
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
            let words = notes::kept(steer, &self.abilities.person);
            progress.request.push_str(&format!("\n{words}"));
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
        progress.state.over = false;
        progress.state.stop = None;
        // Nothing before these words was the last step any more.
        let messages = &mut progress.messages;
        let kept = WORK_BEGINS + progress.state.window.through;
        if let Some(at) = messages.iter().rposition(|m| m["content"] == notes::LAST)
            && at >= kept
        {
            messages.remove(at);
        }
    }

    /// Ask the model once and act on its reply. Returns the answer when the request is done.
    pub(super) fn step(
        &mut self,
        progress: &mut Progress,
        limits: &Limits,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<Option<Answered>> {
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
            "Request timed out"
        );
        for report in ui.reports() {
            progress.state.outside.push(report.clone());
            progress.state.private = true;
            progress
                .messages
                .push(json!({"role":"user","content":notes::report(&report)}));
        }
        let late = std::mem::take(&mut self.late);
        self.pass_on(progress, late);
        self.steer(progress, ui.steer());
        let last_step = limits.last(progress.step);
        progress.state.over |= last_step && progress.messages.len() > WORK_BEGINS;
        // It can have gone with a rejected answer.
        if progress.state.over
            && !progress
                .messages
                .iter()
                .any(|message| message["content"] == notes::LAST)
        {
            progress
                .messages
                .push(json!({"role":"user","content":notes::LAST}));
        }
        self.checkpoint(progress);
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
        let schemas = self.offered(state);
        if state.window.crowded(self, messages, &schemas) {
            state.window.history_tried = true;
            self.compact_earlier(cancel, ui)?;
        }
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
        if state.window.through != through {
            state.condensed();
            self.host.revisit_inspections();
        }
        if std::mem::take(&mut state.must_look) {
            body["tool_choice"] = json!("required");
        }
        state.visible_guides(&body["messages"]);
        let request_timeout = self.host.settings().request_timeout;
        *asked = true;
        let offers = |names: &[&str]| {
            let mut offered = schemas.iter().map(|s| s["function"]["name"].as_str());
            offered.any(|name| name.is_some_and(|name| names.contains(&name)))
        };
        let may_guess = !state.guess_asked
            && !last_step
            && !written
            && state.seen.is_empty()
            && offers(&["time_now", "weather", "web_search"]);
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
                *cuts < 2 && !last_step,
                "A file or command was too long to write in one answer. Ask for it in smaller parts."
            );
            *cuts += 1;
            if let Some(at) = rejected.take() {
                messages.truncate(at);
            }
            *rejected = Some(messages.len());
            messages.push(json!({"role":"user","content":CUT_CALL}));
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
            if may_guess && guessed(&text, &body["messages"]) {
                state.guess_asked = true;
                state.must_look = true;
                return Ok(None);
            }
            // Now and then the model stops before it says or calls anything.
            if text.trim().is_empty() && *blanks < 2 && !last_step {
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
                let words = words.context(NO_ANSWER)?;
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
            match guard.review(&draft) {
                Ok(words) => {
                    return Ok(Some(Answered {
                        words,
                        end: messages.len(),
                        checked: true,
                    }));
                }
                Err(correction) if *corrections < 2 && !last_step => {
                    *corrections += 1;
                    *rejected = Some(messages.len());
                    messages.extend(second_try(&draft, &correction));
                    return Ok(None);
                }
                Err(_) => {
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
        self.run_calls(progress, &schemas, limits, &HashMap::new(), cancel, ui)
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
        let step = progress.step;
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
        let inspecting = progress.state.inspection_only;
        let mut rejected_batch = true;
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
            let mut waits = kept.is_none() && self.words_wait(ui);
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
                continue;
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
                ..
            } = &mut *progress;
            // A terminal stop cancels the rest of this batch. Each call still gets a receipt.
            let stopped = state.stop.is_some() || inspecting != state.inspection_only;
            let counted = !stopped && Turn::counts_call(name, self.host.unrestricted(name));
            *calls += usize::from(counted);
            let refused = !limits.unlimited
                && *calls > limits.calls
                && Turn::counts_call(name, self.host.unrestricted(name));
            spent |= refused;
            let mut args = call["function"]["arguments"]
                .as_str()
                .and_then(|s| serde_json::from_str::<Value>(s).ok())
                .unwrap_or(Value::Null);
            let allowed = !stopped && !refused && validate(schemas, name, &mut args);
            let vetoed = state.vetoed(name);
            // Counted as made even if its result is unknown, so the same action is refused.
            let fresh = (kept.is_some() || allowed && !vetoed)
                && (state.new_call(name, &args) || kept.is_some());
            let timeout = self.host.settings().command_seconds.clamp(1, 3600);
            let shell_timeout = Duration::from_secs(timeout as u64);
            self.host
                .set_timeout(self.deadline(limits).map_or(shell_timeout, |end| {
                    shell_timeout.min(end.saturating_duration_since(self.host.instant()))
                }));
            let tool_started = self.host.instant();
            if self.abilities.progress && allowed && fresh && name != "no_action" {
                ui.emit(json!({"type":"progress","phase":"tool","name":name}));
            }
            if self.abilities.steps && kept.is_none() && name != "no_action" {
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
                if let Some(why) = invalid_reason(schemas, name, &args) {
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
                        Err(correction) if *corrections < 2 && !last_step => {
                            *corrections += 1;
                            messages.pop();
                            *rejected = Some(messages.len());
                            messages.extend(second_try(&draft, &correction));
                            return Ok(None);
                        }
                        Err(_) => {
                            let words = guard.caveat(&draft);
                            return Ok(Some(Answered::new(words, messages.len() - 1)));
                        }
                    }
                }
                if tools.len() == 1 {
                    if state.wordless {
                        let words = guard.wordless().context(NO_ANSWER)?;
                        return Ok(Some(Answered::new(words, messages.len() - 1)));
                    }
                    state.wordless = true;
                    messages
                        .push(json!({"role":"tool","tool_call_id":uid,"content":ANSWER_RECORDED}));
                    messages.push(json!({"role":"user","content":notes::NO_WORDS}));
                    return Ok(None);
                }
                json!({"ok":true,"text":ANSWER_RECORDED})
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
            let call_stagnant = state.stagnant(kind, &args, &result);
            rejected_batch &= call_stagnant;
            let web_hint = state.web_retry_hint(kind, &args, &result, call_stagnant);
            guard.observe(name, &args, &result);
            state.note_lint(kind, &args, &result);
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
            state.observe(name, &result, fresh, limits.last(step));
            // A long task shows its own name from the start.
            if name == "todo_write" && ok && self.abilities.progress && !state.titled {
                state.titled = true;
                if let Some(title) = self.retitle(Some(request), cancel) {
                    ui.emit(json!({"type":"status","title":title}));
                }
            }
            let raw_text = result["text"].as_str().unwrap_or("Tool failed");
            let length = raw_text.chars().count();
            let long = kind == "run_command" && length > COMMAND_CHARS;
            let persisted_path = if long || result["model_text"].is_null() && length > 20000 {
                self.host.persist_output(uid, raw_text)
            } else {
                None
            };
            let mut content = raw_text.chars().take(20000).collect::<String>();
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
            let from = given.origin(name, &result);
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
                ui.emit(json!({"type":"result","id":uid,"name":name,"ok":ok,
                    "outcome":display_outcome(&receipt),"reason":receipt["reason"],
                    "exit_code":result["exit_code"],"text":redacted(&text),
                    "seconds":(seconds * 10.).round() / 10.}));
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
                    content = summary::cut(model, COMMAND_CHARS);
                    content.push_str(saved.as_deref().unwrap_or_default());
                }
                if kind == "read_file" && ok {
                    content = format!("[S{}] {content}", self.sources.len());
                }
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
            if let Some(hint) = web_hint {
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
            state, messages, ..
        } = &mut *progress;
        state.rejected_batches = if rejected_batch {
            state.rejected_batches + 1
        } else {
            0
        };
        if spent {
            state.over = true;
            messages.push(json!({"role":"user","content":notes::LAST}));
        } else if state.report_only() {
            messages.push(json!({"role":"user","content":notes::NO_EVIDENCE}));
        }
        if let Some(reply) = &state.stop {
            return Ok(Some(Answered::new(reply.clone(), messages.len())));
        }
        if !inspecting && state.inspection_only {
            messages.push(json!({"role":"user","content":notes::NOT_CHECKED}));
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
impl Limits {
    fn last(&self, step: usize) -> bool {
        !self.unlimited && step + 1 >= self.steps
    }
}
