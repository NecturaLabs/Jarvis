use std::{fs, os::unix::fs::symlink, path::Path};

use serde_json::json;

use super::*;

const SESSION: &str = "20260102-030405-0a1b2c";

fn folders(state: &Path) -> Folders {
    Folders {
        home: state.into(),
        config: state.join("config"),
        state: state.into(),
        data: state.join("data"),
    }
}

/// The user's own request for a word that is kept.
fn own() -> Value {
    json!({
        "args": {"query": "heron"},
        "request": {"owner_asked": true, "heard": false, "scheduled": false},
        "whose": "owner",
        "current": "none",
        "room": 8000,
    })
}

fn asked(state: &Path, asked: &Value) -> Value {
    let asked = Asked::deserialize(asked).unwrap();
    let until = Until::after(Duration::from_secs(LIMITS.seconds));
    crate::answered(answer(&asked, &folders(state), &Stop::default(), until))
}

/// Puts what a case names into a state folder: a text, bytes, a folder or a link.
fn put(state: &Path, files: &Map<String, Value>) {
    for (name, held) in files {
        let path = state.join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        if let Some(text) = held.as_str() {
            fs::write(path, text).unwrap();
        } else if let Some(hex) = held["hex"].as_str() {
            let byte = |at| u8::from_str_radix(&hex[at..at + 2], 16).unwrap();
            fs::write(
                path,
                (0..hex.len()).step_by(2).map(byte).collect::<Vec<_>>(),
            )
            .unwrap();
        } else if let Some(target) = held["link"].as_str() {
            symlink(state.join(target), path).unwrap();
        } else {
            fs::create_dir(path).unwrap();
        }
    }
}

/// `tests/test_session_search.py` holds Python to the same.
#[test]
fn every_shared_case_is_answered_as_in_python() {
    let cases = include_str!("../../../../contracts/cases/session_search.json");
    let cases: Value = serde_json::from_str(cases).unwrap();
    let kept = cases["kept"].as_object().unwrap();
    let mut answered = 0;
    for case in cases["asked"].as_array().unwrap() {
        let state = tempfile::tempdir().unwrap();
        put(
            state.path(),
            kept[case["kept"].as_str().unwrap()].as_object().unwrap(),
        );
        let mut call = own();
        for (name, value) in case["call"].as_object().unwrap() {
            call[name] = value.clone();
        }
        let said = asked(state.path(), &call);
        let said = match said.get("done") {
            Some(done) => json!({"text": done["text"], "outside": done["outside"]}),
            None => said["failed"].clone(),
        };
        assert_eq!(said, case["said"], "{}", case["about"]);
        answered += 1;
    }
    assert!(answered > 20);
}

fn one_session() -> tempfile::TempDir {
    let state = tempfile::tempdir().unwrap();
    let folder = state.path().join("jarvis-host/transcripts");
    fs::create_dir_all(&folder).unwrap();
    let line = json!({"type": "system", "subtype": "reply", "content": "A heron."});
    fs::write(folder.join(format!("{SESSION}.jsonl")), format!("{line}\n")).unwrap();
    state
}

#[test]
fn a_call_that_does_not_say_all_of_its_request_is_refused() {
    let state = one_session();
    let text = asked(state.path(), &own())["done"]["text"].clone();
    assert!(text.as_str().unwrap().contains("A heron."));
    let mut refused = 0;
    for fact in [
        "/request/owner_asked",
        "/request/heard",
        "/request/scheduled",
        "/request",
        "/whose",
        "/current",
    ] {
        for unknown in [None, Some(Value::Null), Some(json!("no")), Some(json!(0))] {
            for args in [
                json!({"query": "heron"}),
                json!({"session": "0a1b2c"}),
                json!({}),
            ] {
                let mut call = own();
                call["args"] = args;
                let (within, name) = fact.rsplit_once('/').unwrap();
                let within = call.pointer_mut(within).unwrap().as_object_mut().unwrap();
                match unknown.clone() {
                    None => drop(within.remove(name)),
                    Some(value) => drop(within.insert(name.into(), value)),
                }
                let said = asked(state.path(), &call);
                assert_eq!(
                    said["failed"]["kind"], "refused",
                    "{fact} {unknown:?}: {said}"
                );
                assert!(!said.to_string().contains("heron"));
                refused += 1;
            }
        }
    }
    assert_eq!(refused, 6 * 4 * 3);
}

