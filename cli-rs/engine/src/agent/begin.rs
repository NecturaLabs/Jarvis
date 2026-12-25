//! How a request starts, from the user or from a checkpoint, and the loop over its steps.
use super::*;

/// What the user asked for.
pub struct Asked<'a> {
    /// The request as the model reads it.
    pub input: &'a str,
    /// Only what the user wrote.
    pub typed: &'a str,
    /// What came with it from elsewhere.
    pub references: &'a [String],
    /// Only words heard in what the computer plays asked for it. These are those that may name what
    /// it acts on. The others are among the `references`.
    pub overheard: Option<&'a [String]>,
    /// Words of the program around the engine. Only the model reads them, and they are not saved.
    pub beside: &'a str,
    pub submission: Submission,
    /// A call that already ran for it, before the model was asked.
    pub ran: Option<Ran>,
}

/// A call with its result.
pub struct Ran {
    pub name: String,
    pub args: Value,
    pub result: Value,
}

/// How a request comes in: from the user, or from a checkpoint after a restart.
pub(super) enum Begin<'a> {
    New(Asked<'a>),
    Again {
        asked: Asked<'a>,
        /// Results that arrived after the checkpoint, by the identifier of their call.
        finished: HashMap<String, Value>,
        elapsed: Duration,
    },
}

/// The request, then what the program around the engine adds to it.
pub(super) fn with(prompt: String, beside: &str) -> String {
    if beside.is_empty() {
        return prompt;
    }
    format!("{prompt}\n\n{beside}")
}

impl Progress {
    /// Put a call that already ran where the model would have made it. Returns its result by the
    /// identifier of the call.
    fn takes_in(&mut self, ran: Ran) -> (String, Value) {
        let uid = "ran".to_owned();
        let call = json!({"id":uid,"type":"function","function":{"name":ran.name,"arguments":ran.args.to_string()}});
        self.messages
            .push(json!({"role":"assistant","content":"","tool_calls":[call]}));
        self.running = Some(uid.clone());
        self.step = 1;
        (uid, ran.result)
    }

    /// What the request changed and what was seen of it.
    pub(super) fn proof(&self) -> Value {
        let mut proof = self.guard.seen();
        let mut changed = self.state.touched.clone();
        changed.sort();
        changed.dedup();
        proof["changed"] = json!(changed);
        proof["open_tasks"] = json!(self.state.pending);
        proof
    }
}

impl<H: Host> Runtime<H> {
    pub(super) fn generate(
        &mut self,
        progress: &mut Progress,
        begin: Begin<'_>,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<String> {
        self.started = self.host.instant();
        self.waited = self.host.waited();
        let settings = self.host.settings();
        let mut limits = Limits {
            unlimited: self.abilities.unlimited,
            time: None,
            steps: settings.max_steps.max(1),
            calls: settings.max_tool_calls.max(1),
            lookups: settings.max_lookups,
        };
        if let Begin::Again { elapsed, .. } = &begin {
            self.before = *elapsed;
        }
        if !limits.unlimited {
            limits.time = Some(settings.max_time);
        }
        let new = matches!(begin, Begin::New(_));
        let finished = match begin {
            Begin::New(mut asked) => {
                let ran = asked.ran.take();
                self.prepare(progress, asked, cancel, ui)?;
                ran.map(|ran| progress.takes_in(ran)).into_iter().collect()
            }
            Begin::Again {
                asked, finished, ..
            } => {
                self.host.verify_revision()?;
                progress.messages[0] = json!({"role":"system","content":self.system_prompt()});
                progress.prompt = with(
                    self.prompt(asked.input, &progress.state.media),
                    asked.beside,
                );
                progress.messages[1] =
                    self.first_message(&progress.prompt, &asked.submission.pictures)?;
                finished
            }
        };
        if pending(&progress.messages).is_some() {
            let schemas = self.offered(&progress.state);
            if let Some(answer) =
                self.run_calls(progress, &schemas, &limits, &finished, cancel, ui)?
                && let Some(reply) = self.close(progress, answer, cancel, ui)?
            {
                return Ok(reply);
            }
            if new {
                // The model has not been asked yet.
                progress.step = 0;
            }
        }
        loop {
            if let Some(answer) = self.step(progress, &limits, cancel, ui)?
                && let Some(reply) = self.close(progress, answer, cancel, ui)?
            {
                return Ok(reply);
            }
            // It was no answer after all: a call came with it, or it has to be written again.
            if std::mem::take(&mut self.drafted) {
                ui.emit(json!({"type":"draft","from":0,"text":""}));
            }
        }
    }

    /// Have the model read what the next request will begin with, so that request waits only for its
    /// own words. It writes one token, nothing runs and nothing is kept. False where the chat would
    /// be summarized first, as the request begins with something else then.
    pub fn prime(&mut self, cancel: &AtomicBool, ui: &mut dyn Interaction) -> Result<bool> {
        /// Stands for the request where nothing comes before it.
        const WORDS: &str = "Hello.";
        self.begin_turn("");
        let mut state = Turn::default();
        let earlier = !self.host.conversation().active_turns().is_empty();
        if earlier {
            state.loaded = self.host.conversation().groups();
        }
        state.given = self.given.clone();
        let system = json!({"role":"system","content":self.system_prompt()});
        let messages = [system, json!({"role":"user","content":WORDS})];
        let schemas = self.offered(&state);
        if earlier
            && (self.context_estimate().used >= self.compact_at()
                || state.window.crowded(self, &messages, &schemas))
        {
            return Ok(false);
        }
        let mut body = state
            .window
            .request(self, &messages, &schemas, "", "", "", cancel, ui)?;
        if let Some(prompt) = body["messages"].as_array_mut().filter(|v| v.len() > 2) {
            prompt.pop();
        }
        body["max_tokens"] = json!(1);
        if !body["reasoning_budget_tokens"].is_null() {
            body["reasoning_budget_tokens"] = json!(1);
        }
        body["stream"] = json!(false);
        let timeout = self.host.settings().request_timeout;
        self.host
            .complete(body, cancel, &mut |_| {}, timeout)
            .map_err(|failed| failed.error)?;
        Ok(true)
    }

