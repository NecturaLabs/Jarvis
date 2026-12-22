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
    pub submission: Submission,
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

impl<H: Host> Runtime<H> {
    pub(super) fn generate(
        &mut self,
        progress: &mut Progress,
        begin: Begin<'_>,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<String> {
        self.started = self.host.instant();
        let settings = self.host.settings();
        let mut limits = Limits {
            unlimited: self.abilities.unlimited,
            deadline: None,
            steps: settings.max_steps.clamp(1, 100),
            calls: settings.max_tool_calls.clamp(1, 200),
        };
        if let Begin::Again { elapsed, .. } = &begin {
            self.before = *elapsed;
        }
        if !limits.unlimited {
            limits.deadline = Some(self.started + settings.max_time.saturating_sub(self.before));
        }
        match begin {
            Begin::New(asked) => self.prepare(progress, asked, cancel, ui)?,
            Begin::Again {
                asked, finished, ..
            } => {
                self.host.verify_revision()?;
                progress.messages[0] = json!({"role":"system","content":self.system_prompt()});
                progress.prompt = self.prompt(asked.input, &progress.state.media);
                progress.messages[1] =
                    self.first_message(&progress.prompt, &asked.submission.pictures)?;
                if pending(&progress.messages).is_some() {
                    let schemas = self.offered(&progress.state);
                    if let Some(reply) =
                        self.run_calls(progress, &schemas, &limits, &finished, cancel, ui)?
                    {
                        return Ok(reply);
                    }
                }
            }
        }
        loop {
            if let Some(reply) = self.step(progress, &limits, cancel, ui)? {
                return Ok(reply);
            }
            // It was no answer after all: a call came with it, or it has to be written again.
            if std::mem::take(&mut self.drafted) {
                ui.emit(json!({"type":"draft","from":0,"text":""}));
            }
        }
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
            submission,
        } = asked;
        progress.given = references.len();
        progress.state = Turn {
            interactive_auto: self.interactive_auto(),
            media: submission.originals,
            given: self.given.clone(),
            pictures: !submission.pictures.is_empty(),
            outside: references.to_vec(),
            ..Turn::default()
        };
        progress
            .messages
            .push(json!({"role":"system","content":self.system_prompt()}));
        progress.request = input.to_owned();
        self.host.verify_revision()?;
        if !self.host.conversation().active_turns().is_empty()
            && self.context_estimate().used >= self.compact_at()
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
        let first = self.first_message(&progress.prompt, &submission.pictures)?;
        progress.messages.push(first);
        progress.guard = claims::Guard::after(self.host.conversation().turns());
        progress.guard.given = self.given.clone();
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
