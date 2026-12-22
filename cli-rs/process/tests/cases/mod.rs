//! The requests in `contracts/cases/agent`, which the Python agent answers as well.
use super::{Other, tools};
use serde_json::{Value, json};

const FILES: [(&str, &str); 5] = [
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
        "steering",
        include_str!("../../../../contracts/cases/agent/steering.json"),
    ),
];

/// The tools a case can name: what each does and where its words come from.
fn offer(name: &str) -> Value {
    let (effect, origin) = match name {
        "look_up" => (false, "web"),
        "read_note" => (false, "file"),
        "about" => (false, "own"),
        "save" | "send" => (true, "own"),
        _ => return tools(&[name], "here")[0].clone(),
    };
    let text = json!({"type":"string","maxLength":2000});
    json!({"name":name,"runs":"there","definition":{"group":"core","effect":effect,"origin":origin,
        "verbatim":["text"],"schema":{"type":"function","function":{"name":name,"description":name,
        "parameters":{"type":"object","properties":{"target":text,"text":text},
        "required":["target"],"additionalProperties":false}}}}})
}

/// One reply of the scripted model, as the model server would send it.
fn response(reply: &Value) -> Value {
    let calls = match reply {
        Value::Object(fields) if fields.contains_key("call") => vec![reply.clone()],
        Value::Object(fields) => fields
            .get("calls")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default(),
        _ => vec![],
    };
    let calls: Vec<_> = calls
        .iter()
        .enumerate()
        .map(|(n, call)| {
            json!({"id":format!("c{n}"),"type":"function","function":{
                "name":call["call"],"arguments":call["args"].to_string()}})
        })
        .collect();
    let text = reply.as_str().or(reply["cut"].as_str()).unwrap_or_default();
    let mut message = json!({"role":"assistant","content":text});
    let mut reason = if reply["cut"].is_string() {
        "length"
    } else {
        "stop"
    };
    if !calls.is_empty() {
        message["tool_calls"] = json!(calls);
        reason = "tool_calls";
    }
    json!({"choices":[{"finish_reason":reason,"message":message}]})
}

/// What came of a case, with the names its `expect` uses.
fn play(other: &mut Other, request: &str, case: &Value) -> Value {
    let offers = case["tools"].as_array().unwrap().iter();
    let offers: Vec<_> = offers.map(|name| offer(name.as_str().unwrap())).collect();
    let words = case["request"].as_str().unwrap();
    let mut fields = json!({"tools":offers,"mode":"yolo"});
    if case["limits"].is_object() {
        fields["limits"] = case["limits"].clone();
    }
    other.start(request, words, fields);
    let mut replies = case["model"].as_array().unwrap().iter();
    let mut results = case["results"].as_array().unwrap().iter();
    let (mut ran, mut read) = (vec![], json!([]));
    loop {
        let line = other.read();
        match line["type"].as_str().unwrap() {
            "model_call" => {
                read = line["body"]["messages"].clone();
                let end = json!("Out of replies.");
                let reply = response(replies.next().unwrap_or(&end));
                other.answer(&line, "model_result", json!({"response":reply}));
            }
            "approve" => {
                let yes = json!({"hash":line["hash"],"answer":"once"});
                other.answer(&line, "approval", yes);
            }
            "tool_call" => {
                ran.push(line["name"].clone());
                let mut result = results.next().expect("a result for each run").clone();
                if let Some(words) = result["steer"].as_str() {
                    other.say(json!({"type":"steer","request":request,"id":"s1","text":words}));
                }
                if result["stop"] == true {
                    other.say(json!({"type":"stop","request":request}));
                }
                for (key, usual) in [("ok", true), ("started", true), ("uncertain", false)] {
                    if result[key].is_null() {
                        result[key] = json!(usual);
                    }
                }
                let kept = ["text", "ok", "started", "uncertain"];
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
                    "kept":line["turn"]["request"],"read":read});
            }
            "steered" | "cancel" => {}
            other => panic!("{other} was not expected"),
        }
    }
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
            let got = play(&mut other, &format!("{group}{n}"), case);
            let missed = missed(&case["expect"], &got);
            if !missed.is_empty() {
                wrong.push(format!(
                    "{group}: {}\n  {}",
                    case["name"],
                    missed.join("\n  ")
                ));
            }
        }
    }
    assert!(wrong.is_empty(), "\n{}", wrong.join("\n"));
}
