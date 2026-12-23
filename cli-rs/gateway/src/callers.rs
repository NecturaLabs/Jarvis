//! What the people in a call may have Jarvis do (ADR 0078): one list for what the model sees, what
//! this client carries out, and what the server does on Spotify.
use crate::http::Failure;
use jarvis_contracts::{CALLERS, CATALOG};
use serde_json::Value;
use std::sync::LazyLock;

static RULES: LazyLock<Value> =
    LazyLock::new(|| serde_json::from_str(CALLERS).expect("checked list"));
static CATALOGUE: LazyLock<Value> =
    LazyLock::new(|| serde_json::from_str(CATALOG).expect("checked tool catalog"));

/// The arguments that are theirs, each with `true` or its only values. None: not their tool.
fn theirs(name: &str) -> Option<&'static serde_json::Map<String, Value>> {
    RULES["tools"].get(name)?.as_object()
}

/// Whether callers may have this done. A tool, argument or value that is not listed is refused.
pub fn may(name: &str, args: &Value) -> bool {
    let (Some(rules), Some(args)) = (theirs(name), args.as_object()) else {
        return false;
    };
    args.iter().all(|(field, value)| match rules.get(field) {
        Some(Value::Array(values)) => values.contains(value),
        rule => rule == Some(&Value::Bool(true)),
    })
}

fn said(what: &str) -> &'static str {
    RULES[what].as_str().expect("checked list")
}
/// What the model reads instead of the result.
pub fn refusal() -> &'static str {
    said("refusal")
}

/// The file in the runtime folder that is locked while they are heard.
pub fn running() -> &'static str {
    said("running")
}

/// The words of a failure for callers. How the user's account stands is not theirs to know: its
/// limits, a pause, the terms, the sign-in. Those are most of what the server refuses with.
pub(crate) fn failure(error: &Failure) -> &str {
    let plain = [
        "invalid_arguments",
        "not_found",
        "tool_disabled",
        "cancelled",
        "timeout",
        "network",
        "unsupported",
        "invalid_response",
    ];
    if error.status == 0 && plain.contains(&error.code.as_str()) {
        &error.message
    } else {
        said("failed")
    }
}

/// Every tool of the catalog that callers do not get.
pub fn refused() -> impl Iterator<Item = &'static str> {
    let tools = CATALOGUE["tools"].as_array().into_iter().flatten();
    tools
        .filter_map(|tool| tool["schema"]["function"]["name"].as_str())
        .filter(|name| theirs(name).is_none())
}

/// Their Spotify tools as the model reads them, only with the arguments and values that are theirs.
pub fn schemas() -> Vec<Value> {
    let tools = CATALOGUE["tools"].as_array().into_iter().flatten();
    tools
        .filter(|tool| tool["group"] == "music")
        .filter_map(|tool| {
            let name = tool["schema"]["function"]["name"].as_str()?;
            Some(schema(name, &tool["schema"], theirs(name)?))
        })
        .collect()
}

fn schema(name: &str, whole: &Value, rules: &serde_json::Map<String, Value>) -> Value {
    let mut schema = whole.clone();
    let function = &mut schema["function"];
    if let Some(words) = RULES["descriptions"].get(name) {
        function["description"] = words.clone();
    }
    if let Some(fields) = function["parameters"]["properties"].as_object_mut() {
        fields.retain(|field, _| rules.contains_key(field));
        for (field, values) in rules.iter().filter(|(_, rule)| rule.is_array()) {
            fields[field]["enum"] = values.clone();
        }
    }
    schema
}

#[cfg(test)]
mod tests {
    use super::*;
    use jarvis_engine::{Abilities, Given, Settings, tools};
    use serde_json::json;

    fn listed() -> Vec<&'static str> {
        let tools = RULES["tools"].as_object().unwrap();
        tools.keys().map(String::as_str).collect()
    }

    #[test]
    fn the_whole_catalog_is_decided_and_only_the_list_is_theirs() {
        let known: Vec<_> = refused().collect();
        let catalog = CATALOGUE["tools"].as_array().unwrap();
        assert_eq!(listed().len() + known.len(), catalog.len());
        for tool in catalog {
            let name = tool["schema"]["function"]["name"].as_str().unwrap();
            assert_eq!(may(name, &json!({})), listed().contains(&name), "{name}");
            assert_eq!(may(name, &json!({})), !known.contains(&name), "{name}");
        }
        for name in ["", "no_such_tool", "spotify", "Spotify_play", "pc_open"] {
            assert!(!may(name, &json!({})), "{name}");
        }
        for args in [Value::Null, json!([]), json!("x")] {
            assert!(!may("spotify_pause", &args));
        }
    }

    #[test]
    fn some_arguments_and_values_of_their_tools_are_refused_too() {
        let play = |kind| may("spotify_play", &json!({"kind":kind,"query":"focus"}));
        assert!(play("playlist"));
        assert!(!play("liked") && !play("LIKED"));
        assert!(!may(
            "spotify_play",
            &json!({"kind":"track","Kind":"liked"})
        ));
        for more in [json!(true), json!(1), json!("false"), Value::Null] {
            assert!(!may("spotify_now_playing", &json!({"more":more})), "{more}");
        }
        assert!(!may("spotify_resume", &json!({"device":"Kitchen"})));
        // What the catalog gets later is theirs only when somebody says so.
        for name in listed() {
            assert!(!may(name, &json!({"new":true})), "{name}");
        }
    }

    #[test]
    fn a_failure_says_nothing_about_the_users_account() {
        for (status, code, words) in [
            (429, "limit", "Usage limit reached. Resets at 14:00."),
            (403, "paused", "This account is paused."),
            (403, "terms", "Accept the terms of use."),
            (401, "invalid_token", "Sign in again."),
            (0, "expired_token", "Your sign-in expired."),
            (0, "storage", "Could not read the sign-in."),
        ] {
            let mut error = Failure::new(code, words);
            error.status = status;
            assert_eq!(failure(&error), said("failed"), "{code}");
        }
        for code in ["invalid_arguments", "not_found"] {
            let about_the_request = Failure::new(code, "Name a city.");
            assert_eq!(failure(&about_the_request), "Name a city.", "{code}");
        }
    }

    #[test]
    fn the_model_sees_exactly_their_tools_and_values() {
        let given = Given::default().narrow(schemas()).unwrap();
        let settings = Settings {
            denied: refused().map(str::to_owned).collect(),
            ..Settings::default()
        };
        // Everything a computer could have. The list alone decides.
        let all = Abilities {
            saves_notes: true,
            documents: true,
            serves_sites: true,
            ..Abilities::default()
        };
        for (mode, access) in [("ask", false), ("yolofr", true)] {
            let groups = ["music", "workspace", "sites"].map(str::to_owned);
            let seen = tools::schemas(&given, &settings, mode, access, &all, &|_| true, &groups);
            let mut names: Vec<_> = seen
                .iter()
                .map(|tool| tool["function"]["name"].as_str().unwrap())
                .collect();
            let mut known = listed();
            names.sort_unstable();
            known.sort_unstable();
            assert_eq!(names, known, "{mode}");
            for tool in &seen {
                let function = &tool["function"];
                let name = function["name"].as_str().unwrap();
                let fields = function["parameters"]["properties"].as_object().unwrap();
                assert!(fields.keys().eq(theirs(name).unwrap().keys()), "{name}");
            }
            let text = json!(seen).to_string();
            for word in ["liked", "\"more\"", "queue, and volume", "device"] {
                assert!(!text.contains(word), "{word}");
            }
        }
    }
}
