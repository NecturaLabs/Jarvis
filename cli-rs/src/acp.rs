//! ACP v1. Protocol output has a single writer. Keep reading cancellation
//! and permission responses while an outstanding request waits for the gateway.
use crate::{
    Profile,
    host::{self, Runtime},
    sessions, storage,
};
use anyhow::{Context, Result, ensure};
use jarvis_contracts::{CHOICES, EFFORTS, ERRORS, Json, LIMITS, is_effort};
use jarvis_engine::{Interaction, conversation::id, inert};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    io::{self, BufRead, Read, Write},
    path::Path,
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    thread,
    time::{Duration, Instant},
};
type Decisions = Arc<Mutex<HashMap<String, mpsc::Sender<Value>>>>;
type Writer = mpsc::Sender<Option<Value>>;
const LOGIN_REQUIRED: &str = "Run jarvis login in a terminal, then start a new editor thread.";
const MAX: usize = 1 << 20;
const ERROR: Json = ERRORS.at("editor");
const PARSE: i32 = ERROR.at("parse").code();
const INVALID_REQUEST: i32 = ERROR.at("invalid_request").code();
const UNKNOWN_METHOD: i32 = ERROR.at("unknown_method").code();
const INVALID_PARAMS: i32 = ERROR.at("invalid_params").code();
const INTERNAL: i32 = ERROR.at("internal").code();
const LOGIN: i32 = ERROR.at("login_required").code();
const NO_SESSION: i32 = ERROR.at("session_unavailable").code();
const BUSY: i32 = ERROR.at("busy").code();
const USAGE_LIMIT: i32 = ERROR.at("usage_limit").code();
const NO_ANSWER: i32 = ERROR.at("no_answer").code();
const GATEWAY_BUSY: i32 = ERROR.at("gateway_busy").code();
const STATUS: [&str; 3] = CHOICES.at("todo_status").names();
const EDITOR: Json = LIMITS.at("editor");
const MAX_SESSIONS: usize = EDITOR.at("sessions").whole();
const MAX_PROMPT: usize = EDITOR.at("prompt_characters").whole();
fn send(out: &Writer, mut frame: Value) {
    frame["jsonrpc"] = json!("2.0");
    let _ = out.send(Some(frame));
}
fn error(out: &Writer, key: &Value, code: i32, text: &str) {
    send(out, json!({"id":key,"error":{"code":code,"message":text}}));
}
fn result(out: &Writer, key: &Value, value: Value) {
    send(out, json!({"id":key,"result":value}));
}
fn missing(out: &Writer, key: &Value, sid: &str) {
    send(
        out,
        json!({"id":key,"error":{"code":NO_SESSION,"message":"Session unavailable.","data":{"sessionId":sid}}}),
    );
}
fn invalid(out: &Writer, key: &Value) {
    error(out, key, INVALID_PARAMS, "Invalid parameters.");
}
fn update(out: &Writer, sid: &str, data: Value) {
    send(
        out,
        json!({"method":"session/update","params":{"sessionId":sid,"update":data}}),
    );
}
fn checked_text(out: &Writer, sid: &str, kind: &str, mut text: &str) {
    // Keep frames small without ever emitting an unchecked draft.
    while !text.is_empty() {
        let end = text.floor_char_boundary(text.len().min(16384));
        update(
            out,
            sid,
            json!({"sessionUpdate":kind,"content":{"type":"text","text":&text[..end]}}),
        );
        text = &text[end..];
    }
}

fn replay_activity(out: &Writer, sid: &str, activity: &Value) {
    for entry in activity.as_array().into_iter().flatten() {
        if let Some(name) = entry["name"]
            .as_str()
            .filter(|s| s.len() <= 64 && s.bytes().all(|b| b.is_ascii_lowercase() || b == b'_'))
        {
            update(
                out,
                sid,
                json!({"sessionUpdate":"tool_call","toolCallId":id(),"title":name.replace('_'," "),"kind":"other","status":if entry["ok"]==true {"completed"} else {"failed"}}),
            );
        } else if let Some(plan) = entry["plan"].as_array() {
            let rows: Vec<_> = plan
                .iter()
                .filter_map(|row| {
                    let content = row["content"]
                        .as_str()
                        .filter(|s| s.chars().count() <= 200)?;
                    let status = row["status"].as_str().filter(|s| STATUS.contains(s))?;
                    Some(json!({"content":content,"status":status,"priority":"medium"}))
                })
                .collect();
            update(out, sid, json!({"sessionUpdate":"plan","entries":rows}));
        }
    }
}

