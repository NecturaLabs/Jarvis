//! What was measured of a page that the user builds, and what one measurement must show
//! (`web/inspection.py`). Nothing that a page says is a command.

use jarvis_gate::Args;
use jarvis_records::bytes;
use serde_json::{Map, Value};

/// The numbers that a measurement always has.
const SIZES: [&str; 7] = [
    "x",
    "y",
    "width",
    "height",
    "pageWidth",
    "pageHeight",
    "inner",
];
const OK: u64 = 200;

/// The outcome of a look at a preview, or of something done there.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Observed {
    /// What tells this build of the page from others. Empty when a part of it was missing.
    pub build: String,
    /// What the call was to show.
    pub check: String,
    /// The page raised an error, or nobody knows whether it did.
    pub has_errors: bool,
    /// What tells the state before from others. Empty when that is not known whole.
    pub initial: String,
    pub viewport: (u64, u64),
}

/// What the browser is told for one action in a preview, nothing for a click, typing and a mere look. Its
/// arguments fit the tool. None: they are not those of that action.
pub fn commands(args: &Args) -> Option<Vec<Vec<String>>> {
    let action = args.get("action").and_then(Value::as_str);
    let given = args.keys().map(String::as_str);
    let given: Vec<_> = given
        .filter(|name| !matches!(*name, "action" | "expect"))
        .collect();
    let has = |name: &str| given.contains(&name);
    let only = |known: &[&str]| given.iter().all(|name| known.contains(name));
    let number = |name: &str| args.get(name).map_or_else(|| "0".into(), Value::to_string);
    let moves = |name: &str| {
        args.get(name)
            .and_then(Value::as_i64)
            .is_some_and(|by| by != 0)
    };
    let one = |words: &[&str]| Some(vec![words.iter().map(|word| (*word).to_owned()).collect()]);
    match action.unwrap_or("element") {
        "element" if has("element") && only(&["element", "text", "submit"]) => Some(Vec::new()),
        "key" if has("key") && only(&["key"]) => one(&["press", args["key"].as_str()?]),
        "wheel" if only(&["dx", "dy"]) && (moves("dx") || moves("dy")) => {
            one(&["mouse", "wheel", &number("dy"), &number("dx")])
        }
        "resize" if has("width") && has("height") && only(&["width", "height"]) => {
            one(&["set", "viewport", &number("width"), &number("height")])
        }
        "reload" if given.is_empty() => one(&["reload"]),
        "observe" if given.is_empty() => Some(Vec::new()),
        _ => None,
    }
}

/// What tells one state of a page from others. Its text is not kept, and the number that a session gave
/// what has the focus says nothing. Empty when the state is not known whole.
pub fn initial_state(before: &Map<String, Value>) -> String {
    let is_whole = before.get("controls").and_then(Value::as_str);
    if is_whole.is_none_or(str::is_empty) {
        return String::new();
    }
    let mut stable = before.clone();
    stable.remove("focusId");
    stable.sort_keys();
    bytes::hex(&bytes::sha256(Value::Object(stable).to_string().as_bytes()))
}

pub fn is_loaded(state: &Map<String, Value>) -> bool {
    state.get("status").and_then(Value::as_u64) == Some(OK)
}

