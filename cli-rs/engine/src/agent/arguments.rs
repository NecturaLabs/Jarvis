//! The arguments of a call, checked against the tool's schema.
use super::*;

/// Longest section one `write_file` call may carry. The model is asked for shorter ones.
pub(super) const MAX_WRITE: u64 = 64 * 1024;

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
            json!({"query":"x","context":5}),
        ] {
            assert!(why(args).starts_with("Not run: "));
        }
    }
}