fn acp_mode(rt: &Runtime) -> &'static str {
    if rt.host.session.conv.meta["mode"].as_str() == Some("planning") {
        "planning"
    } else {
        "coding"
    }
}
fn options(rt: &Runtime) -> Value {
    let efforts: Vec<_> = EFFORTS
        .iter()
        .map(|(value, name)| json!({"value":value,"name":name}))
        .collect();
    let model = if rt.host.model.is_empty() {
        "jarvis"
    } else {
        &rt.host.model
    };
    let name = rt.host.model_label.as_deref().unwrap_or("Jarvis");
    let mode = acp_mode(rt);
    json!({"configOptions":[
        {"id":"effort","name":"Thinking effort","category":"thought_level","type":"select","currentValue":rt.effort,"options":efforts},
        {"id":"model","name":"Model","category":"model","type":"select","currentValue":model,"options":[{"value":model,"name":name}]},
        {"id":"mode","name":"Mode","category":"mode","type":"select","currentValue":mode,"options":[{"value":"coding","name":"Coding"},{"value":"planning","name":"Planning"}]}],
        "models":{"currentModelId":model,"availableModels":[{"modelId":model,"name":name,"_meta":{"reasoningEffort":rt.effort,"reasoningEfforts":efforts.iter().map(|v|json!({"value":v["value"],"label":v["name"]})).collect::<Vec<_>>()}}]}})
}
struct Prompt {
    text: String,
    typed: String,
    references: Vec<String>,
}
fn prompt(rt: &Runtime, raw: &Value) -> Result<Prompt> {
    let mut typed = vec![];
    let mut references = vec![];
    let mut parts = vec![];
    let blocks = if let Some(s) = raw.as_str() {
        vec![json!({"type":"text","text":s})]
    } else {
        raw.as_array().context("Invalid input")?.clone()
    };
    ensure!(blocks.len() <= 128, "Too many blocks");
    for part in blocks {
        match part["type"].as_str() {
            Some("text") => {
                let words = part["text"].as_str().context("Invalid text")?;
                typed.push(words.to_string());
                parts.push(words.to_string());
            }
            Some("resource_link") => {
                ensure!(
                    part["name"].as_str().is_some_and(|s| !s.is_empty())
                        && storage::trusted(&rt.host.p)?
                            .contains(rt.host.folder.to_string_lossy().as_ref())
                        && !rt.host.p.agent().denies("read_file"),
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
                let rel = path.strip_prefix(&rt.host.folder)?;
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
                ensure!(rt.host.local.valid_reference(&reference), "Invalid text");
                ensure!(reference.chars().count() <= 512, "Long reference");
                references.push(reference.clone());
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
        !text.is_empty() && text.chars().count() <= MAX_PROMPT && !text.contains('\0'),
        "Invalid prompt"
    );
    Ok(Prompt {
        text,
        typed: typed.join("\n"),
        references,
    })
}
fn generation_failure(e: &anyhow::Error) -> (i32, &'static str) {
    if let Some(f) = e.downcast_ref::<jarvis_gateway::ChatError>() {
        if f.status == 401
            || matches!(
                f.code.as_str(),
                "invalid_token" | "invalid_grant" | "expired_token"
            )
        {
            return (LOGIN, LOGIN_REQUIRED);
        }
        if f.status == 429 {
            return (USAGE_LIMIT, "The gateway usage or rate limit was reached.");
        }
        if f.code == "busy" {
            return (GATEWAY_BUSY, "The gateway is busy.");
        }
    }
    (
        NO_ANSWER,
        "The gateway could not finish the reply. Check any completed actions.",
    )
}

struct Editor {
    root: std::path::PathBuf,
    current: Option<Value>,
    announced: bool,
    check: bool,
    out: Writer,
    sid: String,
    form: bool,
    ask_timeout: Duration,
    cancel: Arc<AtomicBool>,
    decisions: Decisions,
}
impl Editor {
    fn start(&mut self, e: &Value) {
        self.settle();
        let name = e["name"].as_str().unwrap_or_default();
        let kind = match name {
            "write_file" | "workspace_write" => "edit",
            "read_file" => "read",
            "run_command" => "execute",
            "search_files" | "list_files" => "search",
            "workspace_delete" => "delete",
            _ => "other",
        };
        let title = if name.len() <= 64 && name.bytes().all(|b| b.is_ascii_lowercase() || b == b'_')
        {
            name.replace('_', " ")
        } else {
            "Tool".into()
        };
        let mut call = json!({"toolCallId":id(),"title":title,"kind":kind,"status":"in_progress"});
        if e["trusted"] == true
            && matches!(
                name,
                "write_file" | "read_file" | "list_files" | "search_files"
            )
        {
            let rel = Path::new(e["path"].as_str().unwrap_or("."));
            if rel.components().all(|c| {
                matches!(
                    c,
                    std::path::Component::Normal(_) | std::path::Component::CurDir
                )
            }) {
                let path = self.root.join(rel);
                if let Some(path) = path.to_str()
                    && path == storage::redacted(path)
                    && !path.chars().any(char::is_control)
                {
                    call["locations"] = json!([{"path":path}]);
                }
            }
        }
        self.check = e["mode"] == "check";
        self.current = Some(call);
        if !matches!(kind, "edit" | "execute" | "delete" | "other") {
            self.announce();
        }
    }
    fn announce(&mut self) {
        if !self.announced
            && let Some(mut call) = self.current.clone()
        {
            call["sessionUpdate"] = json!("tool_call");
            update(&self.out, &self.sid, call);
            self.announced = true;
        }
    }
    fn finish(&mut self, ok: bool, detail: &str) {
        self.announce();
        if let Some(call) = self.current.take() {
            let mut event = json!({"sessionUpdate":"tool_call_update","toolCallId":call["toolCallId"],"status":if ok{"completed"}else{"failed"}});
            if !detail.is_empty() {
                event["content"] =
                    json!([{"type":"content","content":{"type":"text","text":detail}}]);
            }
            update(&self.out, &self.sid, event);
        }
        self.announced = false;
    }
    fn settle(&mut self) {
        self.finish(false, "");
    }
    fn ask(&self, method: &str, mut params: Value) -> Value {
        let key = id();
        let (tx, rx) = mpsc::channel();
        params["sessionId"] = json!(self.sid);
        let deadline = (!self.ask_timeout.is_zero()).then(|| Instant::now() + self.ask_timeout);
        self.decisions.lock().unwrap().insert(key.clone(), tx);
        send(&self.out, json!({"method":method,"id":key,"params":params}));
        while !self.cancel.load(Ordering::Acquire) {
            let mut wait = Duration::from_millis(50);
            if let Some(end) = deadline {
                let Some(left) = end.checked_duration_since(Instant::now()) else {
                    break;
                };
                wait = wait.min(left);
            }
            match rx.recv_timeout(wait) {
                Ok(v) if deadline.is_none_or(|end| Instant::now() < end) => return v,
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
            Some("tool_start") => return self.start(&e),
            Some("tool") => {
                let ok = e["ok"] == true;
                let detail = if let Some(code) = e["exit_code"].as_i64() {
                    format!(
                        "{} exit {code}.",
                        if self.check { "Direct check" } else { "Shell" }
                    )
                } else if ok {
                    e["source"]
                        .as_u64()
                        .map(|n| format!("[S{n}]"))
                        .unwrap_or_default()
                } else {
                    match e["reason"].as_str() {
                        Some("denied" | "edit_denied" | "refused") => {
                            "Permission refused. No action taken."
                        }
                        Some("cursor_mismatch") => {
                            "Use the revision from the same operation, path and query."
                        }
                        Some("stale" | "stale_revision") => {
                            "The target changed. Inspect its current contents."
                        }
                        _ => "Could not complete this action. Check its target and permissions.",
                    }
                    .to_owned()
                };
                return self.finish(ok, &detail);
            }
            _ => return,
        };
        update(&self.out, &self.sid, v);
    }
    fn approve(&mut self, q: Value) -> String {
        let title = q["text"].as_str().unwrap_or("");
        let Some(mut call) = self.current.clone() else {
            return "deny".into();
        };
        if self.announced || storage::approval_text(&q).is_none() {
            return "deny".into();
        }
        call["title"] = json!(title);
        call["status"] = json!("pending");
        let diffs = if q["new"].is_string() {
            let Some(path) = call["locations"][0]["path"].as_str() else {
                return "deny".into();
            };
            let diff = json!({"type":"diff","path":path,"oldText":q["old"],"newText":q["new"]});
            call["title"] = json!(format!("Edit {path}"));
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
        self.current = Some(call.clone());
        self.announce();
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
    // Publish the runtime only after the model lookup and scope recheck.
    rt: Arc<OnceLock<Mutex<Runtime>>>,
    cancel: Arc<AtomicBool>,
    busy: Arc<AtomicBool>,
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
fn open_response(
    rt: &mut Runtime,
    out: &Writer,
    sid: &str,
    replay: bool,
    cancel: &AtomicBool,
) -> Option<Value> {
    if let Some(model) = rt.host.gateway.editor_model(cancel) {
        let key = model["id"].as_str().unwrap_or_default();
        if key.len() <= 128
            && key.starts_with(|c: char| c.is_ascii_alphanumeric())
            && key
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
        {
            rt.context = model["context_length"]
                .as_u64()
                .unwrap_or(49152)
                .clamp(1024, 1048576) as usize;
            rt.host.model = key.into();
            rt.host.model_label = Some(model_label(
                key,
                model["display_name"].as_str().unwrap_or_default(),
            ));
        }
    }

    if cancel.load(Ordering::Acquire) || !rt.active() {
        return None;
    }
    if replay {
        for row in rt.host.session.history() {
            if cancel.load(Ordering::Acquire) {
                return None;
            }
            let kind = if row["role"] == "user" {
                "user_message_chunk"
            } else {
                "agent_message_chunk"
            };
            replay_activity(out, sid, &row["activity"]);
            checked_text(out, sid, kind, row["content"].as_str().unwrap_or_default());
        }
    }
    let mut answer = options(rt);
    answer["sessionId"] = json!(sid);
    Some(answer)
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
            folder.is_absolute() && folder.is_dir() && params.get("systemPrompt").is_none(),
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
            Some(params["sessionId"].as_str().context("Invalid ID")?)
        };
        if self.sessions.len() >= MAX_SESSIONS || sid.is_some_and(|s| self.sessions.contains_key(s))
        {
            error(&self.out, key, BUSY, "This session is busy.");
            return Ok(());
        }
        let Ok(p) = Profile::open() else {
            error(&self.out, key, INTERNAL, "Could not load client settings.");
            return Ok(());
        };
        let Ok(g) = jarvis_gateway::Gateway::new(p.state.clone()) else {
            error(&self.out, key, LOGIN, LOGIN_REQUIRED);
            return Ok(());
        };
        let owner = g.account();
        let trusted = storage::trusted(&p)?.contains(folder.to_string_lossy().as_ref());
        let effort = self.effort.as_deref().unwrap_or(p.effort());
        let Ok(session) = sessions::Session::editor(&p, &folder, effort, sid, &owner, trusted)
        else {
            if let Some(id) = sid {
                missing(&self.out, key, id);
            } else {
                error(&self.out, key, NO_SESSION, "Session unavailable.");
            }
            return Ok(());
        };
        let sid = session.conv.sid.clone();
        let effort = session.conv.meta["effort"]
            .as_str()
            .unwrap_or(effort)
            .to_owned();
        let rt_mode = if session.conv.meta["mode"].as_str() == Some("planning") {
            "plan"
        } else {
            self.mode.as_str()
        };
        let mut rt = host::open(p, folder, "editor", rt_mode, &effort, session)?;
        if !rt.active() {
            missing(&self.out, key, &sid);
            return Ok(());
        }
        let mut session = Session {
            rt: Arc::new(OnceLock::new()),
            cancel: Arc::new(AtomicBool::new(false)),
            busy: Arc::new(AtomicBool::new(true)),
            task: None,
        };
        let (shared, cancel, busy) = (
            session.rt.clone(),
            session.cancel.clone(),
            session.busy.clone(),
        );
        let (out, request, id) = (self.out.clone(), key.clone(), sid.clone());
        let replay = method == "session/load";
        session.task = Some(thread::spawn(move || {
            if let Some(answer) = open_response(&mut rt, &out, &id, replay, &cancel) {
                let notice = rt.host.session.notice.take();
                shared.get_or_init(|| Mutex::new(rt));
                busy.store(false, Ordering::Release);
                result(&out, &request, answer);
                // The editor knows the session only now.
                if let Some(text) = notice {
                    checked_text(&out, &id, "agent_message_chunk", &text);
                }
            } else {
                let signed_in = rt.host.gateway.active();
                drop(rt);
                busy.store(false, Ordering::Release);
                if signed_in {
                    missing(&out, &request, &id);
                } else {
                    error(&out, &request, LOGIN, LOGIN_REQUIRED);
                }
            }
        }));
        self.sessions.insert(sid, session);
        Ok(())
    }
    fn handle(&mut self, v: Value) {
        // Failed opens have already dropped their leases. Reclaim the slot
        // before checking for a duplicate load or the session limit.
        self.sessions.retain(|_, session| {
            session.busy.load(Ordering::Acquire) || session.rt.get().is_some()
        });
        let key = &v["id"];
        let empty = json!({});
        let params = v.get("params").unwrap_or(&empty);
        if v["jsonrpc"] != "2.0"
            || (v.get("method").is_none() && v.get("result").is_none() && v.get("error").is_none())
        {
            return error(&self.out, &Value::Null, INVALID_REQUEST, "Invalid request");
        }
        if v.get("method").is_some() && v.get("id").is_none() && v["method"] != "session/cancel" {
            return;
        }
        if v.get("method").is_some()
            && (v["method"].as_str().is_none_or(str::is_empty)
                || v.get("id")
                    .is_some_and(|key| !key.is_string() && !key.is_i64())
                || v.get("error").is_some()
                || v.get("result").is_some())
        {
            return error(&self.out, &Value::Null, INVALID_REQUEST, "Invalid request");
        }
        let Some(method) = v["method"].as_str() else {
            if v["jsonrpc"] == "2.0"
                && v.get("method").is_none()
                && let Some(id) = key.as_str()
                && let Some(tx) = self.decisions.lock().unwrap().remove(id)
            {
                // Only an unambiguous JSON-RPC result can authorize an action.
                let valid = v.as_object().is_some_and(|fields| fields.len() == 3)
                    && v["result"].is_object();
                let _ = tx.send(if valid {
                    v["result"].clone()
                } else {
                    Value::Null
                });
            }
            return;
        };
        if !params.is_object() {
            if !key.is_null() {
                invalid(&self.out, key);
            }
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
            return error(
                &self.out,
                key,
                INVALID_REQUEST,
                "Initialize the connection first.",
            );
        }
        if matches!(
            method,
            "session/load"
                | "session/resume"
                | "session/close"
                | "session/cancel"
                | "session/prompt"
                | "session/set_config_option"
                | "session/set_model"
        ) && params["sessionId"]
            .as_str()
            .is_none_or(|id| id.is_empty() || id.chars().count() > 128)
        {
            if !key.is_null() {
                invalid(&self.out, key);
            }
            return;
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
            return error(&self.out, key, UNKNOWN_METHOD, "Method not found");
        }
        let Some(sid) = params["sessionId"].as_str() else {
            if !key.is_null() {
                invalid(&self.out, key);
            }
            return;
        };
        let Some(session) = self.sessions.get_mut(sid) else {
            if !key.is_null() {
                if method == "session/close" {
                    result(&self.out, key, json!({}));
                } else {
                    missing(&self.out, key, sid);
                }
            }
            return;
        };
        match method {
            "session/cancel" => {
                let active = session.busy.load(Ordering::Acquire);
                if active {
                    session.cancel.store(true, Ordering::Release);
                }
                if !key.is_null() {
                    result(&self.out, key, json!({"cancelled":active}));
                }
            }
            "session/close" => {
                session.stop();
                self.sessions.remove(sid);
                result(&self.out, key, json!({}));
            }
            _ => {
                if session.busy.load(Ordering::Acquire) {
                    return error(&self.out, key, BUSY, "This session is busy.");
                }
                let Some(runtime) = session.rt.get() else {
                    return missing(&self.out, key, sid);
                };
                let Ok(mut rt) = runtime.try_lock() else {
                    return error(&self.out, key, BUSY, "This session is busy.");
                };
                if !rt.active() {
                    let signed_in = rt.host.gateway.active();
                    drop(rt);
                    session.stop();
                    self.sessions.remove(sid);
                    if !signed_in {
                        return error(&self.out, key, LOGIN, LOGIN_REQUIRED);
                    }
                    return missing(&self.out, key, sid);
                }
                if method != "session/prompt" {
                    let legacy = method == "session/set_model";
                    let value = &params[if legacy { "modelId" } else { "value" }];
                    if !legacy
                        && params["configId"] == "effort"
                        && value.as_str().is_some_and(is_effort)
                    {
                        let previous = rt.host.session.conv.meta["effort"].take();
                        rt.host.session.conv.meta["effort"] = value.clone();
                        let p = rt.host.p.clone();
                        if rt.host.session.save(&p).is_err() {
                            rt.host.session.conv.meta["effort"] = previous;
                            return error(&self.out, key, INTERNAL, "Could not save settings.");
                        }
                        rt.effort = value.as_str().unwrap().into();
                    } else if !legacy
                        && params["configId"] == "mode"
                        && matches!(value.as_str(), Some("coding" | "planning"))
                    {
                        let previous = rt.host.session.conv.meta["mode"].take();
                        rt.host.session.conv.meta["mode"] = value.clone();
                        let p = rt.host.p.clone();
                        if rt.host.session.save(&p).is_err() {
                            rt.host.session.conv.meta["mode"] = previous;
                            return error(&self.out, key, INTERNAL, "Could not save settings.");
                        }
                        let next_mode = if value == "planning" {
                            "plan"
                        } else {
                            self.mode.as_str()
                        };
                        rt.follow_mode(next_mode);
                    } else if !(legacy || params["configId"] == "model")
                        || *value != options(&rt)["models"]["currentModelId"]
                    {
                        return invalid(&self.out, key);
                    }
                    result(
                        &self.out,
                        key,
                        if legacy { json!({}) } else { options(&rt) },
                    );
                    return;
                }
                let Ok(prompt) = prompt(&rt, &params["prompt"]) else {
                    return error(
                        &self.out,
                        key,
                        INVALID_PARAMS,
                        "Use text and available file links inside the trusted project.",
                    );
                };
                let ask_timeout = rt
                    .host
                    .p
                    .seconds("chat", "ask_timeout_s", 300.0, 0.0, 86400.0);
                let root = rt.host.folder.clone();
                drop(rt);
                if let Some(t) = session.task.take() {
                    let _ = t.join();
                }
                let shared = Arc::clone(&session.rt);
                let key = key.clone();
                session.cancel = Arc::new(AtomicBool::new(false));
                let mut io = Editor {
                    root,
                    current: None,
                    announced: false,
                    check: false,
                    sid: sid.into(),
                    out: self.out.clone(),
                    form: self.form,
                    ask_timeout,
                    cancel: session.cancel.clone(),
                    decisions: self.decisions.clone(),
                };
                let busy = session.busy.clone();
                busy.store(true, Ordering::Release);
                session.task = Some(thread::spawn(move || {
                    let cancel = io.cancel.clone();
                    let runtime = shared.get().expect("prompt requires an open session");
                    let reply = runtime.lock().unwrap().turn_parts(
                        &prompt.text,
                        &prompt.typed,
                        &prompt.references,
                        Default::default(),
                        &cancel,
                        &mut io,
                    );
                    io.settle();
                    busy.store(false, Ordering::Release);
                    if cancel.load(Ordering::Acquire) {
                        result(&io.out, &key, json!({"stopReason":"cancelled"}));
                    } else if let Ok(text) = reply {
                        checked_text(&io.out, &io.sid, "agent_message_chunk", &text);
                        result(&io.out, &key, json!({"stopReason":"end_turn"}));
                    } else if let Err(e) = reply {
                        let (code, message) = generation_failure(&e);
                        error(&io.out, &key, code, message);
                    }
                }));
            }
        }
    }
}
fn write_frames(rx: mpsc::Receiver<Option<Value>>) -> io::Result<()> {
    let mut sink = io::stdout().lock();
    while let Ok(Some(frame)) = rx.recv() {
        writeln!(sink, "{frame}")?;
        sink.flush()?;
    }
    Ok(())
}

pub fn run(mode: &str, effort: Option<String>) -> Result<()> {
    let (out, rx) = mpsc::channel();
    let (done, drained) = mpsc::channel();
    thread::spawn(move || {
        let _ = done.send(write_frames(rx));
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
    let input = read_frames(&mut server, io::stdin().lock());
    // Drain replies already queued, but never send new frames in response
    // to cancelling work for a disconnected editor.
    let _ = server.out.send(None);
    for session in server.sessions.values() {
        session.cancel.store(true, Ordering::Release);
    }
    for session in server.sessions.values_mut() {
        session.stop();
    }
    input?;
    // The peer can close stdin while its unread stdout pipe remains full.
    // Only the output thread may outlive this wait, never a session worker.
    match drained.recv_timeout(Duration::from_millis(250)) {
        Ok(result) => Ok(result?),
        Err(mpsc::RecvTimeoutError::Timeout) => Ok(()),
        Err(mpsc::RecvTimeoutError::Disconnected) => anyhow::bail!("Output closed"),
    }
}

fn read_frames(server: &mut Server, mut source: impl BufRead) -> io::Result<()> {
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
            error(&server.out, &Value::Null, PARSE, "Invalid request");
            continue;
        }
        if data.iter().all(u8::is_ascii_whitespace) {
            continue;
        }
        match serde_json::from_slice::<Value>(&data) {
            Ok(v) if v.is_object() => server.handle(v),
            Ok(_) => error(
                &server.out,
                &Value::Null,
                INVALID_REQUEST,
                "Invalid request",
            ),
            Err(_) => error(&server.out, &Value::Null, PARSE, "Parse error"),
        }
    }
    Ok(())
}

fn model_label(id: &str, display: &str) -> String {
    static MODEL: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
        regex::Regex::new(r"^([A-Za-z]{2,24})[ _-]*[vV]?(\d{1,3}(?:\.\d{1,3}){0,2})(?:$|[ _-])")
            .unwrap()
    });
    for name in [display, id] {
        if !name.contains(['/', '\\'])
            && !name.chars().any(char::is_control)
            && let Some(c) = MODEL.captures(name.trim())
        {
            let mut family = c[1].to_owned();
            family[..1].make_ascii_uppercase();
            return format!("{family} {}", &c[2]);
        }
    }
    let mut name = id.to_owned();
    name[..1].make_ascii_uppercase();
    name
}

#[test]
fn models_are_named_as_on_the_server() {
    let shared: Value =
        serde_json::from_str(include_str!("../../contracts/cases/words.json")).unwrap();
    for case in shared["model"].as_array().unwrap() {
        let (id, label) = (case[0].as_str().unwrap(), case[1].as_str().unwrap());
        // An id that names no family and version is shown itself.
        let shown = model_label("other", id);
        assert_eq!(shown, if label.is_empty() { "Other" } else { label });
    }
}

#[test]
fn editor_replay_chunks_checked_text_and_limits_activity_fields() {
    let (tx, rx) = mpsc::channel();
    replay_activity(
        &tx,
        "session",
        &json!([{"name":"read_file","ok":true,"arguments":"private"},{"plan":[{"content":"Check","status":"completed","extra":"private"}]}]),
    );
    let text = "界".repeat(20000);
    checked_text(&tx, "session", "agent_message_chunk", &text);
    let frames: Vec<_> = rx.try_iter().flatten().collect();
    assert!(frames.len() > 3);
    assert!(!json!(frames).to_string().contains("private"));
    assert_eq!(frames[0]["params"]["update"]["status"], "completed");
    assert_eq!(frames[1]["params"]["update"]["sessionUpdate"], "plan");
    assert_eq!(
        frames[2..]
            .iter()
            .map(|f| f["params"]["update"]["content"]["text"].as_str().unwrap())
            .collect::<String>(),
        text
    );
}
