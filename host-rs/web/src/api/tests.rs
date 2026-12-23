//! What needs a whole `Api`, with this test in the place of the Python server.

use std::{
    io::{Read as _, Write as _},
    os::unix::net::UnixStream,
    time::Duration,
};

use rustix::net::{AddressFamily, SocketFlags, SocketType, socketpair};

use super::*;
use crate::{
    door::Call,
    link::Hello,
    runs::engine::{Proposal, Receipt, Sites as _},
    store::sites::tests::TURNS,
};

/// An `Api` whose accounts all have the workspace `folder`, and no database.
async fn serving(folder: &std::path::Path) -> Arc<Api> {
    let (ours, theirs) = socketpair(
        AddressFamily::UNIX,
        SocketType::SEQPACKET,
        SocketFlags::CLOEXEC,
        None,
    )
    .unwrap();
    let mut python = UnixStream::from(theirs);
    let file = |name: &str| folder.join(name).display().to_string();
    let authority = include_str!("../../../tools-web/tests/authority.crt");
    std::fs::write(file("authorities"), authority).unwrap();
    let tier = json!({"five_hours": null, "week": null});
    let mut hello = json!({
        "protocol": crate::link::PROTOCOL,
        "hosts": [], "page": "", "content_security_policy": "", "permissions_policy": "",
        "assets": {}, "connections": 8, "largest_body": 1, "tls": null, "log_level": "INFO",
        "accounts": {
            "profiles": folder, "access": file("a"), "consent": file("c"), "devices": file("d"),
            "usage": file("u"), "maintenance": file("m"), "artifacts": file("s"), "terms": "", "slots": 1,
            "sites": {"file": file("h"), "origin": "", "policy": "", "releases": true},
            "shown": {"private": [], "receipt_label": "", "receipt": ""},
            "limits": {
                "t1": tier, "t2": tier, "t3": tier, "upload_bytes_per_hour": 1,
                "download_bytes_per_hour": 1, "warn_at": 1.0, "reply_tokens": 1,
                "cached_weight": 1.0,
            },
            "settings": {},
            "patterns": {"email": "", "discord_id": ""}, "discord": null, "google": null,
            "discord_pictures": "", "google_issuers": [], "google_pictures": "",
            "certificates": file("authorities"), "user_agent": "", "model": null,
            "research": {
                "denied": [], "filters": "",
                "reader": {"command": [], "environment": {}, "first": null},
            },
            "spotify": null, "spotify_in_python": false,
            "profile": {"audio": {}, "usual": "", "shown": "", "wait_s": 1.0}, "diagnostics": {"search": ""},
        },
    });
    hello["accounts"]["local"] = false.into();
    python.write_all(hello.to_string().as_bytes()).unwrap();
    let (link, hello, _) = Link::open(&ours).await.unwrap();
    let link = Arc::new(link);
    let folder = folder.to_owned();
    std::thread::spawn(move || {
        let mut asked = [0; 4096];
        while let Ok(read @ 1..) = python.read(&mut asked) {
            let asked: Value = serde_json::from_slice(&asked[..read]).unwrap();
            let answer = match asked["what"].as_str() {
                Some("workspaces") => json!(true),
                Some("workspace") => json!({"folder": folder}),
                _ => Value::Null,
            };
            let answer = format!("{} {answer}", asked["ask"]);
            python.write_all(answer.as_bytes()).unwrap(); // one packet
        }
    });
    let listening = Arc::clone(&link);
    tokio::spawn(async move { listening.listen(drop).await });
    let Hello { accounts, .. } = hello;
    Arc::new(Api::new(accounts.unwrap(), String::new(), String::new(), 8, link).unwrap())
}

/// What `profile` hears that asks for all of its workspace, from the page or a computer. Once the
/// folder is walked the answer needs a database, and is an error here.
async fn all_of_it(api: &Arc<Api>, path: &str, profile: &'static str) -> Option<StatusCode> {
    let api = Arc::clone(api);
    let call = Call {
        is_wrong: false,
        waits: false,
        query: "format=zip&check=1".to_owned(),
        origin: String::new(),
        cookies: None,
        agent: String::new(),
        bearer: String::new(),
        request: String::new(),
        is_from_elsewhere: false,
        navigates: false,
        is_framed: false,
        head: 0,
        length: None,
        kind: String::new(),
        is_ours: true,
        upgrade: None,
        abilities: Default::default(),
    };
    let wanted = Wanted {
        method: "GET",
        path: path.to_owned(),
        secure: true,
        from_page: false,
        call: Some(Box::new(call.clone())),
    };
    let asked = spawn_blocking(move || {
        let asked = Asked {
            wanted: &wanted,
            call: &call,
            body: Map::new(),
            request: "",
            account: &OnceCell::new(),
        };
        api.download(&asked, profile).ok().map(|said| said.status)
    });
    asked.await.unwrap()
}

