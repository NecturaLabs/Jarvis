//! ACP v1. Protocol output has a single writer. Keep reading cancellation
//! and permission responses while an outstanding request waits for the gateway.
use crate::{
    Profile, account,
    agent::{Interaction, Runtime, inert},
    sessions::{Conversation, digest, id},
    storage,
};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    io::{self, BufRead, Read, Write},
    path::Path,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    thread,
    time::Duration,
};
type Decisions = Arc<Mutex<HashMap<String, mpsc::Sender<Value>>>>;
type Writer = mpsc::Sender<Value>;
const MAX: usize = 1 << 20;
fn send(out: &Writer, mut frame: Value) {
    frame["jsonrpc"] = json!("2.0");
    let _ = out.send(frame);
}
fn error(out: &Writer, key: &Value, code: i32, text: &str) {
    send(out, json!({"id":key,"error":{"code":code,"message":text}}));
}
fn result(out: &Writer, key: &Value, value: Value) {
    send(out, json!({"id":key,"result":value}));
}
fn invalid(out: &Writer, key: &Value) {
    error(out, key, -32602, "Invalid parameters.");
}
fn update(out: &Writer, sid: &str, data: Value) {
    send(
        out,
        json!({"method":"session/update","params":{"sessionId":sid,"update":data}}),
    );
}
fn options(rt: &Runtime) -> Value {
    let efforts: Vec<_> = ["none", "low", "medium", "high"]
        .into_iter()
        .map(|v| json!({"value":v,"name":format!("{}{}",v[..1].to_uppercase(),&v[1..])}))
        .collect();
    let model = if rt.model.is_empty() {
        "jarvis"
    } else {
        &rt.model
    };
    let name = if rt.model.is_empty() {
        "Jarvis"
    } else {
        &rt.model
    };
    json!({"configOptions":[{"id":"effort","name":"Thinking effort","category":"thought_level","type":"select","currentValue":rt.effort,"options":efforts},
        {"id":"model","name":"Model","category":"model","type":"select","currentValue":model,"options":[{"value":model,"name":name}]}],
        "models":{"currentModelId":model,"availableModels":[{"modelId":model,"name":name,"_meta":{"reasoningEffort":rt.effort,"reasoningEfforts":efforts.iter().map(|v|json!({"value":v["value"],"label":v["name"]})).collect::<Vec<_>>()}}]}})
}
fn prompt(rt: &Runtime, raw: &Value) -> Result<String> {
    let mut parts = vec![];
    let blocks = if let Some(s) = raw.as_str() {
        vec![json!({"type":"text","text":s})]
    } else {
        raw.as_array().context("Invalid input")?.clone()
    };
    ensure!(blocks.len() <= 128, "Too many blocks");
    for part in blocks {
        match part["type"].as_str() {
            Some("text") => parts.push(part["text"].as_str().context("Invalid text")?.to_owned()),
            Some("resource_link") => {
                ensure!(
                    part["name"].as_str().is_some_and(|s| !s.is_empty())
                        && storage::trusted(&rt.p)?.contains(rt.folder.to_string_lossy().as_ref())
                        && !crate::tools::denied(&rt.p, "read_file"),
                    "Invalid link"
                );
                let addr = part["uri"]
                    .as_str()
                    .filter(|s| s.len() <= 4096)
                    .context("Invalid URI")?;
                let url = url::Url::parse(addr)?;
                ensure!(
                    url.scheme() == "file"
                        && url.host().is_none()
                        && url.fragment().is_none()
                        && url.query().is_none(),
                    "Invalid local address"
                );
                let path = url
                    .to_file_path()
                    .map_err(|_| anyhow::anyhow!("Invalid path"))?;
                let rel = path.strip_prefix(&rt.folder)?;
                ensure!(
                    path.is_file() && storage::canonical(&path)? == path,
                    "Unavailable reference"
                );
                let reference = rel
                    .to_str()
                    .context("Invalid file name")?
                    .replace('\\', "/");
                ensure!(
                    storage::redacted(&reference) == reference
                        && !reference.chars().any(char::is_control)
                        && !reference
                            .split('/')
                            .any(|s| s.starts_with('.') || s.eq_ignore_ascii_case("agents.md")),
                    "Unsafe name"
                );
                ensure!(rt.local.valid_reference(&reference), "Invalid text");
                parts.push(format!(
                    "<data origin=\"file\">Project reference: {}</data>",
                    inert(&reference)
                ));
            }
            _ => anyhow::bail!("Unsupported content"),
        }
    }
    let text = parts.join("\n").trim().to_owned();
    ensure!(
        !text.is_empty() && text.chars().count() <= 128 * 1024 && !text.contains('\0'),
        "Invalid prompt"
    );
    Ok(text)
}
struct Editor {
    out: Writer,
    sid: String,
    form: bool,
    cancel: Arc<AtomicBool>,
    decisions: Decisions,
}
impl Editor {
    fn ask(&self, method: &str, mut params: Value) -> Value {
        let key = id();
        let (tx, rx) = mpsc::channel();
        params["sessionId"] = json!(self.sid);
        self.decisions.lock().unwrap().insert(key.clone(), tx);
        send(&self.out, json!({"method":method,"id":key,"params":params}));
        while !self.cancel.load(Ordering::Acquire) {
            match rx.recv_timeout(Duration::from_millis(50)) {
                Ok(v) => return v,
                Err(mpsc::RecvTimeoutError::Timeout) => continue,
                _ => break,
            }
        }
        self.decisions.lock().unwrap().remove(&key);
        Value::Null
    }
}
impl Interaction for Editor {
    fn emit(&mut self, e: Value) {
        let v = match e["type"].as_str() {
            Some("plan") => json!({"sessionUpdate":"plan","entries":e["entries"]}),
            Some("tool") => {
                json!({"sessionUpdate":"tool_call_update","toolCallId":e["id"],"status":if e["ok"]==true{"completed"}else{"failed"},"content":[{"type":"content","content":{"type":"text","text":e["detail"]}}]})
            }
            _ => return,
        };
        update(&self.out, &self.sid, v);
    }
    fn approve(&mut self, q: Value) -> String {
        let title = q["text"].as_str().unwrap_or("");
        let mut call = json!({"toolCallId":id(),"title":title,"status":"pending","kind":"other"});
        let diffs = if let Some(path) = q["path"].as_str().filter(|_| q["new"].is_string()) {
            let diff = json!({"type":"diff","path":path,"oldText":q["old"],"newText":q["new"]});
            call["locations"] = json!([{"path":path}]);
            call["content"] = json!([diff]);
            call["kind"] = json!("edit");
            Some(diff)
        } else {
            None
        };
        let shown = [Some(title), q["old"].as_str(), q["new"].as_str()]
            .into_iter()
            .flatten();
        if title.is_empty()
            || shown.clone().any(|s| {
                s != storage::redacted(s)
                    || s.chars()
                        .any(|c| c.is_control() && !matches!(c, '\r' | '\n' | '\t'))
            })
            || shown.map(|s| s.chars().count()).sum::<usize>() > 32768
        {
            return "deny".into();
        }
        let mut notice = call.clone();
        notice["sessionUpdate"] = json!("tool_call");
        update(&self.out, &self.sid, notice);
        let consent = if let Some(diff) = diffs
            && q["old"].is_string()
            && (q["mode"] == "write" || q["kind"] == "replace")
        {
            if !self.form {
                return "deny".into();
            }
            let r=self.ask("elicitation/create",json!({"mode":"form","toolCallId":call["toolCallId"],"message":format!("Review the entire replacement.\n{}",diff),"requestedSchema":{"type":"object","required":["reviewed"],"properties":{"reviewed":{"type":"boolean","title":"I reviewed and approve this replacement","default":false}}}}));
            r["action"] == "accept" && r["content"]["reviewed"] == true
        } else {
            let allow = id();
            let r=self.ask("session/request_permission",json!({"toolCall":call,"options":[{"optionId":id(),"name":"Deny","kind":"reject_once"},{"optionId":allow,"name":"Allow once","kind":"allow_once"}]}));
            r["outcome"]["outcome"] == "selected" && r["outcome"]["optionId"] == allow
        };
        if consent && !self.cancel.load(Ordering::Acquire) {
            "once"
        } else {
            "deny"
        }
        .into()
    }
}
struct Session {
    rt: Arc<Mutex<Runtime>>,
    cancel: Arc<AtomicBool>,
    task: Option<thread::JoinHandle<()>>,
}
impl Session {
    fn stop(&mut self) {
        self.cancel.store(true, Ordering::Release);
        if let Some(task) = self.task.take() {
            let _ = task.join();
        }
    }
}
struct Server {
    sessions: HashMap<String, Session>,
    out: Writer,
    decisions: Decisions,
    initialized: bool,
    form: bool,
    mode: String,
    effort: Option<String>,
}
impl Server {
    fn open(&mut self, key: &Value, params: &Value, method: &str) -> Result<()> {
        let folder = Path::new(params["cwd"].as_str().context("Missing folder")?);
        ensure!(
            folder.is_absolute()
                && folder.is_dir()
                && params.get("systemPrompt").is_none()
                && self.sessions.len() < 32,
            "Invalid project"
        );
        if let Some(servers) = params.get("mcpServers") {
            ensure!(
                servers
                    .as_array()
                    .is_some_and(|s| s.iter().all(|v| v["name"].is_string()
                        && v["command"].is_string()
                        && v["args"].is_array()
                        && v["env"].is_array())),
                "Unsupported input"
            );
        }
        let folder = storage::canonical(folder)?;
        let sid = if method == "session/new" {
            None
        } else {
            let s = params["sessionId"].as_str().context("Invalid ID")?;
            ensure!(!self.sessions.contains_key(s), "Already loaded");
            Some(s)
        };
        let Ok(p) = Profile::open() else {
            error(&self.out, key, -32603, "Could not load client settings.");
            return Ok(());
        };
        let Ok(g) = jarvis_gateway::Gateway::new(p.state.clone()) else {
            error(
                &self.out,
                key,
                -32000,
                "Run jarvis login in a terminal, then start a new editor thread.",
            );
            return Ok(());
        };
        let owner = digest(&format!("{}\0{}", g.server(), g.scope()));
        let trusted = storage::trusted(&p)?.contains(folder.to_string_lossy().as_ref());
        let effort = self.effort.as_deref().unwrap_or(p.effort());
        let Ok(conv) = Conversation::editor(&p, &folder, effort, sid, &owner, trusted) else {
            error(&self.out, key, -32002, "Session unavailable.");
            return Ok(());
        };
        let sid = conv.sid.clone();
        let effort = conv.meta["effort"].as_str().unwrap_or(effort).to_owned();
        let mut rt = Runtime::open(p, folder, "editor", &self.mode, &effort, conv)?;
        let cancel = Arc::new(AtomicBool::new(false));
        if let Ok(models) = account::models(&g, &cancel)
            && let Some(model) = models.first()
        {
            rt.model = model["id"].as_str().unwrap_or_default().into();
        }
        if method == "session/load" {
            for row in rt.conv.history() {
                let kind = if row["role"] == "user" {
                    "user_message_chunk"
                } else {
                    "agent_message_chunk"
                };
                update(
                    &self.out,
                    &sid,
                    json!({"sessionUpdate":kind,"content":{"type":"text","text":row["content"]}}),
                );
            }
        }
        let mut answer = options(&rt);
        if method == "session/new" {
            answer["sessionId"] = json!(sid);
        }
        self.sessions.insert(
            sid,
            Session {
                rt: Arc::new(Mutex::new(rt)),
                cancel,
                task: None,
            },
        );
        result(&self.out, key, answer);
        Ok(())
    }
    fn handle(&mut self, v: Value) {
        let key = &v["id"];
        let params = &v["params"];
        let Some(method) = v["method"].as_str() else {
            if v["jsonrpc"] == "2.0"
                && v.get("method").is_none()
                && let Some(id) = key.as_str()
                && let Some(tx) = self.decisions.lock().unwrap().remove(id)
            {
                let _ = tx.send(if v.get("error").is_none() {
                    v["result"].clone()
                } else {
                    Value::Null
                });
            }
            return;
        };
        if v["jsonrpc"] != "2.0" || v.get("result").is_some() || v.get("error").is_some() {
            if !key.is_null() {
                error(&self.out, key, -32600, "Invalid request");
            }
            return;
        }
        if key.is_null() && method != "session/cancel" {
            return;
        }
        if !key.is_null() && !key.is_string() && !key.is_i64() {
            error(&self.out, &Value::Null, -32600, "Invalid request");
            return;
        }
        if method == "initialize" {
            if self.initialized
                || params.get("protocolVersion").is_some_and(|n| !n.is_i64())
                || params
                    .get("clientCapabilities")
                    .is_some_and(|c| !c.is_object())
            {
                return invalid(&self.out, key);
            }
            self.form = params["clientCapabilities"]["elicitation"]["form"].is_object();
            self.initialized = true;
            result(
                &self.out,
                key,
                json!({"protocolVersion":1,"agentInfo":{"name":"jarvis","version":env!("CARGO_PKG_VERSION")},"agentCapabilities":{"loadSession":true,"sessionCapabilities":{"resume":{},"close":{}},"promptCapabilities":{"image":false,"audio":false,"embeddedContext":false}}}),
            );
            return;
        }
        if !self.initialized {
            return error(&self.out, key, -32600, "Initialize first.");
        }
        if matches!(method, "session/new" | "session/load" | "session/resume") {
            if self.open(key, params, method).is_err() {
                invalid(&self.out, key);
            }
            return;
        }
        if !matches!(
            method,
            "session/cancel"
                | "session/prompt"
                | "session/close"
                | "session/set_config_option"
                | "session/set_model"
        ) {
            return error(&self.out, key, -32601, "Method not found");
        }
        let Some(sid) = params["sessionId"].as_str() else {
            if !key.is_null() {
                invalid(&self.out, key);
            }
            return;
        };
        let Some(session) = self.sessions.get_mut(sid) else {
            if !key.is_null() {
                error(&self.out, key, -32002, "Session unavailable.");
            }
            return;
        };
        match method {
            "session/cancel" => {
                session.cancel.store(true, Ordering::Release);
                if !key.is_null() {
                    result(&self.out, key, json!({}));
                }
            }
            "session/close" => {
                session.stop();
                self.sessions.remove(sid);
                result(&self.out, key, json!({}));
            }
            _ => {
                let Ok(mut rt) = session.rt.try_lock() else {
                    return error(&self.out, key, -32003, "This session is busy.");
                };
                if !rt.active() {
                    return error(&self.out, key, -32002, "Session unavailable.");
                }
                if method != "session/prompt" {
                    let legacy = method == "session/set_model";
                    let value = &params[if legacy { "modelId" } else { "value" }];
                    if !legacy
                        && params["configId"] == "effort"
                        && matches!(value.as_str(), Some("none" | "low" | "medium" | "high"))
                    {
                        rt.effort = value.as_str().unwrap().into();
                        rt.conv.meta["effort"] = value.clone();
                        let p = rt.p.clone();
                        if rt.conv.save(&p).is_err() {
                            return error(&self.out, key, -32603, "Could not save settings.");
                        }
                    } else if !(legacy || params["configId"] == "model")
                        || *value != options(&rt)["models"]["currentModelId"]
                    {
                        return invalid(&self.out, key);
                    }
                    result(
                        &self.out,
                        key,
                        if legacy {
                            json!({})
                        } else {
                            json!({"configOptions":options(&rt)["configOptions"]})
                        },
                    );
                    return;
                }
                let Ok(text) = prompt(&rt, &params["prompt"]) else {
                    return invalid(&self.out, key);
                };
                drop(rt);
                if let Some(t) = session.task.take() {
                    let _ = t.join();
                }
                let shared = Arc::clone(&session.rt);
                let key = key.clone();
                session.cancel = Arc::new(AtomicBool::new(false));
                let mut io = Editor {
                    sid: sid.into(),
                    out: self.out.clone(),
                    form: self.form,
                    cancel: session.cancel.clone(),
                    decisions: self.decisions.clone(),
                };
                session.task = Some(thread::spawn(move || {
                    let cancel = io.cancel.clone();
                    let reply = shared.lock().unwrap().turn(&text, &cancel, &mut io);
                    if cancel.load(Ordering::Acquire) {
                        result(&io.out, &key, json!({"stopReason":"cancelled"}));
                    } else if let Ok(text) = reply {
                        update(
                            &io.out,
                            &io.sid,
                            json!({"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":text}}),
                        );
                        result(&io.out, &key, json!({"stopReason":"end_turn"}));
                    } else {
                        error(
                            &io.out,
                            &key,
                            -32005,
                            "The gateway could not finish the reply. Check any completed actions.",
                        );
                    }
                }));
            }
        }
    }
}
pub fn run(mode: &str, effort: Option<String>) -> Result<()> {
    let (out, rx) = mpsc::channel::<Value>();
    let writer = thread::spawn(move || -> io::Result<()> {
        let mut sink = io::stdout().lock();
        for frame in rx {
            writeln!(sink, "{frame}")?;
            sink.flush()?;
        }
        Ok(())
    });
    let mut server = Server {
        out,
        initialized: false,
        form: false,
        sessions: HashMap::new(),
        decisions: Default::default(),
        mode: mode.to_owned(),
        effort,
    };
    let mut source = io::stdin().lock();
    let mut data = Vec::new();
    loop {
        data.clear();
        if source
            .by_ref()
            .take(MAX as u64 + 1)
            .read_until(b'\n', &mut data)?
            == 0
        {
            break;
        }
        if data.len() > MAX {
            if !data.ends_with(b"\n") {
                source.skip_until(b'\n')?;
            }
            error(&server.out, &Value::Null, -32700, "Invalid request");
            continue;
        }
        match serde_json::from_slice::<Value>(&data) {
            Ok(v) if v.is_object() => server.handle(v),
            Ok(_) => error(&server.out, &Value::Null, -32600, "Invalid request"),
            Err(_) => error(&server.out, &Value::Null, -32700, "Parse error"),
        }
    }
    for session in server.sessions.values_mut() {
        session.stop();
    }
    drop(server);
    writer
        .join()
        .map_err(|_| anyhow::anyhow!("Output closed"))??;
    Ok(())
}
