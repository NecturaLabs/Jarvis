//! The requests in `contracts/cases/agent`, which `tests/test_agent_cases.py` asks
//! of the agent of the PC as well.
use super::{Other, tools};
use serde_json::{Value, json};

const FILES: [(&str, &str); 11] = [
    (
        "allowance",
        include_str!("../../../../contracts/cases/agent/allowance.json"),
    ),
    (
        "refusals",
        include_str!("../../../../contracts/cases/agent/refusals.json"),
    ),
    (
        "repeats",
        include_str!("../../../../contracts/cases/agent/repeats.json"),
    ),
    (
        "answers",
        include_str!("../../../../contracts/cases/agent/answers.json"),
    ),
    (
        "heard",
        include_str!("../../../../contracts/cases/agent/heard.json"),
    ),
    (
        "effects",
        include_str!("../../../../contracts/cases/agent/effects.json"),
    ),
    (
        "languages",
        include_str!("../../../../contracts/cases/agent/languages.json"),
    ),
    (
        "looking",
        include_str!("../../../../contracts/cases/agent/looking.json"),
    ),
    (
        "steering",
        include_str!("../../../../contracts/cases/agent/steering.json"),
    ),
    (
        "speech",
        include_str!("../../../../contracts/cases/agent/speech.json"),
    ),
    (
        "working",
        include_str!("../../../../contracts/cases/agent/working.json"),
    ),
];

/// The tools a case can name: what each does and where its words come from.
fn offer(name: &str) -> Value {
    let (effect, origin) = match name {
        "look_up" | "glance" => (false, "web"),
        "read_note" => (false, "file"),
        "about" | "stay_quiet" | "time_now" => (false, "own"),
        "save" | "send" | "sing" | "open_app" | "pc_power" | "pc_volume" => (true, "own"),
        _ => return tools(&[name], "here")[0].clone(),
    };
    let text = json!({"type":"string","maxLength":2000});
    let glance = name == "glance";
    json!({"name":name,"runs":"there","definition":{"group":"core","effect":effect,"origin":origin,
        "narrated":glance,"concurrent":glance,"by_effect":name.starts_with("pc_"),"verbatim":["text"],"schema":{"type":"function","function":{"name":name,"description":name,
        "parameters":{"type":"object","properties":{"target":text,"text":text},
        "required":["target"],"additionalProperties":false}}}}})
}

/// One reply of the scripted model, as the model server would send it.
fn response(reply: &Value) -> Value {
    let calls = match reply {
        Value::Object(fields) if fields.contains_key("cut") => vec![],
        Value::Object(fields) if fields.contains_key("call") => vec![reply.clone()],
        Value::Object(fields) => fields
            .get("calls")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default(),
        _ => vec![],
    };
    let mut calls: Vec<_> = calls
        .iter()
        .enumerate()
        .map(|(n, call)| {
            json!({"id":format!("c{n}"),"type":"function","function":{
                "name":call["call"],"arguments":call["args"].to_string()}})
        })
        .collect();
    let text = reply.as_str().or(reply["cut"].as_str());
    let mut text = text.or(reply["text"].as_str()).unwrap_or_default();
    if let Some(name) = reply["call"].as_str().filter(|_| reply["cut"].is_string()) {
        // The arguments end where the limit was.
        let args = json!({"reply":text}).to_string();
        let args = args.strip_suffix("\"}").unwrap();
        calls =
            vec![json!({"id":"c0","type":"function","function":{"name":name,"arguments":args}})];
        text = "";
    }
    let mut message = json!({"role":"assistant","content":text});
    let mut reason = if reply["cut"].is_string() {
        "length"
    } else {
        "stop"
    };
    if !calls.is_empty() {
        message["tool_calls"] = json!(calls);
        reason = if reason == "length" {
            reason
        } else {
            "tool_calls"
        };
    }
    json!({"choices":[{"finish_reason":reason,"message":message}]})
}

/// A text in the parts a model could write it in: words with the space before them.
fn parts(text: &str) -> Vec<&str> {
    let mut parts = vec![];
    let mut from = 0;
    for (at, c) in text.char_indices() {
        if c.is_whitespace() && !text[from..at].trim().is_empty() {
            parts.push(&text[from..at]);
            from = at;
        }
    }
    parts.push(&text[from..]);
    parts
}