#[tokio::test]
async fn an_accounts_page_and_computers_walk_one_folder_at_a_time() {
    let folder =
        std::env::temp_dir().join(format!("jarvis-web-{}", crate::store::token().unwrap()));
    std::fs::create_dir(&folder).unwrap();
    std::fs::create_dir(folder.join("u")).unwrap(); // no database can be made there
    let api = serving(&folder).await;
    let (page, computer) = ("/api/download", "/gateway/v1/workspace/download");
    let walking = api.walks.begin("one", Duration::ZERO).unwrap();
    let both = tokio::join!(
        all_of_it(&api, page, "one"),
        all_of_it(&api, computer, "one")
    );
    let busy = Some(StatusCode::TOO_MANY_REQUESTS);
    assert_eq!(both, (busy, busy));
    assert_eq!(all_of_it(&api, computer, "another").await, None);
    drop(walking);
    let both = tokio::join!(
        all_of_it(&api, page, "one"),
        all_of_it(&api, computer, "one")
    );
    assert_eq!(both, (None, None));
    std::fs::remove_dir_all(&folder).unwrap();
}

/// Nothing here reaches the site: there is not even a table of sites.
#[tokio::test(flavor = "multi_thread")]
async fn a_request_changes_a_site_only_as_it_saw_it_and_once_its_work_is_done() {
    let folder = jarvis_system::folder::Private::new(&std::env::temp_dir(), "jarvis-web-").unwrap();
    let sites = rusqlite::Connection::open(folder.path().join("h")).unwrap();
    sites.execute_batch(TURNS).unwrap();
    let api = serving(folder.path()).await;
    let id = "a".repeat(32);
    let seen = json!([{"id": id, "revision": 2, "path": "tides"}]);
    let proposal = |request: &str, change: Value| {
        api.hosting.sites.keep("me", request, &seen).unwrap();
        Proposal {
            profile: "me".to_owned(),
            request: request.to_owned(),
            sites: seen.clone(),
            change: change.as_object().cloned().unwrap(),
            has_words_left: false,
            has_tasks_left: false,
            is_stopped: Box::new(|| false),
        }
    };
    let says = |name: &str| Receipt {
        text: jarvis_contracts::TEXTS
            .at("site_receipt")
            .at(name)
            .words()
            .to_owned(),
        ..Receipt::default()
    };
    let stops = json!({"action": "stop", "id": id, "revision": 2});

    let mut asked = proposal("a", stops.clone());
    asked.has_tasks_left = true;
    assert_eq!(api.end(&asked).unwrap(), says("tasks"));
    asked.has_words_left = true;
    assert_eq!(api.end(&asked).unwrap(), says("waiting"));
    // Neither of them took the one change that a request has.
    (asked.has_words_left, asked.has_tasks_left) = (false, false);
    asked.is_stopped = Box::new(|| true);
    assert_eq!(api.end(&asked).unwrap(), Receipt::default());
    assert_eq!(api.end(&asked).unwrap(), says("unconfirmed"));
    asked = proposal("b", stops);
    asked.profile = "another".to_owned();
    assert_eq!(api.end(&asked).unwrap(), says("unconfirmed"));

    for (number, change) in [
        json!({}),
        json!({"action": "stop"}),
        json!({"action": "stop", "id": "b".repeat(32), "revision": 2}),
        json!({"action": "stop", "id": id}),
        json!({"action": "private", "id": id, "revision": 1}),
        json!({"action": "private", "id": id, "revision": true}),
        json!({"action": "build", "id": id, "revision": 2, "path": "other", "build": "x"}),
    ]
    .into_iter()
    .enumerate()
    {
        let asked = proposal(&format!("c{number}"), change);
        assert_eq!(api.end(&asked).unwrap(), says("conflict"), "{number}");
    }
    for change in [
        json!({"action": "publish", "id": id, "revision": 2}),
        json!({"action": "build", "id": id, "revision": 2, "path": "tides"}),
    ] {
        let asked = proposal(&change.to_string(), change);
        let said = api.end(&asked).unwrap();
        assert!(said.text.contains("Invalid Sites action."), "{said:?}");
        assert!(said.site.is_none() && !said.may_be_made);
    }
}
