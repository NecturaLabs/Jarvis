//! Sums and the time (`jarvis/calc.py` with `jarvis_host/rustcalc.py`, and `time_now` of `web/ops.py`).
//! The toolbox works both out. Whether somebody gave the model the numbers of a sum is known here.

use std::{sync::LazyLock, time::Duration};

use jarvis_gate::Args;
use jarvis_local::Numbers;
use jarvis_operations::Channel;
use jarvis_program::words::{fill, line};
use serde_json::{Value, json};

use crate::{
    calls::said,
    tool::{Asked, Desk, Done, Failed, Group, How, Moment, Nobody, prefix},
};

const SUM: &str = "calculate";
const TIME: &str = "time_now";
/// For one that hangs: the longest sum takes about a second.
const SUM_WITHIN: Duration = Duration::from_secs(10);
/// A place that this PC does not know is looked up.
const TIME_WITHIN: Duration = Duration::from_secs(60);
/// What stands between an answer and its sum.
const EQUALS: &str = " = ";

static SAID: LazyLock<Value> = LazyLock::new(|| {
    let words = include_str!("../../../../contracts/calculator.json");
    let words: Value = serde_json::from_str(words).expect("the words of the calculator are JSON");
    words["said"].clone()
});
static WEB: LazyLock<Value> = LazyLock::new(|| {
    let words = include_str!("../../../../contracts/web.json");
    let words: Value = serde_json::from_str(words).expect("the words of the web are JSON");
    words["said"].clone()
});

fn word(of: &'static Value) -> &'static str {
    of.as_str().unwrap_or_default()
}

fn expression(args: &Args) -> &str {
    let given = args.get("expression").and_then(Value::as_str);
    given.unwrap_or_default().trim()
}

/// What a sum is, when a number in it is one that nobody gave the model.
fn made_up(expression: &str, moment: &Moment) -> Option<String> {
    let mut known = Numbers::default();
    let given = &moment.given;
    given.words.iter().for_each(|text| known.add(text));
    given.remembered.iter().for_each(|text| known.earlier(text));
    given.results.iter().for_each(|text| known.found(text));
    known.unsourced(expression)
}

/// The mark between groups of three digits. A voice reads the groups between some as numbers of their
/// own, so it gets none.
fn separator(desk: &Desk) -> &str {
    let mark = desk.values["format"]["thousands_separator"].as_str();
    let is_misread = desk.channel == Channel::Voice && matches!(mark, Some(" " | "'"));
    mark.filter(|_| !is_misread).unwrap_or_default()
}

/// An answer with that mark in the whole part of it.
fn grouped(answer: &str, mark: &str) -> String {
    if mark.is_empty() || answer.contains('e') {
        return answer.into();
    }
    let (sign, digits) = answer
        .strip_prefix('-')
        .map_or(("", answer), |digits| ("-", digits));
    let whole = digits.split('.').next().unwrap_or_default();
    let mut said = String::from(sign);
    for (at, digit) in digits.char_indices() {
        if at > 0 && at < whole.len() && (whole.len() - at) % 3 == 0 {
            said += mark;
        }
        said.push(digit);
    }
    said
}

fn sum(asked: &Asked<'_>) -> Result<Done, Failed> {
    let expression = expression(asked.args);
    let args = json!({"expression": expression});
    let answer = asked
        .desk
        .ask(SUM, args, Value::Null, SUM_WITHIN, SUM, Nobody);
    let answer = answer.read(word(&SAID["long"]))?;
    if let Some(answer) = answer["answer"].as_str() {
        let answer = grouped(answer, separator(asked.desk));
        return Ok(Done::of(format!("{expression}{EQUALS}{answer}")));
    }
    let why = answer["why"].as_str().unwrap_or_default();
    let with = [("expression", expression), ("why", why)];
    let step = if answer["unreadable"] == true {
        word(&SAID["again"])
    } else {
        said("tell_owner")
    };
    let words = fill(word(&SAID["not_worked_out"]), &with);
    Ok(Done::not(line(prefix(1), &words, step), ""))
}

fn time(asked: &Asked<'_>) -> Result<Done, Failed> {
    let (values, request) = (&asked.desk.values, &asked.moment.request);
    let (now, home) = (jiff::ZonedDateTime::now(), &values["weather"]);
    let point = &home["coordinates"];
    let is_set = point.as_array().is_some_and(|point| !point.is_empty());
    let setting = json!({
        "now": now.timestamp().as_microsecond(),
        "ahead": now.offset().seconds(),
        "twelve_hour": values["clock"]["twelve_hour"],
        "home": {"place": home["place"], "point": if is_set { point } else { &Value::Null }},
        "temperature_unit": home["temperature_unit"],
        "wind_unit": home["wind_unit"],
        // The name of a place may leave this PC.
        "outside": request.foreign || !request.outside.is_empty(),
    });
    let (down, no_retry) = (&WEB["weather"]["down"], &WEB["step"]["no_retry"]);
    let missing = format!("{}. {}", word(down), word(no_retry));
    let args = json!(asked.args);
    let answer = asked
        .desk
        .ask(TIME, args, setting, TIME_WITHIN, TIME, Nobody);
    let said = answer.read(&missing)?;
    let of = |name: &str| said[name].as_str().unwrap_or_default().to_owned();
    if said["ok"] != true {
        let how = if said["refused"] == true {
            How::Refused
        } else {
            How::Failed
        };
        return Err(Failed::new(how, of("text")));
    }
    Ok(Done {
        spoken: of("spoken"),
        note: of("note"),
        ..Done::of(of("text"))
    })
}

pub struct Calculator;

impl Group for Calculator {
    fn has(&self, tool: &str) -> bool {
        [SUM, TIME].contains(&tool)
    }

    /// Refuses a sum once whose numbers the model made up.
    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        if asked.tool.name == SUM
            && let Some(sum) = made_up(expression(asked.args), asked.moment)
            && asked.moment.refuses_once(&format!("{SUM}:{sum}"))
        {
            return Err(Failed::new(How::Nudged, word(&SAID["unsourced"])));
        }
        Ok(asked.args.clone())
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        if asked.tool.name == SUM {
            sum(asked)
        } else {
            time(asked)
        }
    }

    /// The numbers of the sum itself are the model's, and only the answer is one that it was given.
    fn answer_in<'a>(&self, text: &'a str) -> &'a str {
        text.rsplit(EQUALS).next().unwrap_or(text)
    }
}