/// The parts of a reply before it is whole.
fn deltas(message: &Value) -> Vec<Value> {
    let words = parts(message["content"].as_str().unwrap());
    let mut out: Vec<_> = words.iter().map(|part| json!({"content":part})).collect();
    let calls = message["tool_calls"].as_array().into_iter().flatten();
    for (index, call) in calls.enumerate() {
        let function = &call["function"];
        let begin = json!({"name":function["name"],"arguments":""});
        out.push(json!({"tool_calls":[{"index":index,"id":call["id"],"function":begin}]}));
        for part in parts(function["arguments"].as_str().unwrap()) {
            out.push(json!({"tool_calls":[{"index":index,"function":{"arguments":part}}]}));
        }
    }
    out
}

/// What came of a case, with the names its `expect` uses.
fn play(other: &mut Other, request: &str, case: &Value, is_strict: bool) -> Value {
    let offers = case["tools"].as_array().unwrap().iter();
    let offers: Vec<_> = offers.map(|name| offer(name.as_str().unwrap())).collect();
    let words = case["request"].as_str().unwrap();
    let mut fields = json!({"tools":offers,"mode":"yolo"});
    if case["limits"].is_object() {
        fields["limits"] = case["limits"].clone();
    }
    let speaks = case["speaks"] == true;
    fields["abilities"] = json!({"channel":"voice","outside":"web","speaks":speaks,
        "hears":case["hears"] == true,"status":case["status"],"strict_targets":is_strict});
    // The other side writes the note with its words, and decides on every action by its grant.
    let (heard, granted) = (case["from"] == "pc_audio", case["granted"] == true);
    let note = if granted {
        "(Heard from the speakers, under the owner's authority.)"
    } else {
        "(Heard from the speakers, not from the owner.)"
    };
    if heard {
        fields["parts"] = json!([{"text":words,"origin":"pc_audio","note":note,"granted":granted}]);
    }
    let mut may_act = !heard || granted;
    other.start(request, words, fields);
    let mut replies = case["model"].as_array().unwrap().iter();
    let mut results = case["results"].as_array().unwrap().iter();
    let (mut ran, mut read) = (vec![], json!([]));
    let (mut said, mut hushed) = (vec![], false);
    let (mut lines, mut quiet) = (vec![], false);
    let mut after = Value::Null;
    loop {
        let line = other.find(|line| !matches!(line["type"].as_str(), Some("alive" | "audit")));
        match line["type"].as_str().unwrap() {
            "event" => match line["event"]["type"].as_str().unwrap() {
                "say" => said.push(line["event"]["text"].clone()),
                "hush" => hushed = true,
                "working" => lines.push(line["event"]["line"].clone()),
                "quiet" => quiet = true,
                _ => {}
            },
            "model_call" => {
                read = line["body"]["messages"].clone();
                let end = json!("Out of replies.");
                let next = replies.next().unwrap_or(&end);
                after = next["after"].clone();
                if let Some(words) = next["over"].as_str() {
                    for part in parts(words) {
                        let part = json!({"delta":{"content":part}});
                        other.answer(&line, "model_delta", part);
                    }
                    for _ in 0..next["says"].as_u64().unwrap() {
                        let say = other.find(|line| line["event"]["type"] == "say");
                        said.push(say["event"]["text"].clone());
                    }
                    other.say(json!({"type":"steer","request":request,"id":"s2",
                        "text":next["steer"],"heard":next["heard"]}));
                    assert_eq!(other.next("cancel")["id"], line["id"]);
                    continue;
                }
                if let Some(words) = next["stopped"].as_str() {
                    for part in parts(words) {
                        let part = json!({"delta":{"content":part}});
                        other.answer(&line, "model_delta", part);
                    }
                    let say = other.find(|line| line["event"]["type"] == "say");
                    said.push(say["event"]["text"].clone());
                    other.say(json!({"type":"stop","request":request}));
                    continue;
                }
                let reply = response(next);
                if speaks {
                    for part in deltas(&reply["choices"][0]["message"]) {
                        other.answer(&line, "model_delta", json!({"delta":part}));
                    }
                }
                other.answer(&line, "model_result", json!({"response":reply}));
            }
            "approve" => {
                let answer = if may_act { "once" } else { "deny" };
                let yes = json!({"hash":line["hash"],"answer":answer});
                other.answer(&line, "approval", yes);
            }
            "tool_call" => {
                ran.push(line["name"].clone());
                let all = case["results"].as_array().unwrap();
                let mut named = all
                    .iter()
                    .filter(|row| row["for"].is_string() && row["for"] == line["args"]["target"]);
                let named = named.next();
                let result = named.or_else(|| results.next());
                let mut result = result.expect("a result for each run").clone();
                if let Some(words) = result["steer"].as_str() {
                    let mut steer = json!({"type":"steer","request":request,
                        "id":format!("s{}", 10 + ran.len()),"text":words});
                    if result["origin"] == "pc_audio" {
                        steer["origin"] = json!("pc_audio");
                        steer["note"] = json!(note);
                        steer["granted"] = json!(granted);
                    } else {
                        may_act = true;
                    }
                    other.say(steer);
                }
                if result["stop"] == true {
                    other.say(json!({"type":"stop","request":request}));
                }
                for (key, usual) in [("ok", true), ("started", true), ("uncertain", false)] {
                    if result[key].is_null() {
                        result[key] = json!(usual);
                    }
                }
                if result["quiet"] == true {
                    // What the model reads when the silence has to be broken.
                    result["quiet"] = json!(
                        "Not run: another action in this request failed. Tell the owner in a few words."
                    );
                }
                let kept = ["text", "ok", "started", "uncertain", "sound", "quiet"];
                result
                    .as_object_mut()
                    .unwrap()
                    .retain(|key, _| kept.contains(&key.as_str()));
                other.answer(&line, "tool_result", json!({"result":result}));
            }
            "finish" => {
                let refused = line["receipts"].as_array().unwrap().iter();
                let refused =
                    refused.filter(|row| row["phase"] == "gate" && row["outcome"] != "ok");
                let refused: Vec<_> = refused.map(|row| row["reason"].clone()).collect();
                return json!({"ran":ran,"refused":refused,"answer":line["reply"],
                    "outcome":line["outcome"],"outside":line["turn"]["outside"] == "web",
                    "kept":line["turn"]["request"],"reply":line["turn"]["reply"],
                    "said":said,"hushed":hushed,"lines":lines,"quiet":quiet,"read":read});
            }
            "heard_out" => {
                if after.is_object() {
                    after["type"] = json!("steer");
                    after["request"] = json!(request);
                    after["id"] = json!("s3");
                    text_of(&mut after);
                    other.say(after.take());
                }
                other.answer(&line, "heard", json!({}));
            }
            "steered" | "cancel" => {}
            other => panic!("{other} was not expected"),
        }
    }
}