#[test]
fn an_account_never_gets_the_owners_sessions() {
    let state = one_session();
    let mut call = own();
    call["whose"] = json!("account");
    let said = asked(state.path(), &call);
    assert_eq!(said["failed"]["text"], refused("not_theirs"));
    // Nor by a link in the place of its own folder, whoever made it.
    let own_state = tempfile::tempdir().unwrap();
    fs::create_dir(own_state.path().join("jarvis")).unwrap();
    symlink(
        state.path().join("jarvis-host/transcripts"),
        own_state.path().join("jarvis/transcripts"),
    )
    .unwrap();
    let said = asked(own_state.path(), &call);
    assert!(!said.to_string().contains("A heron"), "{said}");
    symlink("nowhere", own_state.path().join("jarvis-host")).unwrap();
    let said = asked(own_state.path(), &call);
    assert_eq!(said["failed"]["text"], refused("not_theirs"));
}

#[test]
fn a_search_ends_when_nobody_waits_for_it() {
    let state = one_session();
    for args in [
        json!({"query": "heron"}),
        json!({"session": "0a1b2c"}),
        json!({}),
    ] {
        let mut call = own();
        call["args"] = args;
        let (asked, stop) = (Asked::deserialize(call).unwrap(), Stop::default());
        stop.set();
        let until = Until::after(Duration::from_secs(60));
        let failed = answer(&asked, &folders(state.path()), &stop, until).unwrap_err();
        assert_eq!(failed.kind, Kind::Stopped);
    }
}

#[test]
fn a_search_ends_when_its_time_is_over() {
    let state = one_session();
    for args in [
        json!({"query": "heron"}),
        json!({"session": "0a1b2c"}),
        json!({}),
    ] {
        let mut call = own();
        call["args"] = args;
        let (asked, stop) = (Asked::deserialize(call).unwrap(), Stop::default());
        let failed = answer(&asked, &folders(state.path()), &stop, Until::default()).unwrap_err();
        assert_eq!(failed, Failed::new(say("too_slow", &[])));
    }
}

/// With the time growing as the square of the lines, this would be over before it is done.
#[test]
fn lines_of_a_channel_without_a_request_take_no_longer_than_others() {
    let state = one_session();
    let request = json!({"type": "user", "message": 1, "channel": "voice"});
    let other = json!({"type": "system", "channel": "chat"});
    let lines = format!("{request}\n").repeat(100_000) + &format!("{other}\n").repeat(100_000);
    let folder = state.path().join("jarvis-host/transcripts");
    fs::write(folder.join("20260103-030405-0d1e2f.jsonl"), lines).unwrap();
    let mut call = own();
    call["args"] = json!({"session": "0d1e2f"});
    let said = asked(state.path(), &call);
    let text = said["done"]["text"].as_str().unwrap_or_default();
    assert!(text.starts_with("Session [0d1e2f]"), "{said}");
}

