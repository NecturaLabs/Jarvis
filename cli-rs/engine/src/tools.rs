//! One catalog for discovery, model schema selection and dispatch checks.
use crate::{Abilities, Given, Settings, given::KEPT};
use serde_json::{Value, json};
use std::sync::LazyLock;

pub static CATALOG: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(jarvis_contracts::CATALOG).expect("checked tool catalog")
});
pub fn lookup(name: &str) -> Option<&'static Value> {
    CATALOG["tools"]
        .as_array()?
        .iter()
        .find(|tool| tool["schema"]["function"]["name"] == name)
}
/// The texts of a call that say what it acts on, also those in lists. Unless the catalog names
/// their arguments, that is every text that is neither a choice from a list nor the work itself,
/// such as what a file holds.
pub fn targets<'a>(spec: &Value, args: &'a Value) -> Vec<&'a str> {
    let fields = &spec["schema"]["function"]["parameters"]["properties"];
    let mut out = vec![];
    for (name, value) in args.as_object().into_iter().flatten() {
        if names_target(spec, name) {
            free_text(&fields[name], value, &mut out);
        }
    }
    out
}
/// Whether any argument of a tool can name what it acts on.
pub fn targeted(spec: &Value) -> bool {
    let fields = &spec["schema"]["function"]["parameters"]["properties"];
    let mut fields = fields.as_object().into_iter().flatten();
    fields.any(|(name, field)| names_target(spec, name) && holds_text(field))
}
fn names_target(spec: &Value, name: &str) -> bool {
    let listed = |key: &str| {
        let names = spec[key].as_array();
        names.is_some_and(|names| names.iter().any(|known| known == name))
    };
    if spec["targets"].is_array() {
        listed("targets")
    } else {
        !listed("verbatim")
    }
}
/// Whether a value of this field can hold what `free_text` finds in it.
fn holds_text(field: &Value) -> bool {
    match field["type"].as_str() {
        Some("string") => field["enum"].is_null(),
        Some("array") => holds_text(&field["items"]),
        Some("object") => {
            let mut fields = field["properties"].as_object().into_iter().flatten();
            fields.any(|(_, field)| holds_text(field))
        }
        Some(_) => false,
        None => field["type"].is_array() && field["enum"].is_null(),
    }
}
fn free_text<'a>(field: &Value, value: &'a Value, out: &mut Vec<&'a str>) {
    match value {
        Value::String(text) if field["enum"].is_null() => out.push(text),
        Value::Array(rows) => {
            for row in rows {
                free_text(&field["items"], row, out);
            }
        }
        Value::Object(map) => {
            for (key, value) in map {
                free_text(&field["properties"][key], value, out);
            }
        }
        _ => {}
    }
}
/// Where the text of a result of the catalog's tools comes from.
pub fn origin(name: &str) -> &'static str {
    if name.starts_with("web_") || name.starts_with("reddit_") {
        "web"
    } else if matches!(name, "run_command" | "command_output" | "stop_command") {
        "shell"
    } else if name.starts_with("spotify_") {
        "spotify"
    } else if name == "disk_health" {
        "disk"
    } else {
        "file"
    }
}
pub fn media(name: &str) -> bool {
    name.starts_with("preview_") || name == "serve_site"
}
pub fn document(name: &str) -> bool {
    name.starts_with("redact_") || name.ends_with("_document")
}
/// Whether a tool runs on this computer.
pub fn local(name: &str) -> bool {
    media(name)
        || document(name)
        || matches!(
            name,
            "read_file"
                | "list_files"
                | "search_files"
                | "write_file"
                | "run_command"
                | "command_output"
                | "stop_command"
                | "calculate"
                | "read_guide"
                | "disk_health"
        )
}
/// Documents are read and written, and one of them needs a helper program.
pub fn documents_allowed(settings: &Settings) -> bool {
    !["read_file", "write_file", "run_command"]
        .iter()
        .any(|op| settings.denies(op))
}
/// A tool that the user did not switch off and that no mode would ever show, with what it lacks.
pub fn unusable(
    given: &Given,
    settings: &Settings,
    access: bool,
    abilities: &Abilities,
    available: &dyn Fn(&str) -> bool,
) -> Option<(String, String)> {
    let tools = || given.all();
    let groups: Vec<_> = tools()
        .filter_map(|tool| tool["group"].as_str().map(str::to_owned))
        .collect();
    let shown = schemas(
        given, settings, "ask", access, abilities, available, &groups,
    );
    let hidden = |tool: &&Value| {
        let name = tool["schema"]["function"]["name"].as_str();
        name != Some("use_tools")
            && !name.is_some_and(|name| settings.denies(name))
            && !shown
                .iter()
                .any(|schema| schema["function"]["name"].as_str() == name)
    };
    let tool = tools().find(hidden)?;
    let name = tool["schema"]["function"]["name"].as_str()?;
    let needs = match name {
        _ if document(name) => {
            "read_file, write_file, run_command and the ability documents".to_owned()
        }
        "serve_site" => {
            "use_tools, preview_open, run_command and the ability serves_sites".to_owned()
        }
        _ if media(name) => "use_tools, preview_open and a tool for files".to_owned(),
        "remember" => "the ability saves_notes".to_owned(),
        _ => "use_tools or a tool for files".to_owned(),
    };
    Some((name.to_owned(), needs))
}
/// Whether `valid` can check every rule of this schema.
pub fn checkable(spec: &Value) -> bool {
    let known = |key: &str, value: &Value| match key {
        "type" => ["object", "array", "string", "integer", "number", "boolean"]
            .iter()
            .any(|kind| value == kind),
        "description" => value.is_string(),
        // A word for the model about what happens without the argument, and no rule.
        "default" => true,
        "enum" => value.is_array(),
        "required" => value
            .as_array()
            .is_some_and(|names| names.iter().all(Value::is_string)),
        "properties" => value
            .as_object()
            .is_some_and(|fields| fields.values().all(checkable)),
        "additionalProperties" => value == false,
        "items" => checkable(value),
        "minItems" | "maxItems" | "minLength" | "maxLength" => value.is_u64(),
        "minimum" | "maximum" => value.is_number(),
        "pattern" => value
            .as_str()
            .is_some_and(|text| regex::Regex::new(text).is_ok()),
        _ => false,
    };
    spec["type"].is_string()
        && spec
            .as_object()
            .is_some_and(|rules| rules.iter().all(|(key, value)| known(key, value)))
}
/// Validate the advertised subset of JSON Schema before a call can reach a handler.
pub fn valid(spec: &Value, value: &Value) -> bool {
    if let Some(items) = spec["enum"].as_array()
        && !items.contains(value)
    {
        return false;
    }
    let size = |n: usize, lo: &str, hi: &str| {
        n >= spec[lo].as_u64().unwrap_or_default() as usize
            && n <= spec[hi].as_u64().unwrap_or(u64::MAX) as usize
    };
    match spec["type"].as_str() {
        Some("object") => value.as_object().is_some_and(|map| {
            spec["required"]
                .as_array()
                .into_iter()
                .flatten()
                .all(|k| k.as_str().is_some_and(|s| map.contains_key(s)))
                && map.iter().all(|(k, v)| {
                    spec["properties"]
                        .get(k)
                        .is_some_and(|child| valid(child, v))
                })
        }),
        Some("array") => value.as_array().is_some_and(|items| {
            size(items.len(), "minItems", "maxItems")
                && items.iter().all(|item| valid(&spec["items"], item))
        }),
        Some("string") => value.as_str().is_some_and(|s| {
            !s.contains('\0')
                && size(s.chars().count(), "minLength", "maxLength")
                && spec["pattern"].as_str().is_none_or(|pat| {
                    regex::Regex::new(&format!(r"\A(?:{pat})\z")).is_ok_and(|re| re.is_match(s))
                })
        }),
        Some("integer") => value.as_i64().is_some_and(|n| {
            n >= spec["minimum"].as_i64().unwrap_or(i64::MIN)
                && n <= spec["maximum"].as_i64().unwrap_or(i64::MAX)
        }),
        Some("number") => value.as_f64().is_some_and(|n| {
            n >= spec["minimum"].as_f64().unwrap_or(f64::MIN)
                && n <= spec["maximum"].as_f64().unwrap_or(f64::MAX)
        }),
        Some("boolean") => value.is_boolean(),
        _ => false,
    }
}
/// The tools a request may use. `available` says whether this computer can run one that needs a
/// helper program.
pub fn schemas(
    given: &Given,
    settings: &Settings,
    mode: &str,
    access: bool,
    abilities: &Abilities,
    available: &dyn Fn(&str) -> bool,
    loaded: &[String],
) -> Vec<Value> {
    let preview =
        access && !matches!(mode, "plan" | "read_only") && !settings.denies("preview_open");
    let mut active = Vec::new();
    let mut groups: Vec<(&str, bool, Vec<&str>)> = Vec::new();
    let mut deferred = Vec::new();
    for tool in given.all() {
        let name = tool["schema"]["function"]["name"].as_str().unwrap();
        let group = tool["group"].as_str().unwrap();
        if name == "use_tools" || settings.denies(name) {
            continue;
        }
        if matches!(mode, "plan" | "read_only") && tool["effect"] == true {
            continue;
        }
        // A tool that the other side defines needs nothing here, whatever its name is.
        let own = given.defined(name).is_none();
        // Its notes reach every later chat, so only the user's own chat can add one.
        if own && name == KEPT && !abilities.saves_notes {
            continue;
        }
        if own
            && !access
            && matches!(
                name,
                "list_files"
                    | "read_guide"
                    | "read_file"
                    | "write_file"
                    | "search_files"
                    | "run_command"
                    | "command_output"
                    | "stop_command"
            )
        {
            continue;
        }
        if own
            && matches!(name, "command_output" | "stop_command")
            && settings.denies("run_command")
        {
            continue;
        }
        if own
            && media(name)
            && (!preview
                || !available(name)
                || name == "serve_site"
                    && (!abilities.serves_sites || settings.denies("run_command")))
            || own
                && document(name)
                && (!abilities.documents
                    || !access
                    || !documents_allowed(settings)
                    || !available(name))
        {
            continue;
        }
        // Direct discovery still requires permission to load optional tools. A tool that the other side
        // defines waits for that only if it can be loaded.
        let loads = !settings.denies("use_tools");
        if group == "core" || (name == "read_guide" && loads) || (!own && !loads) {
            let mut schema = tool["schema"].clone();
            if own
                && name == "run_command"
                && !abilities.live_apps
                && let Some(fields) = schema["function"]["parameters"]["properties"].as_object_mut()
            {
                fields.remove("port");
            }
            active.push(schema);
        } else if loads {
            let at = groups.iter().position(|(known, ..)| *known == group);
            let at = at.unwrap_or_else(|| {
                groups.push((group, own, Vec::new()));
                groups.len() - 1
            });
            groups[at].2.push(name);
            if loaded.iter().any(|s| s == group) {
                deferred.push(tool["schema"].clone());
            }
        }
    }
    if !groups.is_empty() {
        let mut loader = lookup("use_tools").unwrap()["schema"].clone();
        let section = &mut loader["function"]["parameters"]["properties"]["groups"];
        let names: Vec<&str> = groups.iter().map(|(group, ..)| *group).collect();
        section["items"]["enum"] = json!(names);
        section["maxItems"] = json!(groups.len());
        let mut description = String::from("Load optional tools before calling them.");
        for (group, own, tools) in groups {
            let purpose = match group {
                "preview" if own => "Test a local page in an isolated browser",
                "preview" => {
                    "Look at a page or file of the workspace in an isolated browser, and try it"
                }
                "music" => "Control Spotify",
                "workspace" => {
                    "Work with remote files, or copy files there and back, only on request, not local project files"
                }
                "artifacts" if own => "Manage remote documents",
                "artifacts" => {
                    "Save a report, plan, notes or code for the user to keep, open or share, and list, change or delete what is saved"
                }
                "documents" => "Make, edit and redact Word, Excel and PDF files",
                "pictures" => {
                    "Find pictures and show them in the chat, which a web search cannot, look at them, watch a video"
                }
                "sites" if own => "Publish and manage the user's sites on Jarvis Web",
                "sites" => {
                    "The user's own pages and apps online: which there are, publish or update one, open it to everyone, take it offline"
                }
                _ => "Load this group’s tools",
            };
            description.push_str(&format!(" {group}: {purpose}"));
            // The rules of the other side name tools that are offered only once their group is loaded.
            if !own {
                description.push_str(&format!(" ({})", tools.join(", ")));
            }
            description.push('.');
        }
        loader["function"]["description"] = json!(description);
        active.push(loader);
    }
    active.extend(deferred);
    active
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn schema_rejects_invalid_calls_before_dispatch() {
        let check = |v: Value| {
            valid(
                &lookup("run_command").unwrap()["schema"]["function"]["parameters"],
                &v,
            )
        };
        assert!(check(json!({"mode":"check","command":"example"})));
        for value in [
            json!({}),
            json!({"command":"x","mode":"other"}),
            json!({"command":1}),
            json!({"command":"x","extra":true}),
        ] {
            assert!(!check(value));
        }
    }
    #[test]
    fn the_health_of_the_drives_may_be_read_in_every_mode() {
        let offers = |mode, access, settings: &Settings| {
            let abilities = Abilities::default();
            let all = schemas(
                &Given::default(),
                settings,
                mode,
                access,
                &abilities,
                &|_| true,
                &[],
            );
            all.iter()
                .any(|tool| tool["function"]["name"] == "disk_health")
        };
        let modes = ["plan", "read_only", "ask", "auto", "yolo", "yolofr"];
        assert!(
            modes
                .iter()
                .all(|mode| offers(mode, true, &Settings::default()))
        );
        assert!(offers("ask", false, &Settings::default())); // a folder without trust
        let mut denied = Settings::default();
        denied.denied.insert("disk_health".into());
        assert!(modes.iter().all(|mode| !offers(mode, true, &denied)));
    }
    #[test]
    fn a_group_of_the_other_side_names_its_tools() {
        let told = |given: &Given| {
            let (settings, abilities) = (Settings::default(), Abilities::default());
            let all = schemas(given, &settings, "yolo", true, &abilities, &|_| true, &[]);
            let mut all = all.into_iter().map(|tool| tool["function"].clone());
            let loader = all.find(|tool| tool["name"] == "use_tools").unwrap();
            loader["description"].as_str().unwrap().to_owned()
        };
        let find = json!({"schema": {"type": "function", "function": {"name": "find_picture",
            "description": "Find one.", "parameters": {"type": "object", "properties": {}}}},
            "group": "pictures", "effect": false});
        let find = serde_json::from_value(find).unwrap();
        let given = Given::new(vec![("find_picture".into(), find)]).unwrap();
        let (own, theirs) = (told(&Given::default()), told(&given));
        assert!(
            theirs.contains(" pictures: ") && theirs.contains(" (find_picture)."),
            "{theirs}"
        );
        assert!(!own.contains(" pictures: "), "{own}");
        assert!(
            own.contains(" artifacts: Manage remote documents."),
            "{own}"
        );
    }
}
