//! What `jarvisctl webchat serve` is given, checked as Python checks it.

use std::path::{Path, PathBuf, absolute};

use jarvis_contracts::LIMITS;
use jarvis_line::Asked;

use crate::{Stop, said};

const MOST_SLOTS: i64 = LIMITS.at("web_server").at("slots").whole().cast_signed() as i64;
const MOST_SECONDS: i64 = LIMITS
    .at("web_server")
    .at("command_s")
    .whole()
    .cast_signed() as i64;
const LOOPBACK: &str = "127.0.0.1";

/// Where the certificate comes from.
#[derive(Debug, PartialEq)]
pub enum Certificate {
    /// There is none: plain HTTP, for a tunnel in front or a browser on this PC.
    None,
    /// One of the site's own, which it makes.
    Own,
    Files {
        chain: PathBuf,
        key: PathBuf,
    },
}

#[derive(Debug)]
pub struct Options {
    /// The folder with all that the site keeps.
    pub state: PathBuf,
    pub port: u16,
    /// The address of the site in a browser.
    pub origin: String,
    /// The same on this PC.
    pub loopback: String,
    /// The address of the page when it is hosted apart, else "".
    pub page: String,
    pub discord: Option<PathBuf>,
    pub google: Option<PathBuf>,
    /// Each account has a workspace, in which its requests are answered.
    pub has_workspaces: bool,
    pub spotify: bool,
    /// How many requests may use the model at once.
    pub slots: i64,
    pub certificate: Certificate,
    /// Those that the Python process behind the server reads, too (`webchat/__main__.py`).
    pub behind: Vec<String>,
}

fn wrong(name: &str, about: &[(&str, &str)]) -> Stop {
    Stop::wrong(&said(name, about))
}

/// The host in an address a browser writes for a site: no letter in upper case, no name before it and
/// nothing behind it. Only this PC may be reached without encryption.
pub fn host(origin: &str) -> Option<&str> {
    let (scheme, address) = origin.split_once("://")?;
    let (host, port) = match address.strip_prefix('[') {
        Some(six) => {
            let (six, rest) = six.split_once(']')?;
            six.parse::<std::net::Ipv6Addr>().ok()?;
            (six, rest.strip_prefix(':'))
        }
        None => {
            let (host, port) = match address.split_once(':') {
                Some((host, port)) => (host, Some(port)),
                None => (address, None),
            };
            let fits = |byte: u8| {
                byte.is_ascii_lowercase() || byte.is_ascii_digit() || b"-._".contains(&byte)
            };
            (!host.is_empty() && host.bytes().all(fits)).then_some((host, port))?
        }
    };
    let whole = match (address.starts_with('['), port) {
        (true, None) => address.len() == host.len() + 2,
        _ => true,
    };
    let fits = |port: &str| {
        port.bytes().all(|byte| byte.is_ascii_digit()) && port.parse::<u16>().is_ok_and(|n| n > 0)
    };
    let is_secure = scheme == "https" || (scheme == "http" && host == LOOPBACK);
    (whole && is_secure && port.is_none_or(fits)).then_some(host)
}

impl Options {
    /// Reads the words behind `jarvisctl webchat serve`.
    ///
    /// # Errors
    ///
    /// They cannot be read, or do not go together.
    pub fn read(words: &[String]) -> Result<Self, Stop> {
        let line: Vec<&str> = ["webchat", "serve"]
            .into_iter()
            .chain(words.iter().map(String::as_str))
            .collect();
        let asked = Asked::read(&line)
            .filter(Asked::is_whole)
            .ok_or_else(|| wrong("serve_how", &[]))?;
        Self::of(&asked)
    }

    fn of(asked: &Asked<'_>) -> Result<Self, Stop> {
        let within = |name, most| {
            let number = asked.number(name);
            number.filter(|number| (1..=most).contains(number))
        };
        let (port, slots) = (
            within("--port", i64::from(u16::MAX)),
            within("--slots", MOST_SLOTS),
        );
        let (Some(port), Some(slots)) = (port, slots) else {
            let (port, slots) = (u16::MAX.to_string(), MOST_SLOTS.to_string());
            return Err(wrong("ports", &[("port", &port), ("slots", &slots)]));
        };
        if within("--command-seconds", MOST_SECONDS).is_none() {
            let seconds = MOST_SECONDS.to_string();
            return Err(wrong("seconds", &[("seconds", &seconds)]));
        }
        let path = |name| asked.value(name).map(PathBuf::from);
        let (discord, google) = (path("--discord"), path("--google"));
        let has_accounts = discord.is_some() || google.is_some();
        let is_local = asked.has("--local");
        if has_accounts == is_local {
            return Err(wrong("choose", &[]));
        }
        let given = |name| match asked.value(name) {
            None => Ok(None),
            Some(origin) if host(origin).is_some() => Ok(Some(origin.to_owned())),
            Some(_) => Err(Stop::wrong(&format!(
                "argument {name}: {}",
                said("site_origin", &[])
            ))),
        };
        let (origin, page) = (given("--origin")?, given("--page")?);
        let files = (path("--tls-cert"), path("--tls-key"));
        let is_secure = asked.has("--https") || files.0.is_some() || files.1.is_some();
        let scheme = if is_secure { "https" } else { "http" };
        let loopback = format!("{scheme}://{LOOPBACK}:{port}");
        let origin = origin.unwrap_or_else(|| loopback.clone());
        // A site without accounts, and one without encryption, is for this PC alone.
        if origin != loopback && (origin.starts_with("http:") || is_local) {
            return Err(wrong("http_origin", &[("origin", &loopback)]));
        }
        if is_local && page.is_some() {
            return Err(wrong("local_page", &[]));
        }
        let certificate = match files {
            (Some(_), None) | (None, Some(_)) => return Err(wrong("both_tls", &[])),
            (Some(_), Some(_)) if asked.has("--https") => return Err(wrong("one_tls", &[])),
            (Some(chain), Some(key)) => Certificate::Files { chain, key },
            (None, None) if asked.has("--https") => Certificate::Own,
            (None, None) => Certificate::None,
        };
        let is_isolated = asked.has("--workspaces");
        if has_accounts && !is_isolated {
            return Err(wrong("isolated", &[]));
        }
        if is_isolated != asked.has("--fuse2fs") {
            return Err(wrong("both_disks", &[]));
        }
        let state = asked.value("--state-dir").unwrap_or_default();
        let state = if state.is_empty() { "." } else { state };
        let mut behind = vec!["--state-dir", state];
        for name in [
            "--workspaces",
            "--fuse2fs",
            "--agent-browser",
            "--command-seconds",
        ] {
            behind.extend(
                asked
                    .value(name)
                    .into_iter()
                    .flat_map(|value| [name, value]),
            );
        }
        behind.extend(asked.has("--spotify").then_some("--spotify"));
        let behind = behind.into_iter().map(str::to_owned).collect();
        Ok(Self {
            state: absolute(Path::new(state)).map_err(|_| wrong("serve_how", &[]))?,
            port: u16::try_from(port).map_err(|_| wrong("serve_how", &[]))?,
            origin,
            loopback,
            page: page.unwrap_or_default(),
            discord,
            google,
            has_workspaces: is_isolated,
            spotify: asked.has("--spotify"),
            slots,
            certificate,
            behind,
        })
    }

