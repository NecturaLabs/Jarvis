//! Bound model input independently of the durable session.
use super::{
    summary::{
        MIN_PREFIX, action_lines, fair_share, format_work_lines, result_limit, short_result,
        task_brief,
    },
    *,
};
use crate::conversation::message_chars;

/// What an old result keeps when the window is really full. The rest stays readable on disk.
const CLEARED_CHARS: usize = 400;
/// How far the learned token count is raised, so a request is never larger than expected.
const CUSHION: f64 = 1.05;
/// Failed work summaries in one request before older results are only shortened.
const MAX_FAILURES: u8 = 3;
/// Summaries in a row that each made room for only one more step.
const MAX_REFILLS: usize = 3;

/// Where the newest step begins.
fn newest_step(work: &[Value]) -> usize {
    work.iter().rposition(has_calls).unwrap_or(work.len())
}

#[derive(Default, Serialize, Deserialize)]
pub(super) struct Window {
    pub(super) through: usize,
    attempted: usize,
    immediate_refills: usize,
    trigger: usize,
    /// Characters the next request holds besides its work.
    pending: usize,
    failures: u8,
    /// The earlier conversation was already summarized, or tried, for this request.
    pub(super) history_tried: bool,
    /// Characters of the earlier conversation still sent, once all of it no longer fits.
    history: Option<usize>,
    /// Where the thinking and screenshots still sent begin. What came before is dropped for good,
    /// so the model server reuses what it already read.
    quiet: usize,
    /// Results shortened to fit, by their place in the work. A shortened result stays the same
    /// in every later call, so the model server reuses what it already read.
    pub(super) shortened: HashMap<usize, String>,
    /// A result the model had read was cut, and no copy of the whole text can be opened.
    #[serde(skip)]
    pub(super) lost: bool,
    /// Only words heard in what the computer plays began the request.
    #[serde(skip)]
    pub(super) heard: bool,
    /// Tokens the last call was estimated to send, and how many the server counted for each.
    sent: usize,
    pub(super) ratio: Option<f64>,
    pub(super) metrics: Option<Value>,
    pub(super) summary: String,
    pub(super) steers: Vec<usize>,
    pub(super) notes: Vec<Value>,
}

impl Window {
    /// Whether its places exist in this work. A checkpoint comes from outside.
    pub(super) fn valid(&self, work: &[Value]) -> bool {
        self.through <= work.len() && self.steers.iter().all(|&at| at < work.len())
    }

    fn ratio(&self) -> f64 {
        self.ratio.unwrap_or(1.0)
    }

    /// Convert the server's tokens into the ones estimated here (three characters each).
    fn fits(&self, tokens: usize) -> usize {
        (tokens as f64 / self.ratio()) as usize
    }

    /// The same without the cushion. Compaction is due at the share the user set, not before it.
    fn due(&self, tokens: usize) -> usize {
        let ratio = self.ratio.map_or(1.0, |ratio| ratio / CUSHION);
        (tokens as f64 / ratio) as usize
    }

    /// Learn how the server counts this text. Keep a cushion, and ignore a count no text explains.
    pub(super) fn calibrate(&mut self, counted: u64) {
        let ratio = counted as f64 / self.sent.max(1) as f64;
        if self.sent >= 2000 && (0.4..=4.0).contains(&ratio) {
            self.ratio = Some((ratio * CUSHION).max(0.7));
        }
    }

    fn fixed(header: &[Value], schemas: &[Value]) -> usize {
        json!(schemas).to_string().chars().count() + message_chars(header)
    }

    fn work_chars(&self, work: &[Value]) -> usize {
        self.chars_without(work, self.quiet)
    }

    fn chars_without(&self, work: &[Value], quiet: usize) -> usize {
        message_chars(&self.notes) + message_chars(&self.tail(work, quiet))
    }

    /// The work no summary covers, without the thinking and screenshots before `quiet`.
    fn tail(&self, work: &[Value], quiet: usize) -> Vec<Value> {
        let mut tail = work[self.through..].to_vec();
        for (index, item) in tail.iter_mut().enumerate() {
            let index = self.through + index;
            if index >= quiet {
                break;
            }
            if let Some(obj) = item.as_object_mut() {
                obj.remove("reasoning_content");
            }
            if index + 1 < work.len() && item["content"].is_array() {
                item["content"] = json!("(Earlier screenshot omitted.)");
            }
        }
        tail
    }