/// Whether two whole measurements of one build show what was expected.
pub fn compare(before: &Map<String, Value>, after: &Map<String, Value>, expect: &str) -> bool {
    let size = |of: &Map<String, Value>, name: &str| of.get(name).and_then(Value::as_f64);
    let is_whole = |of| is_loaded(of) && SIZES.iter().all(|name| size(of, name).is_some());
    if !is_whole(before) || !is_whole(after) {
        return false;
    }
    let of = |name| {
        (
            size(before, name).unwrap_or(0.0),
            size(after, name).unwrap_or(0.0),
        )
    };
    let ((x, new_x), (y, new_y), (inner, new_inner)) = (of("x"), of("y"), of("inner"));
    let is = |name: &str| after.get(name).and_then(Value::as_bool);
    let has_focus = |of: &Map<String, Value>| {
        let id = of.get("focusId").and_then(Value::as_str);
        id.filter(|id| !id.is_empty()).map(str::to_owned)
    };
    let focus = || {
        let is_none = is("bodyFocus") == Some(true);
        has_focus(before).zip(has_focus(after)).filter(|_| !is_none)
    };
    match expect {
        "down" => new_y > y,
        "up" => new_y < y,
        "right" => new_x > x,
        "left" => new_x < x,
        "stationary" => (new_x, new_y) == (x, y),
        "inner_scroll" => inner >= 0.0 && new_inner > inner,
        "fits" => {
            let (page, screen) = (of("pageWidth").1, of("width").1);
            page > 0.0 && page <= screen
        }
        "dialog_open" => is("dialog") == Some(true),
        "dialog_closed" => is("dialog") == Some(false),
        "focus_inside" => is("dialog") == Some(true) && is("inDialog") == Some(true),
        "focus_selected" => is("focusSelected") == Some(true),
        "focus_kept" => focus().is_some_and(|(old, new)| old == new),
        "focus_moved" => focus().is_some_and(|(old, new)| old != new),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    fn map(value: Value) -> Map<String, Value> {
        value.as_object().unwrap().clone()
    }

    fn with(more: Value) -> Map<String, Value> {
        let mut state = map(json!({
            "x": 0, "y": 0, "width": 390, "height": 600, "inner": -1, "pageWidth": 390,
            "pageHeight": 900, "status": 200,
        }));
        state.extend(map(more));
        state
    }

    #[test]
    fn an_action_takes_its_own_arguments_and_no_others() {
        for (args, said) in [
            (json!({"element": "e1", "text": "a", "submit": false}), ""),
            (json!({"action": "observe", "expect": "fits"}), ""),
            (json!({"action": "key", "key": "Tab"}), "press Tab"),
            (json!({"action": "wheel", "dy": 400}), "mouse wheel 400 0"),
            (
                json!({"action": "wheel", "dx": -3, "dy": 0}),
                "mouse wheel 0 -3",
            ),
            (
                json!({"action": "resize", "width": 390, "height": 844}),
                "set viewport 390 844",
            ),
            (json!({"action": "reload"}), "reload"),
        ] {
            let commands = commands(&map(args)).unwrap();
            assert_eq!(commands.concat().join(" "), said);
        }
        for args in [
            json!({}),
            json!({"action": "wheel", "dy": 2, "key": "Tab"}),
            json!({"action": "wheel", "dy": 0}),
            json!({"action": "key"}),
            json!({"action": "resize", "width": 390}),
            json!({"action": "observe", "element": "e1"}),
            json!({"element": "e1", "key": "Tab"}),
        ] {
            assert_eq!(commands(&map(args.clone())), None, "{args}");
        }
    }

    #[test]
    fn a_measurement_shows_only_what_it_has() {
        let before = with(json!({"focusId": "a"}));
        for (after, expect, shows) in [
            (json!({"y": 5}), "down", true),
            (json!({"y": 5}), "up", false),
            (json!({"x": 5}), "right", true),
            (json!({"x": -5}), "left", true),
            (json!({}), "stationary", true),
            (json!({"y": 1}), "stationary", false),
            (json!({}), "fits", true),
            (json!({"pageWidth": 391}), "fits", false),
            (json!({"inner": 9}), "inner_scroll", false), // nothing scrolled there before
            (json!({"dialog": true}), "dialog_open", true),
            (json!({}), "dialog_closed", false),
            (json!({"dialog": false}), "dialog_closed", true),
            (
                json!({"dialog": true, "inDialog": true}),
                "focus_inside",
                true,
            ),
            (json!({"inDialog": false}), "focus_inside", false),
            (json!({"focusSelected": true}), "focus_selected", true),
            (json!({}), "focus_selected", false),
            (json!({"focusId": "a"}), "focus_kept", true),
            (json!({"focusId": "b"}), "focus_moved", true),
            (
                json!({"focusId": "b", "bodyFocus": true}),
                "focus_moved",
                false,
            ),
            (json!({}), "focus_moved", false),
            (json!({"y": 5}), "", false),
        ] {
            assert_eq!(
                compare(&before, &with(after.clone()), expect),
                shows,
                "{after} {expect}"
            );
        }
        let missing = map(json!({"status": 200}));
        assert!(!compare(&missing, &missing, "stationary"));
        assert!(!compare(
            &before,
            &with(json!({"status": 404})),
            "stationary"
        ));
    }

    #[test]
    fn a_state_is_told_from_others_without_its_session() {
        let state = |focus: &str, y: u64| {
            initial_state(&with(json!({"controls": "c", "focusId": focus, "y": y})))
        };
        assert_eq!(state("a", 1), state("b", 1));
        assert_ne!(state("a", 1), state("a", 2));
        assert_eq!(initial_state(&with(json!({"controls": ""}))), "");
    }
}
