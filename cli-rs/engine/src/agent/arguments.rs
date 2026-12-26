//! The arguments of a call, checked against the tool's schema.
use super::*;

/// Longest section one `write_file` call may carry. The model is asked for shorter ones.
pub(super) const MAX_WRITE: u64 = 64 * 1024;

/// How long to wait, and how many lines to show around a match. More than there can be is as good as the most.
const CLAMPED: [&str; 3] = ["timeout_s", "wait_s", "context"];

pub(super) fn trim_arg(value: &mut Value, key: &str) {
    if let Some(Value::String(text)) = value.get_mut(key) {
        *text = text.trim().to_owned();
    }
}

pub(super) fn validate(schemas: &[Value], name: &str, args: &mut Value) -> bool {
    let Some(schema) = schemas.iter().find(|s| s["function"]["name"] == name) else {
        return false;
    };
    if name == "no_action" {
        trim_arg(args, "reply");
    } else if name == "todo_write" {
        if let Some(rows) = args["todos"].as_str()
            && rows.trim_start().starts_with('[')
            && let Ok(decoded) = serde_json::from_str(rows)
        {
            args["todos"] = decoded;
        }
        if let Some(rows) = args["todos"].as_array_mut() {
            for row in rows {
                trim_arg(row, "status");
                trim_arg(row, "content");
            }
        }
    }
    let parameters = &schema["function"]["parameters"];
    if name == "search_files"
        && let Some(pattern) = args["regex"].as_str().map(str::to_owned)
        && !pattern.is_empty()
    {
        // The pattern itself, where the call only asks whether the query is one.
        match pattern.as_str() {
            "true" | "false" => args["regex"] = json!(pattern == "true"),
            _ => {
                args["query"] = json!(pattern);
                args["regex"] = json!(true);
            }
        }
    }
    for key in CLAMPED {
        let range = &parameters["properties"][key];
        if let (Some(least), Some(most)) = (range["minimum"].as_i64(), range["maximum"].as_i64())
            && let Some(number) = args.get_mut(key)
            && let Some(asked) = number.as_i64()
        {
            *number = json!(asked.clamp(least, most));
        }
    }
    if name != "write_file" {
        return tools::valid(parameters, args);
    }
    // A longer section is already written, so take it. The tool has its own size limit.
    let mut parameters = parameters.clone();
    for key in ["content", "find"] {
        parameters["properties"][key]["maxLength"] = json!(MAX_WRITE);
    }
    tools::valid(&parameters, args)
}

/// Says which argument was wrong, so the next call can correct it. Never repeats a value.
pub(super) fn invalid_reason(schemas: &[Value], name: &str, args: &Value) -> Option<String> {
    let Some(schema) = schemas.iter().find(|s| s["function"]["name"] == name) else {
        return Some(TEXTS.at("request").at("no_such_tool").words().into());
    };
    let Some(map) = args.as_object() else {
        return Some("The arguments were not a complete JSON object. Send the call again.".into());
    };
    let spec = &schema["function"]["parameters"];
    let missing = |key: &&str| !map.contains_key(*key);
    if let Some(key) = spec["required"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .find(missing)
    {
        return Some(format!("Not run: {key} is missing."));
    }
    for (key, value) in map {
        let Some(field) = spec["properties"].get(key) else {
            let known: Vec<_> = spec["properties"].as_object()?.keys().cloned().collect();
            // The name comes from the model. Only a plain one is worth repeating.
            let plain = key.len() <= 32 && key.bytes().all(|b| b.is_ascii_lowercase() || b == b'_');
            return Some(format!(
                "Not run: {} is not an argument of {name}. Leave it out and use only {}.",
                if plain { key.as_str() } else { "one of them" },
                known.join(", ")
            ));
        };
        if tools::valid(field, value) {
            continue;
        }
        let limit = if name == "write_file" && matches!(key.as_str(), "content" | "find") {
            Some(MAX_WRITE)
        } else {
            field["maxLength"].as_u64()
        };
        let size = value.as_str().map(|s| s.chars().count() as u64);
        if let (Some(size), Some(limit)) = (size, limit) {
            if size > limit {
                return Some(format!(
                    "Not run: {key} has {size} characters and the limit is {limit}."
                ));
            }
            if name == "write_file" {
                continue;
            }
        }
        if let Some(choices) = field["enum"].as_array() {
            let choices: Vec<_> = choices.iter().filter_map(Value::as_str).collect();
            return Some(format!(
                "Not run: {key} must be one of {}.",
                choices.join(", ")
            ));
        }
        return Some(match field["description"].as_str() {
            Some(allowed) if field["pattern"].is_string() => {
                format!("Not run: {key} is not valid. {allowed}")
            }
            _ => format!("Not run: {key} is not valid."),
        });
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_pattern_in_place_of_the_flag_is_what_is_searched_for() {
        let spec = tools::CATALOG["tools"].as_array().unwrap();
        let schemas: Vec<_> = spec.iter().map(|tool| tool["schema"].clone()).collect();
        for (args, wanted) in [
            (
                json!({"regex":"share\\(","path":"a"}),
                json!({"query":"share\\(","regex":true,"path":"a"}),
            ),
            (
                json!({"regex":"share\\(","query":"share"}),
                json!({"query":"share\\(","regex":true}),
            ),
            (
                json!({"regex":"true","query":"a.b"}),
                json!({"query":"a.b","regex":true}),
            ),
            (
                json!({"regex":false,"query":"a.b"}),
                json!({"query":"a.b","regex":false}),
            ),
        ] {
            let mut given = args.clone();
            assert!(validate(&schemas, "search_files", &mut given), "{args}");
            assert_eq!(given, wanted);
        }
    }

    #[test]
    fn a_number_past_its_range_is_no_reason_to_refuse_a_call() {
        let spec = tools::CATALOG["tools"].as_array().unwrap();
        let schemas: Vec<_> = spec.iter().map(|tool| tool["schema"].clone()).collect();
        for (name, key, asked, given) in [
            ("run_command", "timeout_s", json!(3600), json!(600)),
            ("run_command", "timeout_s", json!(0), json!(1)),
            ("run_command", "timeout_s", json!(30), json!(30)),
            ("command_output", "wait_s", json!(300), json!(60)),
            ("search_files", "context", json!(8), json!(3)),
        ] {
            let mut args = json!({key:asked});
            args[match name {
                "run_command" => "command",
                "search_files" => "query",
                _ => "id",
            }] = json!("b1");
            assert!(validate(&schemas, name, &mut args), "{args}");
            assert_eq!(args[key], given);
        }
        let mut args = json!({"command":"ls","timeout_s":"long"});
        assert!(!validate(&schemas, "run_command", &mut args));
    }

    #[test]
    fn a_tool_that_needs_no_argument_says_which_one_was_wrong() {
        let spec = tools::CATALOG["tools"].as_array().unwrap();
        let schemas: Vec<_> = spec.iter().map(|tool| tool["schema"].clone()).collect();
        let why = |args: Value| invalid_reason(&schemas, "search_files", &args).unwrap();
        let named = why(json!({"pattern":"ferry"}));
        assert!(
            named.starts_with("Not run: pattern is not an argument"),
            "{named}"
        );
        assert!(named.contains("query") && named.contains("glob"), "{named}");
        for args in [
            json!({"query":"x","mode":"lines"}),
            json!({"query":"x","context":"some"}),
        ] {
            assert!(why(args).starts_with("Not run: "));
        }
    }
}
