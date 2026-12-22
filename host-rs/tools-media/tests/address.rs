//! Nothing is asked and nothing runs for what is no address of one word.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    io,
    net::{IpAddr, SocketAddr},
    path::Path,
    sync::Arc,
};

use jarvis_system::{
    folder::Private,
    scope::{Job, Ran, Runner, Stop, Trouble},
};
use jarvis_tools_media::{Caller, Download, Failed, Media, Piece, Source, Watch};
use jarvis_tools_web::wire::{Later, Opened, Secure, Wire};

struct Nobody;

impl Wire for Nobody {
    fn resolve<'a>(&'a self, _: &'a str, _: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        panic!("a name was looked up")
    }

    fn open<'a>(&'a self, _: SocketAddr, _: Option<Secure<'a>>) -> Later<'a, io::Result<Opened>> {
        panic!("a site was asked")
    }
}

impl Runner for Nobody {
    fn run(&self, _: Job, _: Stop) -> Later<'_, Result<Ran, Trouble>> {
        panic!("a program was started")
    }
}

impl Caller for Nobody {
    fn started(&self, _: &str, _: &str) {}

    fn hear<'a>(&'a self, _: Piece<'a>) -> Later<'a, Option<String>> {
        panic!("words were asked for")
    }

    fn show<'a>(&'a self, _: &'a str, _: &'a Path) -> Later<'a, bool> {
        panic!("a frame was shown")
    }
}

#[tokio::test]
async fn what_is_no_address_is_not_downloaded_or_watched() {
    let media = Media::new(
        Arc::new(Nobody),
        "/nonexistent",
        Arc::new(Nobody),
        "/nonexistent",
    );
    let place = Private::new(&std::env::temp_dir(), "media-").unwrap();
    let folder = |name: &str| place.path().join(name);
    let refused = Failed::Inside(io::ErrorKind::InvalidInput);
    for url in [
        "",
        "/etc/passwd",
        "file:///etc/passwd",
        "https://site.example/a\nfile:///etc/passwd",
        "https://site.example/a https://other.example/b",
    ] {
        let what = Download {
            url: url.into(),
            audio: false,
            folder: folder("down"),
            home: folder(""),
            sockets: folder("sockets"),
        };
        let line = media.download(&what, &Nobody, Stop::default()).await;
        assert_eq!(line.unwrap_err(), refused, "{url:?}");
        let what = Watch {
            source: Source::Url(url.into()),
            start: None,
            end: None,
            frames: None,
            work: folder("work"),
            lock: folder("lock"),
            sockets: folder("sockets"),
        };
        let seen = media.watch(&what, &Nobody, Stop::default()).await;
        assert_eq!(seen.unwrap_err(), refused, "{url:?}");
    }
}