/// A case names the words `steer`, the message `text`.
fn text_of(words: &mut Value) {
    let fields = words.as_object_mut().unwrap();
    let text = fields.remove("steer").unwrap();
    fields.insert("text".into(), text);
}

/// What a case expects and did not get.
fn missed(expected: &Value, got: &Value) -> Vec<String> {
    let mut out = vec![];
    for (key, want) in expected.as_object().unwrap() {
        let met = match key.as_str() {
            "unsaid" => !got["answer"].to_string().contains(want.as_str().unwrap()),
            "tells" => {
                let texts = got["read"].as_array().unwrap().iter();
                let texts: Vec<_> = texts.filter_map(|row| row["content"].as_str()).collect();
                let wanted = want
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|text| text.as_str().unwrap());
                { wanted }.all(|want| texts.iter().any(|text| text.contains(want)))
            }
            "order" => {
                let rows = got["read"].as_array().unwrap().iter();
                let results = rows.filter(|row| row["role"] == "tool");
                want.as_array()
                    .unwrap()
                    .iter()
                    .zip(results)
                    .all(|(want, row)| {
                        row["content"]
                            .as_str()
                            .unwrap()
                            .contains(want.as_str().unwrap())
                    })
            }
            "untold" => {
                let read = got["read"].to_string();
                let kept = want.as_array().unwrap();
                !kept
                    .iter()
                    .any(|text| read.contains(text.as_str().unwrap()))
            }
            _ => &got[key] == want,
        };
        if !met {
            out.push(format!("{key}: wanted {want}, got {}", got[key]));
        }
    }
    out
}

#[test]
fn the_shared_requests_end_as_agreed() {
    let mut other = Other::new(false);
    other.hello();
    let mut wrong = vec![];
    for (group, file) in FILES {
        let cases: Vec<Value> = serde_json::from_str(file).unwrap();
        for (n, case) in cases.iter().enumerate() {
            let got = play(&mut other, &format!("{group}{n}"), case, false);
            let mut unmet = missed(&case["expect"], &got);
            if let Some(strict) = case["strict"]["expect"].as_object() {
                let mut expected = case["expect"].clone();
                expected.as_object_mut().unwrap().extend(strict.clone());
                let got = play(&mut other, &format!("{group}{n}-strict"), case, true);
                unmet.extend(missed(&expected, &got));
            }
            if !unmet.is_empty() {
                wrong.push(format!(
                    "{group}: {}\n  {}",
                    case["name"],
                    unmet.join("\n  ")
                ));
            }
        }
    }
    assert!(wrong.is_empty(), "\n{}", wrong.join("\n"));
}
