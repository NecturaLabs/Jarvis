//! What the people in a call may have Jarvis do (ADR 0078): one list for what the model sees, what
//! this client carries out, and what the server does on Spotify.
use jarvis_contracts::{CALLERS, CATALOG};
use jarvis_engine::given::Definition;
use serde_json::{Value, json};
use std::sync::LazyLock;

static RULES: LazyLock<Value> =
    LazyLock::new(|| serde_json::from_str(CALLERS).expect("checked list"));
static CATALOGUE: LazyLock<Value> =
    LazyLock::new(|| serde_json::from_str(CATALOG).expect("checked tool catalog"));

fn is_theirs(name: &str) -> bool {
    let tools = RULES["tools"].as_array().into_iter().flatten();
    tools.into_iter().any(|known| known == name)
}

/// Whether callers may have this done. What is not listed is refused.
pub fn may(name: &str, args: &Value) -> bool {
    let Some(args) = args.as_object().filter(|_| is_theirs(name)) else {
        return false;
    };
    let rules = RULES["values"][name].as_object().into_iter().flatten();
    rules.into_iter().all(|(field, allowed)| {
        args.get(field)
            .is_none_or(|value| allowed.as_array().is_some_and(|all| all.contains(value)))
    })
}

/// What the model reads instead of the result.
pub fn refusal() -> &'static str {
    RULES["refusal"].as_str().expect("checked list")
}

/// Every tool of the catalog that callers do not get.
pub fn refused() -> impl Iterator<Item = &'static str> {
    let tools = CATALOGUE["tools"].as_array().into_iter().flatten();
    tools
        .filter_map(|tool| tool["schema"]["function"]["name"].as_str())
        .filter(|name| !is_theirs(name))
}

/// Their Spotify tools as the model reads them: there from the start, since the tool that loads
/// others is refused, and only with the values that are theirs.
pub fn definitions() -> Vec<(String, Definition)> {
    let tools = CATALOGUE["tools"].as_array().into_iter().flatten();
    tools
        .filter(|tool| tool["group"] == "music")
        .filter_map(|tool| {
            let name = tool["schema"]["function"]["name"].as_str()?;
            is_theirs(name).then(|| (name.to_owned(), definition(name, tool)))
        })
        .collect()
}

fn definition(name: &str, tool: &Value) -> Definition {
    let mut schema = tool["schema"].clone();
    let function = &mut schema["function"];
    if let Some(words) = RULES["descriptions"].get(name) {
        function["description"] = words.clone();
    }
    for (field, allowed) in RULES["values"][name].as_object().into_iter().flatten() {
        let fields = &mut function["parameters"]["properties"];
        if *allowed == json!([false]) {
            // Nothing is left to choose.
            fields.as_object_mut().and_then(|all| all.remove(field));
        } else {
            fields[field]["enum"] = allowed.clone();
        }
    }
    let verbatim = tool["verbatim"].clone();
    serde_json::from_value(
        json!({"schema":schema,"group":"core","effect":tool["effect"],
        "targets":tool["targets"],"verbatim":verbatim,"origin":"spotify"}),
    )
    .expect("checked tool catalog")
}

#[cfg(test)]
mod tests {
    use super::*;
    use jarvis_engine::{Abilities, Given, Settings, tools};

    #[test]
    fn the_whole_catalog_is_decided_and_only_the_list_is_theirs() {
        let listed: Vec<_> = RULES["tools"].as_array().unwrap().iter().collect();
        let refused: Vec<_> = refused().collect();
        let catalog = CATALOGUE["tools"].as_array().unwrap();
        assert_eq!(listed.len() + refused.len(), catalog.len());
        for tool in catalog {
            let name = tool["schema"]["function"]["name"].as_str().unwrap();
            assert_eq!(may(name, &json!({})), listed.iter().any(|n| *n == name));
            assert_eq!(may(name, &json!({})), !refused.contains(&name), "{name}");
        }
        for name in ["", "no_such_tool", "spotify", "Spotify_play", "pc_open"] {
            assert!(!may(name, &json!({})), "{name}");
        }
        for args in [Value::Null, json!([]), json!("x")] {
            assert!(!may("spotify_pause", &args));
        }
    }

    #[test]
    fn some_values_of_their_tools_are_refused_too() {
        assert!(may(
            "spotify_play",
            &json!({"kind":"playlist","query":"focus"})
        ));
        assert!(!may("spotify_play", &json!({"kind":"liked"})));
        assert!(!may("spotify_play", &json!({"kind":"LIKED"})));
        assert!(may("spotify_now_playing", &json!({"more":false})));
        for more in [json!(true), json!(1), json!("false"), Value::Null] {
            assert!(!may("spotify_now_playing", &json!({"more":more})), "{more}");
        }
    }

    #[test]
    fn the_model_sees_exactly_their_tools_and_values() {
        let given = Given::new(definitions()).unwrap();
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
            let mut listed: Vec<_> = RULES["tools"].as_array().unwrap().iter().collect();
            names.sort_unstable();
            listed.sort_by_key(|name| name.as_str());
            assert_eq!(json!(names), json!(listed), "{mode}");
            let text = json!(seen).to_string();
            for word in ["liked", "\"more\"", "queue, and volume"] {
                assert!(!text.contains(word), "{word}");
            }
        }
    }
}
