//! Which of a name's addresses a connection is made to, over a network in memory.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    io,
    net::{IpAddr, SocketAddr},
    sync::{Arc, Mutex},
    time::Duration,
};

use bytes::Bytes;
use http::{HeaderMap, Method, StatusCode};
use jarvis_tools_web::{
    address::Target,
    client::{Ask, Client, Manner, Reach, Trouble, Unanswered},
    wire::{Later, Opened, Secure, Wire},
};
use tokio::io::{AsyncReadExt as _, AsyncWriteExt as _, duplex};

const SILENT: IpAddr = IpAddr::V4(std::net::Ipv4Addr::new(1, 1, 1, 1));
const ANSWERS: IpAddr = IpAddr::V4(std::net::Ipv4Addr::new(9, 9, 9, 9));

/// A name with two addresses: nobody answers at the first.
#[derive(Default)]
struct Net {
    tried: Mutex<Vec<IpAddr>>,
}

impl Wire for Net {
    fn resolve<'a>(&'a self, _host: &'a str, _port: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        Box::pin(async { Ok(vec![SILENT, ANSWERS]) })
    }

    fn open<'a>(
        &'a self,
        address: SocketAddr,
        _secure: Option<Secure<'a>>,
    ) -> Later<'a, io::Result<Opened>> {
        Box::pin(async move {
            self.tried.lock().unwrap().push(address.ip());
            if address.ip() == SILENT {
                std::future::pending::<()>().await;
            }
            let (ours, mut theirs) = duplex(4096);
            tokio::spawn(async move {
                let mut asked = [0; 4096];
                assert!(theirs.read(&mut asked).await.unwrap() > 0);
                let said = b"HTTP/1.1 204 No Content\r\n\r\n";
                theirs.write_all(said).await.unwrap();
            });
            Ok(Opened {
                stream: Box::new(ours),
                http2: false,
            })
        })
    }
}

/// Asks once, and tells which addresses were tried.
async fn asked(reach: Reach) -> (Result<StatusCode, Unanswered>, Vec<IpAddr>) {
    let net = Arc::new(Net::default());
    // No networks of this PC's own: every address is a public one.
    let folder = std::env::temp_dir().join(format!("jarvis-connect-{}", std::process::id()));
    std::fs::create_dir_all(&folder).unwrap();
    for name in ["route", "fib_trie"] {
        std::fs::write(folder.join(name), "").unwrap();
    }
    let client = Client::new(net.clone(), folder);
    let ask = Ask {
        method: Method::GET,
        target: &Target::of_service("http://service.example/").unwrap(),
        headers: &HeaderMap::new(),
        body: Bytes::new(),
        until: None,
    };
    let manner = Manner {
        reach,
        connect: Duration::from_secs(5),
        silence: Duration::from_secs(10),
    };
    let answer = client.ask(&ask, manner, false).await;
    let tried = net.tried.lock().unwrap().clone();
    (answer.map(|answer| answer.status), tried)
}

#[tokio::test(start_paused = true)]
async fn a_service_is_reached_at_its_next_address_when_the_first_is_silent() {
    let (answer, tried) = asked(Reach::Service).await;

    assert_eq!(answer.unwrap(), StatusCode::NO_CONTENT);
    assert_eq!(tried, [SILENT, ANSWERS]);
}

#[tokio::test(start_paused = true)]
async fn a_page_has_one_time_for_all_its_addresses() {
    let (answer, tried) = asked(Reach::Public).await;

    let failed = answer.unwrap_err();
    assert!(matches!(failed.trouble, Trouble::Slow) && !failed.sent);
    assert_eq!(tried, [SILENT]);
}