    /// Whether the earlier conversation leaves this request too little room for its own work.
    pub(super) fn crowded(
        &self,
        rt: &Runtime<impl Host>,
        messages: &[Value],
        schemas: &[Value],
    ) -> bool {
        let (header, work) = messages.split_at(2);
        if self.history_tried || work.is_empty() || rt.host.conversation().active_turns().is_empty()
        {
            return false;
        }
        let room = (self.fits(rt.compact_at()) * 3).saturating_sub(Self::fixed(header, schemas));
        let history = message_chars(&rt.host.conversation().messages(rt.memory_budget() * 3));
        history > room / 3 && history + self.chars_without(work, newest_step(work)) > room
    }

    /// Shorten one result to `limit` characters and say where the whole text can be read.
    fn shorten(
        rt: &Runtime<impl Host>,
        item: &Value,
        index: usize,
        limit: usize,
    ) -> Option<String> {
        let text = item["content"].as_str()?;
        let count = text.chars().count();
        if count <= limit {
            return None;
        }
        let shortened = if let Some((prefix, tag)) = text.split_once("\n<persisted-output ") {
            let room = limit.saturating_sub(tag.chars().count()).max(160);
            format!("{}\n<persisted-output {tag}", short_result(prefix, room))
        } else {
            let whole = text
                .strip_prefix("<data origin=\"")
                .and_then(|rest| rest.split_once('>'))
                .and_then(|(_, inner)| inner.rsplit_once("</data>"))
                .map_or(text, |(inner, _)| inner);
            let id = item["tool_call_id"]
                .as_str()
                .filter(|s| !s.is_empty())
                .map_or_else(|| format!("tool-{index}"), str::to_owned);
            let note = rt
                .host
                .persist_output(&id, whole)
                .map(|saved| {
                    let path = inert(&saved.display().to_string()).replace('"', "&quot;");
                    format!("\n<persisted-output path=\"{path}\">Full output saved to {path}; use read_file to inspect.</persisted-output>")
                })
                .unwrap_or_default();
            let room = limit.saturating_sub(note.chars().count()).max(160);
            format!("{}{note}", short_result(text, room))
        };
        (shortened.chars().count() < count).then_some(shortened)
    }

    /// Fit the work into `room`, the oldest results first. Those of the newest step are cut only
    /// when they alone are more than the window holds, as the model has not read them yet.
    fn trim(&mut self, rt: &Runtime<impl Host>, tail: &mut [Value], room: usize) {
        for (index, item) in tail.iter_mut().enumerate() {
            if item["role"] == "tool"
                && let Some(text) = self.shortened.get(&(self.through + index))
            {
                item["content"] = json!(text);
            }
        }
        if message_chars(tail) <= room {
            return;
        }
        let newest = tail.iter().rposition(has_calls).unwrap_or(tail.len());
        let mut cut = |tail: &mut [Value], index: usize, limit: usize| {
            if tail[index]["role"] == "tool"
                && let Some(text) = Self::shorten(rt, &tail[index], self.through + index, limit)
            {
                self.lost |= index < newest && !text.contains("\n<persisted-output ");
                tail[index]["content"] = json!(text);
                self.shortened.insert(self.through + index, text);
            }
        };
        // Make room for the next steps too, or every call would shorten another result.
        for index in 0..newest {
            if message_chars(tail) <= room * 4 / 5 {
                return;
            }
            cut(tail, index, CLEARED_CHARS);
        }
        if message_chars(tail) <= room {
            return;
        }
        let unread: Vec<usize> = tail[newest..]
            .iter()
            .filter(|v| v["role"] == "tool")
            .map(|v| message_chars(std::slice::from_ref(v)))
            .collect();
        let others = message_chars(tail) - unread.iter().sum::<usize>();
        // Each message also costs its role markers (`message_chars`).
        let each = fair_share(unread.into_iter(), room.saturating_sub(others)).saturating_sub(32);
        for index in newest..tail.len() {
            cut(tail, index, each);
        }
    }

