//! Scripted loopback responses shared by terminal and process tests.
use serde_json::{Value, json};
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    thread,
};

pub fn serve(socket: TcpListener, answers: Vec<Value>) -> thread::JoinHandle<Vec<Value>> {
    serve_with(socket, answers, || {})
}

pub fn serve_with(
    socket: TcpListener,
    mut answers: Vec<Value>,
    pause: impl Fn() + Send + 'static,
) -> thread::JoinHandle<Vec<Value>> {
    thread::spawn(move || {
        let mut calls = vec![];
        socket.set_nonblocking(true).unwrap();
        let limit = std::time::Instant::now() + std::time::Duration::from_secs(12);
        while !answers.is_empty() && std::time::Instant::now() < limit {
            let Ok((mut client, _)) = socket.accept() else {
                thread::park_timeout(std::time::Duration::from_millis(5));
                continue;
            };
            client.set_nonblocking(false).unwrap();
            client
                .set_read_timeout(Some(std::time::Duration::from_secs(5)))
                .unwrap();
            let mut reader = BufReader::new(&client);
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            let path = line.split_whitespace().nth(1).unwrap().to_string();
            let mut len = 0;
            loop {
                line.clear();
                reader.read_line(&mut line).unwrap();
                if line.trim().is_empty() {
                    break;
                }
                if let Some(size) = line.to_lowercase().strip_prefix("content-length:") {
                    len = size.trim().parse::<usize>().unwrap();
                }
            }
            let mut bytes = vec![0; len];
            reader.read_exact(&mut bytes).unwrap();
            let mut allow_disconnect = false;
            let (mime, data) = match path.as_str() {
                "/device/start" | "/device/token" => {
                    calls.push(serde_json::from_slice(&bytes).unwrap());
                    ("application/json", answers.remove(0).to_string())
                }
                "/gateway/v1/spotify/action"
                | "/gateway/v1/web/read"
                | "/gateway/v1/web/search"
                | "/gateway/v1/reddit/search"
                | "/gateway/v1/reddit/read"
                | "/gateway/v1/sites/create"
                | "/gateway/v1/sites/update" => {
                    calls.push(serde_json::from_slice(&bytes).unwrap());
                    ("application/json", answers.remove(0).to_string())
                }
                path if path == "/gateway/v1/sites"
                    || path.starts_with("/gateway/v1/workspace/file?") =>
                {
                    calls.push(json!({"asked":path}));
                    ("application/json", answers.remove(0).to_string())
                }
                "/gateway/v1/models" => (
                    "application/json",
                    json!({"data":[{"id":"sample","context_length":49152}]}).to_string(),
                ),
                "/gateway/v1/spotify/status" => {
                    ("application/json", json!({"linked":true}).to_string())
                }
                "/gateway/v1/chat/completions" => {
                    let request: Value = serde_json::from_slice(&bytes).unwrap();
                    let msg = answers.remove(0);
                    if msg["pause"] == true {
                        allow_disconnect = true;
                        pause();
                    }
                    if let Some(status) = msg["http_status"].as_u64() {
                        let data =
                            json!({"error":{"code":msg["code"],"message":"private server detail"}})
                                .to_string();
                        write!(client,"HTTP/1.1 {status} Error\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{data}",data.len()).unwrap();
                        calls.push(request);
                        continue;
                    }
                    let finish = if msg["cut"] == true {
                        "length"
                    } else if msg["tool_calls"].is_array() {
                        "tool_calls"
                    } else {
                        "stop"
                    };
                    let stream = request["stream"] == true;
                    calls.push(request);
                    if stream {
                        if let Some(first) = msg["first_chunk"].as_str() {
                            let row = json!({"choices":[{"index":0,"delta":{"content":first},"finish_reason":null}]});
                            write!(client,"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\ndata: {row}\n\n").unwrap();
                            pause();
                            let row = json!({"choices":[{"index":0,"delta":{"content":msg["content"]},"finish_reason":finish}]});
                            // A cancellation can close the stream between chunks.
                            let _ = write!(client, "data: {row}\n\ndata: [DONE]\n\n");
                            continue;
                        }
                        let row =
                            json!({"choices":[{"index":0,"delta":msg,"finish_reason":finish}]});
                        (
                            "text/event-stream",
                            format!("data: {row}\n\ndata: [DONE]\n\n"),
                        )
                    } else {
                        (
                            "application/json",
                            json!({"choices":[{"message":msg,"finish_reason":finish}]}).to_string(),
                        )
                    }
                }
                "/gateway/v1/chat/ws" => {
                    write!(
                        client,
                        "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    .unwrap();
                    continue;
                }
                other => panic!("Unexpected route {other}"),
            };
            let sent = write!(
                client,
                "HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{data}",
                data.len()
            );
            if !allow_disconnect {
                sent.unwrap();
            }
        }
        calls
    })
}
