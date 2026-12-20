//! Exercise the full client dependency graph in a fresh process.
use std::{io::Read, net::TcpListener, sync::atomic::AtomicBool, time::Duration};

use jarvis_gateway::Gateway;
use serde_json::json;

#[test]
fn cold_gateway_starts_tls_before_sending_credentials() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let state = tempfile::tempdir().unwrap();
    let grant = json!({
        "server": format!("https://{}", listener.local_addr().unwrap()),
        "access_token": "fixture", "refresh_token": "fixture", "expires_at": 4102444800_u64,
    });
    std::fs::write(state.path().join("tester-auth.json"), grant.to_string()).unwrap();
    let gateway = Gateway::new(state.path().into()).unwrap();
    let cancel = AtomicBool::new(false);
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let (mut socket, _) = listener.accept().unwrap();
        socket
            .set_read_timeout(Some(Duration::from_secs(4)))
            .unwrap();
        let mut header = [0; 6];
        socket.read_exact(&mut header).unwrap();
        tx.send(header).unwrap();
    });
    gateway.warm_chat(&cancel);
    let header = rx.recv_timeout(Duration::from_secs(5)).unwrap();
    assert_eq!((header[0], header[5]), (22, 1)); // TLS handshake, ClientHello
}
