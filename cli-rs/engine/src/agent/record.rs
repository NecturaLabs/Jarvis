//! What a request leaves in the chat, whether it finished or not.
use super::*;

/// Characters of thinking a later request reads back with a reply.
pub(super) const MAX_THOUGHT: usize = 1500;

impl<H: Host> Runtime<H> {
    pub(super) fn finish(
        &mut self,
        input: &str,
        reply: &str,
        work: &[Value],
        state: &Turn,
        recorded: &mut bool,
    ) -> Result<String> {
        ensure!(self.active(), "Session changed before the reply finished");
        *recorded = true;
        let reply = &claims::cited(reply, &self.places);
        self.record(input, reply, work, state, None)?;
        ensure!(state.stop.is_none(), "{reply}");
        self.outcome = "completed".into();
        Ok(reply.clone())
    }
    /// Drop the lint reminder when the user wants no commands. Told so in the reminder itself,
    /// the model still tried one now and then.
    pub(super) fn check_limits(
        &self,
        state: &mut Turn,
        words: &str,
        last: bool,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) {
        if !last
            && !state.commanded
            && state.lint_asks == 0
            && state.lint_due()
            && self.commands_ruled_out(words, cancel, ui)
        {
            state.lint_asks = 3;
        }
    }
    /// Keep a request that was stopped or failed, with what it did, so the next one knows of it.
    pub(super) fn keep_unfinished(
        &mut self,
        progress: Progress,
        stopped: bool,
        ui: &mut dyn Interaction,
    ) -> Result<()> {
        let Progress {
            state,
            messages,
            request,
            asked,
            recorded,
            speech,
            guard,
            ..
        } = progress;
        // It comes back from a checkpoint too, and only words that could be said belong here.
        let said = speech.so_far();
        let said = if self.abilities.speaks && guard.speakable(&said) {
            &*said
        } else {
            ""
        };
        let mut work = messages.get(WORK_BEGINS..).unwrap_or_default();
        if recorded || !self.active() {
            return Ok(());
        }
        if !asked {
            self.given_back = stopped && ui.takes_back();
            return Ok(());
        }
        // Nothing came of a request that failed at once, and its words may be what was too long.
        if work.is_empty() && !stopped && said.is_empty() {
            return Ok(());
        }
        // A call whose result never came would make the saved work invalid.
        let mut whole = work.to_vec();
        if let Some(last) = work.iter().rposition(has_calls) {
            let calls = work[last]["tool_calls"].as_array().into_iter().flatten();
            let open: Vec<_> = calls
                .map(|call| &call["id"])
                .filter(|id| !work[last..].iter().any(|v| v["tool_call_id"] == **id))
                .collect();
            if !open.is_empty() {
                work = &work[..last];
                // The next request knows by it what was tried and led nowhere.
                whole.extend(
                    open.into_iter().map(
                        |id| json!({"role":"tool","tool_call_id":id,"content":notes::NO_RESULT}),
                    ),
                );
            }
        }
        let mut actions = state.actions.clone();
        for receipt in &self.receipts {
            let name = receipt["op"].as_str().unwrap_or("other");
            let effect = matches!(self.given.kind(name), "write_file" | "run_command")
                || self.given.acts(name);
            if effect
                && receipt["started"] == true
                && matches!(display_outcome(receipt), "uncertain" | "cancelled")
            {
                actions.push(format!("{name} (unconfirmed)"));
            }
        }
        if stopped && work.is_empty() && actions.is_empty() && said.is_empty() && ui.takes_back() {
            self.given_back = true;
            return Ok(());
        }
        let (kind, reply) = if stopped {
            let reply = if said.is_empty() {
                "Stopped before it finished."
            } else {
                said
            };
            ("stopped", reply)
        } else {
            let reply = if said.is_empty() {
                "Failed before it finished."
            } else {
                said
            };
            ("failed", reply)
        };
        let spoken = !said.is_empty();
        let state = Turn {
            actions,
            spoken,
            ..state
        };
        self.record(&request, reply, &whole, &state, Some(kind))
    }
    pub(super) fn record(
        &mut self,
        input: &str,
        reply: &str,
        work: &[Value],
        state: &Turn,
        unfinished: Option<&str>,
    ) -> Result<()> {
        let keep = self.host.settings().keep_work;
        let now = self.host.now();
        let person = &self.abilities.person;
        // Words heard in the computer's sound are not the user's, also where they may name a target.
        let own = state.outside.is_empty() && state.heard.is_empty() && !state.overheard;
        self.host.conversation_mut().append(
            input,
            reply,
            if keep {
                work.iter()
                    .filter(|m| !m["content"].is_array())
                    .map(|m| {
                        let mut stripped = m.clone();
                        if let Some(obj) = stripped.as_object_mut() {
                            obj.remove("reasoning_content");
                        }
                        // The next request reads it as this one did.
                        if m["role"] == "user"
                            && let Some(text) = m["content"].as_str()
                        {
                            stripped["content"] = json!(notes::named_note(text, person));
                        }
                        stripped
                    })
                    .collect()
            } else {
                vec![]
            },
            if own { "" } else { &self.abilities.outside },
            &state.actions.join(", "),
            now,
        );
        // Replies replayed without the thinking behind them teach the model to answer without any,
        // and then it makes up what it should look up. Thinking about outside text is left out.
        if keep
            && unfinished.is_none()
            && own
            && !state.thought.trim().is_empty()
            && let Some(last) = self.host.conversation_mut().data["turns"]
                .as_array_mut()
                .and_then(|v| v.last_mut())
        {
            let thought: String = state.thought.trim().chars().take(MAX_THOUGHT).collect();
            last["thought"] = json!(redacted(&thought));
        }
        if let Some(last) = self.host.conversation_mut().data["turns"]
            .as_array_mut()
            .and_then(|v| v.last_mut())
        {
            last["private"] = json!(state.private);
            if state.pictures {
                last["pictures"] = json!(true);
            }
        }
        if let Some(kind) = unfinished
            && let Some(last) = self.host.conversation_mut().data["turns"]
                .as_array_mut()
                .and_then(|v| v.last_mut())
        {
            last["unfinished"] = json!(kind);
            if state.spoken {
                last["spoken"] = json!(true);
            }
        }
        if let Some(metrics) = &state.window.metrics
            && let Some(last) = self.host.conversation_mut().data["turns"]
                .as_array_mut()
                .and_then(|v| v.last_mut())
        {
            last["work_metrics"] = metrics.clone();
        }
        if keep
            && state.window.through > 0
            && let Some(last) = self.host.conversation_mut().data["turns"]
                .as_array_mut()
                .and_then(|v| v.last_mut())
        {
            // Archive the full work above. Only the summary and subsequent exchanges
            // belong in the next prompt. Stored work omits image messages.
            last["work_through"] = json!(
                work[..state.window.through.min(work.len())]
                    .iter()
                    .filter(|m| !m["content"].is_array())
                    .count()
            );
            last["work_summary"] = json!(state.window.summary);
        }
        if self.abilities.activity
            && keep
            && !state.activity.is_empty()
            && let Some(last) = self.host.conversation_mut().data["turns"]
                .as_array_mut()
                .and_then(|v| v.last_mut())
        {
            last["activity"] = json!(state.activity);
        }
        if let Some(entries) = &state.plan_entries {
            self.host.conversation_mut().set_plan(entries.clone());
        }
        self.host.conversation_mut().record_touched(&state.touched);
        self.host.conversation_mut().keep_groups(&state.loaded);
        self.host.conversation_mut().meta["effort"] = json!(self.effort);
        self.host.save_turn(&state.media)
    }
}