    pub fn has_accounts(&self) -> bool {
        self.discord.is_some() || self.google.is_some()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn read(words: &str) -> Result<Options, String> {
        let words: Vec<String> = words.split(' ').map(str::to_owned).collect();
        Options::read(&words).map_err(|stop| stop.said)
    }

    #[test]
    fn an_origin_is_written_as_a_browser_writes_it() {
        for (scheme, address, expected) in [
            ("https", "jarvis.example", Some("jarvis.example")),
            ("https", "jarvis.example:8443", Some("jarvis.example")),
            ("https", "[::1]:8443", Some("::1")),
            ("https", "[::1]", Some("::1")),
            ("http", "127.0.0.1:80", Some("127.0.0.1")),
            ("http", "localhost:80", None),
            ("http", "127.0.0.1.example", None),
            ("http", "jarvis.example", None),
            ("https", "Jarvis.example", None),
            ("https", "jarvis.example/", None),
            ("https", "jarvis.example?a", None),
            ("https", "jarvis.example#a", None),
            ("https", "a@jarvis.example", None),
            ("https", "jarvis.example:", None),
            ("https", "jarvis.example:0", None),
            ("https", "jarvis.example:+1", None),
            ("https", "jarvis.example:65536", None),
            ("https", "jarvis.example, https://b.example", None),
            ("https", "", None),
            ("https", "[::1]a", None),
            ("https", "[::1", None),
            ("https", "j\u{430}rvis.example", None),
            ("ftp", "jarvis.example", None),
        ] {
            let origin = format!("{scheme}://{address}");
            assert_eq!(host(&origin), expected, "{origin}");
        }
        assert_eq!(host(""), None);
    }

    #[test]
    fn a_site_without_accounts_stays_on_this_pc() {
        let local = read("--state-dir /a --local").unwrap();
        assert_eq!(local.origin, "http://127.0.0.1:8765");
        assert!(!local.has_accounts());
        assert!(read("--state-dir /a --local --origin https://a.example").is_err());
        assert!(read("--state-dir /a --local --https --origin https://a.example").is_err());
        assert!(read("--state-dir /a --local --origin http://127.0.0.1:8766").is_err());
        assert!(read("--state-dir /a").is_err());
        assert!(read("--state-dir /a --local --google /g --workspaces /w --fuse2fs /f").is_err());
    }

    #[test]
    fn a_site_with_accounts_has_a_workspace_for_each() {
        let given = "--state-dir /a --google /g";
        assert!(read(given).is_err());
        assert!(read(&format!("{given} --workspaces /w")).is_err());
        let site = read(&format!(
            "{given} --workspaces /w --fuse2fs /f --origin https://a.example --slots 8 --spotify"
        ));
        let site = site.unwrap();
        // What the Python process behind it does not read, it does not get.
        let behind = "--state-dir /a --workspaces /w --fuse2fs /f --spotify";
        assert_eq!(site.behind.join(" "), behind);
        assert!(site.has_accounts());
        assert_eq!((site.slots, site.port), (8, 8765));
        assert_eq!(site.loopback, "http://127.0.0.1:8765");
    }

    #[test]
    fn numbers_and_certificates_are_checked() {
        for more in [
            "--page https://page.test",
            "--port 0",
            "--port 65536",
            "--port 1e3",
            "--slots 9",
            "--command-seconds 0",
            "--command-seconds 3601",
            "--tls-cert /c",
            "--tls-key /k",
            "--https --tls-cert /c --tls-key /k",
            "--nothing",
            "more",
        ] {
            assert!(
                read(&format!("--state-dir /a --local {more}")).is_err(),
                "{more}"
            );
        }
        let own = read("--state-dir /a --local --https --port 1").unwrap();
        assert_eq!(own.certificate, Certificate::Own);
        assert_eq!(own.origin, "https://127.0.0.1:1");
    }
}
