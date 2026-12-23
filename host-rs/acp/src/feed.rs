//! What the running Jarvis announces, over its control socket.

use std::{
    io::{self, BufRead as _, BufReader, Read as _, Write as _},
    net::Shutdown,
    os::unix::net::UnixStream,
    path::PathBuf,
    time::Duration,
};

use jarvis_program::pyjson::dumps;
use jarvis_system::service;
use serde_json::{Value, json};

use crate::{
    Announcement, Feed, News,
    said::{LIMITS, WAITS},
};

const LONGEST: u64 = LIMITS.at("feed_line_bytes").whole() as u64;
/// For the service to say that it will tell.
const ANSWER: Duration = Duration::from_secs(WAITS.at("feed_s").whole() as u64);

/// The voice service of one profile.
pub struct Service {
    socket: PathBuf,
    profile: String,
}

impl Service {
    pub fn new(profile: &str) -> Self {
        Self::at(service::socket("control.sock"), profile)
    }

    pub fn at(socket: PathBuf, profile: &str) -> Self {
        let profile = profile.to_owned();
        Self { socket, profile }
    }
}

impl News for Service {
    fn follow(&self) -> io::Result<Option<Box<dyn Feed>>> {
        let mut stream = service::connect(&self.socket)?;
        stream.set_read_timeout(Some(ANSWER))?;
        stream.set_write_timeout(Some(ANSWER))?;
        let request = dumps(&json!({"command": "subscribe", "profile": self.profile}));
        stream.write_all(format!("{request}\n").as_bytes())?;
        let mut told = Told(BufReader::new(stream));
        if told
            .line()
            .is_none_or(|answer| answer["subscribed"] != true)
        {
            return Ok(None);
        }
        told.0.get_ref().set_read_timeout(None)?;
        Ok(Some(Box::new(told)))
    }
}

struct Told(BufReader<UnixStream>);

impl Told {
    /// The next line, `null` for one that is no JSON. `None` at the end, and for one that is longer than
    /// any the service writes.
    fn line(&mut self) -> Option<Value> {
        let mut line = Vec::new();
        let read = (&mut self.0).take(LONGEST).read_until(b'\n', &mut line);
        read.ok()?;
        line.ends_with(b"\n")
            .then(|| serde_json::from_slice(&line).unwrap_or_default())
    }
}

impl Feed for Told {
    fn next(&mut self) -> Option<Announcement> {
        loop {
            let line = self.line()?;
            let item = &line["announcement"];
            let known = || {
                Some(Announcement {
                    id: item["id"].as_i64()?,
                    at: item["at"].as_f64()?,
                    kind: item["kind"].as_str()?.to_owned(),
                    words: item["text"].as_str()?.to_owned(),
                })
            };
            if let Some(item) = known() {
                return Some(item);
            }
        }
    }

    fn closer(&self) -> Box<dyn Fn() + Send + Sync> {
        let stream = self.0.get_ref().try_clone();
        Box::new(move || {
            if let Ok(stream) = &stream {
                let _ = stream.shutdown(Shutdown::Both); // it may have ended by itself
            }
        })
    }
}

#[cfg(test)]
mod tests {
    use std::{os::unix::net::UnixListener, thread, time::Instant};

    use super::*;

    /// A voice service that says this to whoever subscribes, and then waits for the end.
    fn follow(says: Vec<u8>) -> (tempfile::TempDir, io::Result<Option<Box<dyn Feed>>>) {
        let place = tempfile::tempdir().unwrap();
        let socket = place.path().join("control.sock");
        let listener = UnixListener::bind(&socket).unwrap();
        thread::spawn(move || {
            let (mut app, _) = listener.accept().unwrap();
            let mut asked = String::new();
            BufReader::new(&app).read_line(&mut asked).unwrap();
            assert_eq!(
                asked,
                "{\"command\": \"subscribe\", \"profile\": \"live\"}\n"
            );
            let _ = app.write_all(&says);
            let _ = app.read(&mut [0]);
        });
        let feed = Service::at(socket, "live").follow();
        (place, feed)
    }

    #[test]
    fn the_announcements_come_in_turn_and_what_is_none_is_passed_over() {
        let mut says = b"{\"subscribed\": true}\n".to_vec();
        for line in [
            "{\"announcement\": {\"id\": 1, \"at\": 2.5, \"kind\": \"watch\", \"text\": \"One\"}}",
            "{\"dropped\": 3}",
            "nothing",
            "{\"announcement\": {\"id\": \"1\", \"at\": 2.5, \"kind\": \"watch\", \"text\": \"No\"}}",
            "{\"announcement\": {\"id\": 2, \"at\": 3, \"kind\": \"watch\", \"text\": \"Two\"}}",
        ] {
            says.extend(line.bytes());
            says.push(b'\n');
        }
        let (_place, feed) = follow(says);
        let mut feed = feed.unwrap().unwrap();
        let first = feed.next().unwrap();
        assert_eq!(
            (first.id, first.at, &*first.kind, &*first.words),
            (1, 2.5, "watch", "One")
        );
        assert_eq!(feed.next().unwrap().words, "Two");

        let (close, began) = (feed.closer(), Instant::now());
        thread::spawn(move || {
            thread::sleep(Duration::from_millis(50));
            close();
        });
        assert_eq!(feed.next(), None);
        assert!(began.elapsed() < Duration::from_secs(5));
    }

    #[test]
    fn a_line_without_an_end_ends_it() {
        let mut says = b"{\"subscribed\": true}\n".to_vec();
        says.extend(vec![b' '; 2 * LONGEST as usize]);
        let (_place, feed) = follow(says);
        assert_eq!(feed.unwrap().unwrap().next(), None);
    }

    #[test]
    fn there_is_none_where_no_jarvis_runs_or_it_has_none() {
        let (_place, feed) = follow(b"{\"ok\": false, \"error\": \"no room\"}\n".to_vec());
        assert!(feed.unwrap().is_none());
        assert!(
            Service::at("/nonexistent/control.sock".into(), "live")
                .follow()
                .is_err()
        );
    }
}
