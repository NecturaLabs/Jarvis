//! What the model server measured of its last request (`cli/performance.py`). It holds nothing that
//! was said.

use serde_json::{Map, Number, Value};

const PERCENT: f64 = 100.0;
const MIB: f64 = 1_048_576.0;
/// The largest number that is one.
const MOST: f64 = 9_223_372_036_854_775_808.0;

/// Whether every number in it is shown as Python shows it: not a whole one above the largest, which
/// is no other number here, and no zero with a sign.
pub fn is_plain(measured: &Value) -> bool {
    match measured {
        Value::Number(number) => {
            number.as_u64().is_none_or(|whole| whole <= 1 << 63)
                && number
                    .as_f64()
                    .is_some_and(|number| number != 0.0 || number.is_sign_positive())
        }
        Value::Array(all) => all.iter().all(is_plain),
        Value::Object(all) => all.values().all(is_plain),
        _ => true,
    }
}

fn number(value: Option<&Value>) -> Option<f64> {
    let number = value?.as_number()?.as_f64()?;
    (0.0..=MOST).contains(&number).then_some(number)
}

fn rounded(number: f64) -> Option<f64> {
    format!("{number:.2}").parse().ok()
}

fn ratio(part: Option<&Value>, total: Option<f64>, scale: f64) -> Option<f64> {
    let (part, total) = (number(part)?, total.filter(|total| *total != 0.0)?);
    if scale == PERCENT && part > total {
        return None;
    }
    let ratio = scale * part / total;
    ratio.is_finite().then(|| rounded(ratio))?
}

/// The measured values alone. One that is missing is not a measured zero.
pub fn snapshot(measured: &Value) -> Map<String, Value> {
    let nothing = Value::Null;
    let engine = measured.get("engine").unwrap_or(&nothing);
    let hardware = measured.get("hardware").unwrap_or(&nothing);
    let requests = measured.get("requests").and_then(Value::as_array);
    let last = requests.and_then(|all| all.iter().find(|one| one.is_object()));
    let last = |key: &str| last.and_then(|last| last.get(key));
    let drafting = engine.get("drafting").and_then(Value::as_str);
    let drafting = drafting.filter(|mode| ["mtp", "dflash2", "off", "auto"].contains(mode));
    let first = number(last("first_engine_token_s")).and_then(|first| rounded(first * 1000.0));
    let value = |number: Option<f64>| number.and_then(Number::from_f64).into();
    let entries: [(&str, Value); 11] = [
        ("context", value(number(engine.get("max_context")))),
        ("drafting", drafting.into()),
        (
            "ram_mib",
            value(ratio(hardware.get("ram_used"), Some(MIB), 1.0)),
        ),
        (
            "vram_mib",
            value(ratio(hardware.get("gpu_mem_used"), Some(MIB), 1.0)),
        ),
        ("first_token_ms", value(first)),
        ("prompt_ms", value(number(last("prompt_ms")))),
        ("prompt_tokens", value(number(last("prompt_tokens")))),
        ("reused_tokens", value(number(last("reused")))),
        (
            "reuse_percent",
            value(ratio(
                last("reused"),
                number(last("prompt_tokens")),
                PERCENT,
            )),
        ),
        (
            "tokens_per_second",
            value(ratio(
                last("output_tokens"),
                number(last("decode_ms")),
                1000.0,
            )),
        ),
        (
            "draft_acceptance_percent",
            value(ratio(
                last("drafts_accepted"),
                number(last("drafts_offered")),
                PERCENT,
            )),
        ),
    ];
    entries
        .map(|(key, value)| (key.to_owned(), value))
        .into_iter()
        .collect()
}

/// The values for people, with the memory of the whole computer apart from the request.
pub fn lines(data: &Map<String, Value>) -> String {
    let show = |key: &str, unit: &str| {
        let text = number(data.get(key)).map(grouped);
        text.map_or_else(|| "unknown".into(), |text| text + unit)
    };
    let drafting = data["drafting"].as_str().unwrap_or("unknown");
    format!(
        "Strata context {} tokens, drafting {drafting}\n\
         Machine RAM used {}, VRAM used {}\n\
         Last request · first token {}, prompt {}, reused {}, decode {}, drafts accepted {}\n",
        show("context", ""),
        show("ram_mib", " MiB"),
        show("vram_mib", " MiB"),
        show("first_token_ms", " ms"),
        show("prompt_ms", " ms"),
        show("reuse_percent", "%"),
        show("tokens_per_second", " tok/s"),
        show("draft_acceptance_percent", "%"),
    )
}

/// A number with a comma before each three digits and at most two decimals.
fn grouped(number: f64) -> String {
    let text = format!("{number:.2}");
    let (whole, part) = text.split_once('.').unwrap_or((&text, ""));
    let mut said = String::new();
    for (at, digit) in whole.chars().enumerate() {
        if at > 0 && (whole.len() - at) % 3 == 0 {
            said.push(',');
        }
        said.push(digit);
    }
    let part = part.trim_end_matches('0');
    if !part.is_empty() {
        said = said + "." + part;
    }
    said
}