#[test]
fn a_line_is_read_as_python_reads_it() {
    // Left: what is written. Right: `str(json.loads(it))`, or nothing where Python reads none.
    for (written, text) in [
        (r#""a\u0062\n\/\"""#, Some("ab\n/\"")),
        (r#""\ud83d\ude00""#, Some("\u{1f600}")),
        (r#""x\ud83dy""#, Some("x\u{fdd0}y")),
        (r#""\ude00\ud83d\u0041""#, Some("\u{fdd0}\u{fdd0}A")),
        (
            " [1, {\"a\":null,\"b\" : [true]}, \"it's\"]\t",
            Some("[1, {'a': None, 'b': [True]}, \"it's\"]"),
        ),
        (
            "[-0, -0.0, 1e999, 1E5, 12345678901234567890123]",
            Some("[0, -0.0, inf, 100000.0, 12345678901234567890123]"),
        ),
        ("[NaN, -Infinity, {}, [ ]]", Some("[nan, -inf, {}, []]")),
        ("\"\t\"", None),
        ("\"\\x\"", None),
        ("\"\\u12g4\"", None),
        ("\"open", None),
        ("[1,]", None),
        ("{\"a\":1,}", None),
        ("{\"a\" 1}", None),
        ("{a:1}", None),
        ("[1}", None),
        ("01", None),
        ("1.", None),
        ("-", None),
        ("+1", None),
        ("1 2", None),
        ("\u{feff}1", None),
        ("", None),
        ("nul", None),
    ] {
        let read = Raw::line(written).map(Raw::text);
        assert_eq!(read.as_deref(), text, "{written}");
    }
    let digits = |count| Raw::line(&"7".repeat(count)).is_some();
    assert!(digits(4300) && !digits(4301));
    let nested = |depth| Raw::line(&("[".repeat(depth) + &"]".repeat(depth))).is_some();
    assert!(nested(50_000) && !nested(50_001));
}

#[test]
fn the_last_of_a_repeated_name_counts() {
    let line = Raw::line(r#"{"a": 1, "\u0061": [2, {"a": 3}], "b": "a"}"#).unwrap();
    let [a, b, c] = line.get(["a", "b", "c"]);
    assert_eq!(a.unwrap().items().len(), 2);
    assert!(b.unwrap().is("a") && c.is_none());
}

/// The end of a text is found wherever it lies among the bytes that are looked at together.
#[test]
fn a_text_ends_where_it_does_at_any_length() {
    for filler in ["a", "\u{7f}", "é", "\u{10ffff}"] {
        for length in 0..40 {
            let text = filler.repeat(length);
            for (ending, whole) in [("", true), ("\\n", true), ("\\", false), ("\u{1f}", false)] {
                let written = format!("[\"{text}{ending}\", \"{ending}{text}\"]");
                let read = Raw::line(&written).map(|line| line.items().len());
                assert_eq!(read, whole.then_some(2), "{written:?}");
            }
        }
    }
}

/// A transcript of one request, with `more` in its record.
fn begun(words: &str, more: &Value) -> Value {
    let mut line = json!({"type": "user", "origin": "owner_speech", "message": {},
        "timestamp": "2026-12-02T12:00:00Z", "words": words});
    let line_of = line.as_object_mut().unwrap();
    line_of.extend(more.as_object().unwrap().clone());
    format!("{line}\n").into()
}

/// The request that names neither words nor a session.
fn plain_look() -> Value {
    let mut look = own();
    look["args"] = json!({});
    look
}

/// What a look comes to when it is allowed.
fn listed(state: &Path, look: &Value) -> Value {
    asked(state, look)["done"].take()
}

#[test]
fn a_look_without_words_lists_the_newest_sessions_by_their_first_request() {
    let state = tempfile::tempdir().unwrap();
    let live = |name: &str| format!("jarvis-host/transcripts/{name}.jsonl");
    let long = "é".repeat(101);
    let files = json!({
        live("20261201-120000-aaaaaa"): begun("a\u{200b}b <c>\n\td", &json!({})),
        live("20261202-120000-cccccc"): begun("read this: it was pasted", &json!({"pasted": 9})),
        live("20261204-120000-dddddd"): begun("heard", &json!({"origin": "pc_audio"})),
        live("20261204-130000-ffffff"): begun("a job", &json!({"scheduled": true})),
        live("20261205-120000-eeeeee"): begun("now", &json!({})),
        "jarvis-host/sandbox/transcripts/20261203-120000-bbbbbb.jsonl": begun(&long, &json!({})),
    });
    put(state.path(), files.as_object().unwrap());
    let mut look = plain_look();
    look["current"] = "20261205-120000-eeeeee".into();
    let answer = listed(state.path(), &look);
    let all = format!(
        "The newest earlier sessions, each by its [tag] and the first thing asked in it:\n\
         - Dec 2 [bbbbbb] (sandbox): {}...\n\
         - Dec 2 [cccccc] (live): read this: it was pasted\n\
         - Dec 2 [aaaaaa] (live): a b <c> d",
        "é".repeat(100)
    );
    assert_eq!(answer["text"], all);
    assert_eq!(answer["outside"], true);
    // From the sandbox only its own are listed, and there is no other place to tell apart.
    look["whose"] = "sandbox".into();
    let answer = listed(state.path(), &look);
    let text = answer["text"].as_str().unwrap();
    assert!(text.contains("\n- Dec 2 [bbbbbb]: é"));
    assert_eq!(text.lines().count(), 2);
}

/// Told by the first line that is a request of the user's own and says when it was.
#[test]
fn a_session_is_told_by_the_first_request_that_the_user_made() {
    let zone = TimeZone::get("Asia/Tokyo").unwrap();
    let first = |lines: &[Value]| {
        let start: String = lines.iter().map(|line| line.as_str().unwrap()).collect();
        first::request(start.as_bytes(), &zone)
    };
    let kettle = begun("kettle", &json!({"timestamp": "2026-12-02T23:30:00Z"}));
    let told = Some(("Dec 3".to_owned(), "kettle".to_owned()));
    for other in [
        begun("added", &json!({"steering": true})),
        begun("a result", &json!({"toolUseResult": {}})),
        begun("a job", &json!({"scheduled": true})),
        begun("heard", &json!({"origin": "pc_audio"})),
        begun("no day", &json!({"timestamp": "soon"})),
        begun(" \u{200b}\n", &json!({})),
        "not a record\n".into(),
    ] {
        assert_eq!(first(&[other.clone(), kettle.clone()]), told, "{other}");
    }
    let far = LIMITS.newest.lines;
    let others = |count| vec![Value::from("{}\n"); count];
    let after = |count| first(&[others(count), vec![kettle.clone()]].concat());
    assert_eq!((after(far - 1), after(far)), (told, None));
    // An older record of nothing but a paste.
    let page = json!({"content": [{"type": "text", "text": "a page"}]});
    let paste = begun("", &json!({"pasted": 6, "message": page}));
    assert_eq!(first(&[paste, kettle]).unwrap().1, "a page");
}

#[test]
fn a_list_that_ran_out_of_time_is_given_as_far_as_it_came() {
    let too_slow = || Err(Failed::new(say("too_slow", &[])));
    let stopped = || {
        Err(Failed {
            kind: Kind::Stopped,
            text: String::new(),
        })
    };
    let lines = ["- one".to_owned()];
    let some = super::listed(&lines, too_slow()).unwrap();
    assert!(some["text"].as_str().unwrap().ends_with(":\n- one"));
    assert!(super::listed(&[], too_slow()).is_err());
    assert!(super::listed(&lines, stopped()).is_err());
}

#[test]
fn a_look_without_words_names_no_more_than_the_newest_few() {
    let state = tempfile::tempdir().unwrap();
    let names = (0..20).map(|day| format!("202611{:02}-120000-{day:06}", day + 1));
    let files = names.map(|name| {
        let path = format!("jarvis-host/transcripts/{name}.jsonl");
        (path, begun("x", &json!({})))
    });
    put(state.path(), &files.collect());
    let answer = listed(state.path(), &plain_look());
    let lines: Vec<_> = answer["text"].as_str().unwrap().lines().skip(1).collect();
    assert_eq!(lines.len(), LIMITS.newest.sessions);
    assert_eq!(lines[0], "- Dec 2 [000019] (live): x");
}

#[test]
fn a_look_without_words_says_when_there_is_no_earlier_session() {
    let state = tempfile::tempdir().unwrap();
    let answer = listed(state.path(), &plain_look());
    assert_eq!(answer["text"], "No earlier session was found.");
}

#[test]
fn only_the_users_own_request_lists_sessions() {
    let state = tempfile::tempdir().unwrap();
    let files = json!({
        "jarvis-host/transcripts/20261201-120000-aaaaaa.jsonl": begun("private", &json!({})),
    });
    put(state.path(), files.as_object().unwrap());
    let look = |who: [bool; 3]| {
        let [owner_asked, heard, scheduled] = who;
        let mut look = plain_look();
        look["request"] =
            json!({"owner_asked": owner_asked, "heard": heard, "scheduled": scheduled});
        asked(state.path(), &look).to_string()
    };
    assert!(look([true, false, false]).contains("private"));
    for who in [
        [false, false, false],
        [false, true, false],
        [true, false, true],
    ] {
        let answer = look(who);
        assert!(answer.contains("refused") && !answer.contains("private"));
    }
}