    /// End the request with this answer. Returns None if the user spoke over it, as their words
    /// belong to the same request.
    fn close(
        &mut self,
        progress: &mut Progress,
        answer: Answered,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<Option<String>> {
        if answer.quiet {
            progress.speech.quiet(ui);
        } else if self.abilities.speaks && !cancel.load(Ordering::Acquire) {
            if !self.words_wait(ui) {
                progress.speech.finish(&answer.words, ui);
                if let Some(heard) = ui.heard_out() {
                    progress.speech.stopped_at(&heard);
                    progress.messages.truncate(WORK_BEGINS);
                    return Err(Cancelled("Stopped while it was said").into());
                }
            }
            if self.words_wait(ui) && !cancel.load(Ordering::Acquire) {
                progress.messages.truncate(answer.end);
                progress.rejected = None;
                progress.interrupted = true;
                self.renew(progress);
                return Ok(None);
            }
        }
        let Progress {
            state,
            messages,
            request,
            recorded,
            guard,
            ..
        } = progress;
        let work = &messages[WORK_BEGINS..answer.end];
        let saved = self.finish(request, &answer.words, work, state, recorded)?;
        if answer.checked
            && self.abilities.progress
            && let Some(prefix) = guard.preview(&saved)
            && !prefix.is_empty()
            && saved.starts_with(&prefix)
        {
            ui.emit(json!({"type":"delta","accepted":true,"text":prefix}));
        }
        Ok(Some(saved))
    }

    /// Edits run on their own once it is clear that the user asked for them.
    pub(super) fn interactive_auto(&self) -> bool {
        self.abilities.asks && self.mode == "auto_edit"
    }

    /// The request as the model reads it, with its pictures.
    fn first_message(&self, words: &str, pictures: &[String]) -> Result<Value> {
        if pictures.is_empty() {
            return Ok(json!({"role":"user","content":words}));
        }
        ensure!(
            self.vision && self.abilities.pictures && self.active(),
            "Select a vision model before sending pictures."
        );
        Ok(picture_message(words, pictures))
    }

    /// The request with where its attached files are.
    fn prompt(&self, input: &str, media: &[Original]) -> String {
        if media.is_empty() {
            return input.to_owned();
        }
        let copies = media.iter().map(|source| {
            self.host.stage_attachment(source).map_or_else(
                || "unavailable".to_owned(),
                |name| format!("$TMPDIR/{name}"),
            )
        });
        let copies = copies.collect::<Vec<_>>().join(", ");
        format!("{input}\nAttached files in order: {copies}")
    }

    fn prepare(
        &mut self,
        progress: &mut Progress,
        asked: Asked<'_>,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<()> {
        let Asked {
            input,
            typed,
            references,
            beside,
            overheard,
            submission,
            ran: _,
        } = asked;
        progress.given = references.len();
        progress.state = Turn {
            interactive_auto: self.interactive_auto(),
            media: submission.originals,
            given: self.given.clone(),
            pictures: !submission.pictures.is_empty(),
            private: notes::woken_by(input).is_some(),
            outside: references.to_vec(),
            overheard: overheard.is_some(),
            heard: overheard.unwrap_or_default().to_vec(),
            ..Turn::default()
        };
        progress.state.window.ratio = self.token_ratio();
        progress.state.window.heard = Heard::of(overheard.is_some(), &self.heard_parts, input);
        progress
            .messages
            .push(json!({"role":"system","content":self.system_prompt()}));
        progress.request = input.to_owned();
        self.host.verify_revision()?;
        if !self.host.conversation().active_turns().is_empty() {
            progress.state.loaded = self.host.conversation().groups();
        }
        if !self.host.conversation().active_turns().is_empty()
            && (self.context_estimate().used >= self.compact_at()
                // An answer said aloud does not wait for a summary: there the oldest go to excerpts.
                || (!self.abilities.speaks && self.left_out() > 0))
        {
            progress.state.window.history_tried = true;
            self.compact_earlier(cancel, ui)?;
        }
        progress.intent_words = typed.to_owned();
        progress.prompt = input.to_owned();
        if !submission.pictures.is_empty() {
            ensure!(
                self.vision && self.abilities.pictures && self.active(),
                "Select a vision model before sending pictures."
            );
            progress.prompt = self.prompt(input, &progress.state.media);
        }
        progress.prompt = with(std::mem::take(&mut progress.prompt), beside);
        let first = self.first_message(&progress.prompt, &submission.pictures)?;
        progress.messages.push(first);
        progress.guard = claims::Guard::after(self.host.conversation().turns());
        progress.guard.given = self.given.clone();
        progress.guard.status.clone_from(&self.abilities.status);
        progress.guard.typed = !self.abilities.speaks;
        if let Some((args, result)) = progress.ran.take() {
            progress.prompt = format!("{input}\n\n{TYPED_COMMAND}");
            progress.messages[WORK_BEGINS - 1]["content"] = json!(progress.prompt);
            progress.messages.extend(typed_call(&args, &result));
            progress.guard.observe("run_command", &args, &result);
            let output = result["text"].as_str().unwrap_or_default().to_owned();
            progress.state.results.push(output.clone());
            progress.state.private = true;
            // The user asked for the command, not for anything its output says.
            progress.state.outside.push(output);
        }
        Ok(())
    }
}
