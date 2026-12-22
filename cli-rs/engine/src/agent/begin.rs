//! How a request starts, from the user or from a checkpoint, and the loop over its steps.
use super::*;

/// How a request comes in: from the user, or from a checkpoint after a restart.
pub(super) enum Begin<'a> {
    New {
        input: &'a str,
        typed: &'a str,
        references: &'a [String],
        submission: Submission,
    },
    Again {
        pictures: Vec<String>,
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
            Begin::New {
                input,
                typed,
                references,
                submission,
            } => self.prepare(progress, input, typed, references, submission, cancel, ui)?,
            Begin::Again {
                pictures, finished, ..
            } => {
                self.host.verify_revision()?;
                let words = std::mem::take(&mut progress.prompt);
                progress.messages[0] = json!({"role":"system","content":self.system_prompt()});
                progress.messages[1] = self.first_message(&words, &pictures)?;
                progress.prompt = words;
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

    #[allow(clippy::too_many_arguments)]
    fn prepare(
        &mut self,
        progress: &mut Progress,
        input: &str,
        typed: &str,
        references: &[String],
        submission: Submission,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<()> {
        progress.state = Turn {
            interactive_auto: self.abilities.asks && self.mode == "auto_edit",
            media: submission.originals,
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
            let copies = progress
                .state
                .media
                .iter()
                .map(|source| {
                    self.host.stage_attachment(source).map_or_else(
                        || "unavailable".to_owned(),
                        |name| format!("$TMPDIR/{name}"),
                    )
                })
                .collect::<Vec<_>>();
            if !copies.is_empty() {
                progress.prompt =
                    format!("{input}\nAttached files in order: {}", copies.join(", "));
            }
        }
        let first = self.first_message(&progress.prompt, &submission.pictures)?;
        progress.messages.push(first);
        progress.guard = claims::Guard::after(self.host.conversation().turns());
        if let Some((args, result)) = progress.ran.take() {
            progress.prompt = format!("{input}\n\n{TYPED_COMMAND}");
            progress.messages[WORK_BEGINS - 1]["content"] = json!(progress.prompt);
            progress.messages.extend(typed_call(&args, &result));
            progress.guard.observe("run_command", &args, &result);
            let output = result["text"].as_str().unwrap_or_default().to_owned();
            progress.state.results.push(output.clone());
            // The user asked for the command, not for anything its output says.
            progress.state.outside.push(output);
        }
        Ok(())
    }
}