    /// Replace the work before the newest step with a summary. Return whether it was replaced.
    #[allow(clippy::too_many_arguments)]
    fn fold(
        &mut self,
        rt: &Runtime<impl Host>,
        work: &[Value],
        tail: &mut Vec<Value>,
        end: usize,
        request: &str,
        rehydration: &str,
        cancel: &AtomicBool,
    ) -> bool {
        let room = rt.summary_room().0;
        let lines = format_work_lines(&tail[..end], result_limit(tail[..end].iter(), room / 2));
        let earlier = rt.host.conversation().turns().last();
        let brief = task_brief(request, self.heard, earlier, room / 6);
        if lines.is_empty() {
            return false;
        }
        let Ok(note) = rt.summarize(&self.summary, &lines, &brief, cancel) else {
            return false;
        };
        let notes = self.notes(rt, work, end, &note, rehydration);
        if message_chars(&notes) + 256 >= message_chars(&tail[..end]) + message_chars(&self.notes) {
            return false;
        }
        self.replace(tail, end, note, notes);
        true
    }

    /// What stands for the work before `end` of the tail: the notes on it and the user's words.
    fn notes(
        &self,
        rt: &Runtime<impl Host>,
        work: &[Value],
        end: usize,
        note: &str,
        rehydration: &str,
    ) -> Vec<Value> {
        let combined = if rehydration.is_empty() {
            note.to_owned()
        } else {
            format!("{note}\n\n{rehydration}")
        };
        let safe = inert(&combined);
        // Never as the model's own words: it then wrote its next answers in the same form.
        let mut notes = vec![
            json!({"role":"user","content":notes::handed_on(&safe, rt.host.available("run_command"))}),
        ];
        notes.extend(
            self.steers
                .iter()
                .filter(|&&i| i < self.through + end)
                .map(|&i| work[i].clone()),
        );
        notes
    }

    fn replace(&mut self, tail: &mut Vec<Value>, end: usize, note: String, notes: Vec<Value>) {
        self.summary = note;
        self.notes = notes;
        self.through += end;
        tail.drain(..end);
    }

    /// Leave out the oldest steps where no summary covers them and shorter results are not enough.
    /// The newest step stays, as the model has not read what it brought.
    fn leave_out(
        &mut self,
        rt: &Runtime<impl Host>,
        work: &[Value],
        tail: &mut Vec<Value>,
        rehydration: &str,
        limit: usize,
    ) {
        let newest = tail.iter().rposition(has_calls).unwrap_or(0);
        for end in (1..=newest)
            .filter(|&at| has_calls(&tail[at]))
            .collect::<Vec<_>>()
        {
            let note = self.without(rt, &tail[..end], limit / 6);
            let notes = self.notes(rt, work, end, &note, rehydration);
            // Room for the next steps too, or every call would send another beginning.
            if end == newest || message_chars(&notes) + message_chars(&tail[end..]) <= limit * 3 / 4
            {
                return self.replace(tail, end, note, notes);
            }
        }
    }

    /// The summary so far, and that `left` is missing. Its actions are named in up to `room`
    /// characters: the model would make one again, or say that it was never made.
    fn without(&self, rt: &Runtime<impl Host>, left: &[Value], room: usize) -> String {
        let (known, named) = self
            .summary
            .split_once(notes::LEFT_OUT)
            .unwrap_or((&self.summary, ""));
        let mut lines: Vec<String> = named
            .lines()
            .filter(|line| line.starts_with("- "))
            .map(str::to_owned)
            .collect();
        lines.extend(action_lines(left, |name| {
            name != "todo_write"
                && (rt.given.acts(name)
                    || matches!(rt.given.kind(name), "write_file" | "run_command"))
        }));
        let size = |lines: &[String]| lines.iter().map(|v| v.chars().count() + 1).sum::<usize>();
        let mut cut = false;
        while size(&lines) > room {
            lines.remove(0);
            cut = true;
        }
        if cut {
            lines.insert(0, notes::MORE_ACTIONS.to_owned());
        }
        let mut parts = vec![known.trim_end(), notes::LEFT_OUT];
        if !lines.is_empty() {
            parts.push(notes::LEFT_ACTIONS);
        }
        parts.extend(lines.iter().map(String::as_str));
        parts.join("\n").trim_start().to_owned()
    }

    #[allow(clippy::too_many_arguments)]
    fn fit_work(
        &mut self,
        rt: &Runtime<impl Host>,
        work: &[Value],
        request: &str,
        rehydration: &str,
        limit: usize,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<Vec<Value>> {
        if self.work_chars(work) > self.trigger {
            self.quiet = work.len();
        }
        let mut tail = self.tail(work, self.quiet);
        if self.work_chars(work) > self.trigger
            && let Some(end) = tail.iter().rposition(has_calls)
            && message_chars(&tail[..end]) >= MIN_PREFIX
            && self.failures < MAX_FAILURES
            && self.through + end > self.attempted
        {
            if self.through > 0 && tail.iter().filter(|v| has_calls(v)).count() <= 2 {
                self.immediate_refills += 1;
            } else {
                self.immediate_refills = 0;
            }
            // Large steps can need a summary each. After a few in a row, let the work grow (and
            // old results be shortened) until a summary covers more than one step again.
            if self.immediate_refills < MAX_REFILLS {
                self.attempted = self.through + end;
                // The figure on screen is still the last request's. Show the one that is too large.
                let used = (self.pending + self.work_chars(work)).div_ceil(3) as f64 * self.ratio();
                let percent = (used * 100. / rt.context as f64).round().min(100.);
                ui.emit(json!({"type":"status","background":true,"context_pct":percent as u64}));
                ui.emit(json!({"type":"progress","phase":"compacting"}));
                let folded = self.fold(rt, work, &mut tail, end, request, rehydration, cancel);
                ensure!(!cancel.load(Ordering::Acquire), Cancelled("Cancelled"));
                ensure!(rt.active(), "Session changed");
                let text = if folded {
                    "Conversation compacted"
                } else {
                    self.failures += 1;
                    self.attempted += 4; // two more steps before the next try
                    if self.failures < MAX_FAILURES {
                        "Could not summarize earlier work. Continuing with it as it is, and trying again later."
                    } else {
                        "Could not summarize earlier work. Older tool results will be shortened when space runs out."
                    }
                };
                let mut notice = json!({"type":"notice","text":text,"quiet":folded});
                if folded {
                    notice["summary"] = json!(self.summary);
                }
                ui.emit(notice);
            }
        }
        let room = limit.saturating_sub(message_chars(&self.notes));
        self.trim(rt, &mut tail, room);
        if message_chars(&tail) > room {
            self.leave_out(rt, work, &mut tail, rehydration, limit);
        }
        let mut out = self.notes.clone();
        out.extend(tail);
        Ok(out)
    }

    #[allow(clippy::too_many_arguments)]
    pub(super) fn request(
        &mut self,
        rt: &Runtime<impl Host>,
        messages: &[Value],
        schemas: &[Value],
        continuation: &str,
        request: &str,
        rehydration: &str,
        cancel: &AtomicBool,
        ui: &mut dyn Interaction,
    ) -> Result<Value> {
        let (header, work) = messages.split_at(2);
        let mut suffix = vec![];
        let mut offered = schemas;
        if !continuation.is_empty() {
            offered = &[];
            suffix.push(json!({"role":"assistant","content":continuation}));
            suffix.push(json!({"role":"user","content":"Continue the answer exactly where it ended, even in the middle of a word, a list or a table. Do not repeat earlier text or actions."}));
        }
        // Three characters per token. Fixed prompt and prior history count too.
        let fixed = Self::fixed(header, offered) + message_chars(&suffix);
        let (reply, think) = rt.host.settings().budget(rt.effort_now());
        // A reply takes what is left, so room for the longest one never brings compaction forward.
        // Where the whole window may be used, only the answer needs any.
        let reserve = if rt.compact_at() == rt.context {
            (reply + think).min(rt.context / 2)
        } else {
            (reply + think)
                .min(rt.context - rt.compact_at())
                .max(rt.context / 8)
        };
        let capacity = (self.fits(rt.context - reserve) * 3).saturating_sub(fixed);
        let room = (self.due(rt.compact_at()) * 3).saturating_sub(fixed);
        let history = |limit: usize| message_chars(&rt.host.conversation().messages(limit));
        let mut history_size = history(self.history.unwrap_or(rt.memory_budget() * 3));
        // One step can think for a fifth of the window. Its call and result say what came of it.
        if history_size + self.work_chars(work) > room.min(capacity) {
            self.quiet = self.quiet.max(newest_step(work));
        }
        // Without this the earlier conversation could leave the work no room at all, and every
        // step would be summarized at once.
        if !work.is_empty()
            && history_size > room / 3
            && history_size + self.work_chars(work) > room
        {
            if self.history.is_none() {
                ui.emit(json!({"type":"notice","text":"Left older conversation out of this request to make room for its work."}));
            }
            self.history = Some(room / 3);
            history_size = history(room / 3);
        }
        self.trigger = capacity.min(room.saturating_sub(history_size).max(MIN_PREFIX));
        self.pending = fixed + history_size;
        let previously = self.through;
        let failures = self.failures;
        let prior_notes = message_chars(&self.notes);
        let started = rt.host.instant();
        let fitted = self.fit_work(rt, work, request, rehydration, capacity, cancel, ui)?;
        let history = rt.host.conversation().messages(
            self.history
                .unwrap_or(rt.memory_budget() * 3)
                .min(capacity.saturating_sub(message_chars(&fitted))),
        );
        let mut prompt = vec![header[0].clone()];
        prompt.extend(history);
        prompt.push(header[1].clone());
        for mut msg in fitted {
            if msg["role"] == "user"
                && let Some(text) = msg["content"].as_str()
            {
                msg["content"] = json!(notes::named_note(text, &rt.abilities.person));
            }
            if msg["role"] == "user"
                && let Some(prev) = prompt.last_mut().filter(|v| v["role"] == "user")
                && let Some(text) = msg["content"].as_str()
            {
                if let Some(parts) = prev["content"].as_array_mut() {
                    parts.push(json!({"type":"text","text":text}));
                } else {
                    prev["content"] = json!(format!(
                        "{}\n{text}",
                        prev["content"].as_str().unwrap_or_default()
                    ));
                }
            } else {
                prompt.push(msg);
            }
        }
        prompt.extend(suffix);
        self.sent =
            (message_chars(&prompt) + json!(offered).to_string().chars().count()).div_ceil(3);
        let used = (self.sent as f64 * self.ratio()).ceil() as usize;
        ensure!(
            used + 64 <= rt.context,
            Ended {
                code: "context_full",
                text: "This request exceeds the context window. Shorten it or choose a larger model."
            }
        );
        let streams = rt.abilities.streams || rt.abilities.speaks;
        let mut body = rt.request(&prompt, offered, streams);
        let max = (rt.context - used).min(reply + think);
        body["max_tokens"] = json!(max);
        if think > 0 && max <= think {
            body["reasoning_budget_tokens"] = json!(max / 2);
        }
        if self.through != previously || self.failures != failures {
            self.metrics = Some(json!({
                "failed": self.failures != failures || self.through == previously,
                "before": (fixed + history_size + prior_notes + message_chars(&work[previously..])).div_ceil(3),
                "after": used, "elapsed_ms":rt.host.instant().duration_since(started).as_millis(),
                "summary_tokens": self.summary.chars().count().div_ceil(3)
            }));
            if rt.abilities.steps {
                let sizes = self.metrics.as_ref().expect("made above");
                ui.emit(
                    json!({"type":"compacted","of":"work","before":sizes["before"],
                    "after":used,"failed":sizes["failed"]}),
                );
            }
        }
        if !work.is_empty() {
            ui.emit(json!({"type":"status","background":true,"context_pct":used*100/rt.context}));
        }
        Ok(body)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_token_count_adjusts_the_window_only_when_it_is_plausible() {
        let mut window = Window {
            sent: 10_000,
            ..Window::default()
        };
        window.calibrate(10);
        assert_eq!(window.ratio(), 1.0);
        window.calibrate(20_000);
        assert_eq!(window.fits(42_000), 20_000);
        window.calibrate(1_000_000);
        assert_eq!(window.fits(42_000), 20_000);
    }
}
