//! Look-ups on the web: searches, pages, Reddit, pictures and the weather (`web/ops.py`,
//! `web/rustanswers.py`), and a page in the user's own browser (`open_url` of `pc/apps.py`). The toolbox
//! does each whole and asks meanwhile for what only this side has ([`super::links`]).

use std::{any::Any, sync::Arc, time::Duration};

use jarvis_gate::{Args, OwnerOnly};
use jarvis_outgoing::url::split;
use jarvis_system::until::Until;
use jarvis_tools_desktop::page::site_to_open;
use serde_json::{Value, json};

use super::{
    links::{Links, WEB, clock, is_after_outside, kept, say, text, withheld},
    stats::{entries, hyprland},
};
use crate::tool::{Asked, Done, Facts, Failed, Group, How, Nobody, OWN};

const OPENS: &str = "open_url";
const WEATHER: &str = "weather";
const TOOLS: [&str; 9] = [
    "web_search",
    "web_read",
    "reddit_search",
    "reddit_read",
    "image_search",
    "see_pictures",
    "show_image",
    WEATHER,
    OPENS,
];
/// What each of them brought is as true later in the conversation.
const STAYS: [&str; 4] = ["web_search", "web_read", "reddit_search", "reddit_read"];
/// The two steps of the weather have a limit each.
const WEATHER_WITHIN: Duration = Duration::from_secs(60);
const OPENS_WITHIN: Duration = Duration::from_secs(20);
/// A page is not opened later than this, long before nobody waits for the answer any more.
const BEGINS: Duration = Duration::from_secs(10);

static DESKTOP: std::sync::LazyLock<Value> = std::sync::LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../../contracts/desktop.json")).expect("its words")
});

fn page(what: &str) -> &'static str {
    DESKTOP["said"]["page"][what].as_str().unwrap_or_default()
}

pub struct Web(pub Arc<Links>);

impl Web {
    fn look_up(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let name = &*asked.tool.name;
        let (said, looks) = self.0.look_up(asked, name, json!(asked.args))?;
        let of = |name: &str| said[name].as_str().unwrap_or_default().to_owned();
        let picture = said.get("picture").and_then(Value::as_str);
        Ok(Done {
            origin: if said["origin"] == "web" { "web" } else { OWN }.into(),
            note: of("note"),
            picture: picture.map(|path| (path.to_owned(), of("caption"))),
            looks,
            ..Done::of(of("text"))
        })
    }

    fn weather(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let values = &asked.desk.values;
        let set = &values["weather"];
        let point = &set["coordinates"];
        let is_set = point.as_array().is_some_and(|point| !point.is_empty());
        let mut setting = Value::Object(clock(values));
        setting["home"] = json!({
            "place": set["place"],
            "point": if is_set { point.clone() } else { Value::Null },
        });
        for name in ["temperature_unit", "wind_unit"] {
            setting[name] = set[name].clone();
        }
        setting["outside"] = is_after_outside(asked).into();
        let missing = format!(
            "{}. {}",
            say("weather", "down", &[]),
            say("step", "no_retry", &[])
        );
        let session = &self.0.session;
        let args = json!(asked.args);
        let answer = asked
            .desk
            .ask(WEATHER, args, setting, WEATHER_WITHIN, session, Nobody);
        let said = answer.read(&missing)?;
        let of = |name: &str| said[name].as_str().unwrap_or_default().to_owned();
        if said["ok"] != true {
            let how = if said["refused"] == true {
                How::Refused
            } else {
                How::Failed
            };
            return Err(Failed::new(how, of("text")));
        }
        Ok(Done {
            spoken: of("spoken"),
            note: of("note"),
            ..Done::of(of("text"))
        })
    }

    /// The page that a call names, when the user asked for it and their browser may be given it.
    fn page(&self, asked: &Asked<'_>) -> Result<String, Failed> {
        asked.moment.allows(&OwnerOnly {
            action: page("action").into(),
            allow_delegated: false,
            allow_scheduled: false,
            allow_overlap: true,
            allowed_outside: None,
        })?;
        let address = self.0.address(asked, json!(asked.args))?;
        site_to_open(&address).map_err(|why| Failed::new(How::Refused, why))?;
        Ok(address)
    }

    fn open(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let address = self.page(asked)?;
        let request = &asked.moment.request;
        let setting = json!({
            "caller": {
                "foreign": request.foreign,
                "delegated": request.delegated,
                "sandboxed": asked.moment.is_contained,
                "noted": request.noted,
                "scheduled": request.scheduled,
                "overlap": request.overlap,
            },
            "socket": hyprland(),
            "until": Until::after(BEGINS),
            "entries": entries(asked.desk),
        });
        let args = json!({"url": address});
        let lost = DESKTOP["said"]["lost"].as_str().unwrap_or_default();
        let session = &self.0.session;
        let answer = asked
            .desk
            .ask(OPENS, args, setting, OPENS_WITHIN, session, Nobody);
        let said = answer.done(lost)?;
        if let Some(text) = said["done"]["text"].as_str() {
            return Ok(Done {
                spoken: text.into(),
                ..Done::of(text)
            });
        }
        let failed = &said["failed"];
        let of = |name: &str| failed[name].as_str().unwrap_or_default();
        let how = match of("kind") {
            "refused" => How::Refused,
            "stopped" => How::Stopped,
            "operation" => How::Failed,
            "uncertain" => return Err(Failed::new(How::Uncertain, of("text"))),
            _ => return Err(Failed::new(How::Uncertain, lost)),
        };
        let origin = if failed["outside"] == true {
            "process"
        } else {
            OWN
        };
        Err(Failed::new(how, of("text")).said_by(origin, of("note")))
    }

    /// The site of the page that a call reads, and nothing when it names none.
    fn site_read(&self, args: &Args) -> Option<String> {
        let written = text(args, "url").trim().to_owned();
        let address = match args.get("result") {
            None => Some(written).filter(|it| !it.is_empty())?,
            Some(number) => {
                let found = self.0.listed(number)?;
                let same = |it: &str| jarvis_outgoing::canonical(it, false);
                let is_it = written.is_empty() || same(&written) == same(&found);
                is_it.then_some(found)?
            }
        };
        let host = split(&address).and_then(|parts| host(parts.netloc.as_deref()?));
        Some(host.map_or_else(|| say("does", "unknown_site", &[]), |(host, _)| host))
    }
}

/// The host and the port that stand in an address between its slashes.
fn host(site: &str) -> Option<(String, Option<u16>)> {
    let site = site.rsplit_once('@').map_or(site, |(_, site)| site);
    let (host, port) = match site.strip_prefix('[') {
        Some(rest) => rest.split_once(']')?,
        None => site.split_at(site.find(':').unwrap_or(site.len())),
    };
    let port = port.strip_prefix(':').filter(|port| !port.is_empty());
    let port = port.map(str::parse).transpose().ok()?;
    let host = Some(host.to_lowercase()).filter(|host| !host.is_empty())?;
    Some((host, port))
}

/// Words on one line and cut between two of them, as a sentence repeats them.
fn brief(words: &str) -> String {
    let most = WEB["answers"]["repeated"].as_u64().unwrap_or_default();
    let words: Vec<_> = words.split_whitespace().collect();
    let words = words.join(" ");
    let end = words
        .char_indices()
        .nth(usize::try_from(most).unwrap_or(usize::MAX));
    let Some((end, _)) = end else {
        return words;
    };
    let start = &words[..end];
    start
        .rsplit_once(' ')
        .map_or(start, |(start, _)| start)
        .into()
}

impl Group for Web {
    fn has(&self, tool: &str) -> bool {
        TOOLS.contains(&tool)
    }

    fn facts(&self, asked: &Asked<'_>) -> Result<Facts, Failed> {
        Ok(Facts {
            withheld: withheld(&asked.tool.name, asked.args),
            ..Facts::default()
        })
    }

    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        if asked.tool.name != OPENS {
            return Ok(asked.args.clone());
        }
        let mut args = Args::new();
        args.insert("url".into(), self.page(asked)?.into());
        Ok(args)
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        match &*asked.tool.name {
            WEATHER => self.weather(asked),
            OPENS => self.open(asked),
            _ => self.look_up(asked),
        }
    }

    fn summary(&self, asked: &Asked<'_>) -> String {
        let args = asked.args;
        match &*asked.tool.name {
            OPENS => {
                let site =
                    split(text(args, "url")).and_then(|parts| host(parts.netloc.as_deref()?));
                let site = match site {
                    None => page("unknown_site").to_owned(),
                    Some((host, None | Some(0))) => host,
                    Some((host, Some(port))) => page("port")
                        .replace("{host}", &host)
                        .replace("{port}", &port.to_string()),
                };
                page("does").replace("{site}", &site)
            }
            "web_read" => self.site_read(args).map_or_else(
                || say("does", "unnamed", &[]),
                |site| say("does", "web_read", &[("site", &site)]),
            ),
            name @ ("web_search" | "reddit_search" | "image_search") => {
                say("does", name, &[("query", &brief(text(args, "query")))])
            }
            _ => asked.tool.summary(args).unwrap_or_default(),
        }
    }

    fn kept(&self, text: &str) -> String {
        kept(text)
    }

    fn withheld(&self, tool: &str, args: &Args) -> Vec<String> {
        withheld(tool, args)
    }

    fn stays(&self, tool: &str, _args: &Args) -> bool {
        STAYS.contains(&tool)
    }

    fn heard(&self, words: &str) {
        self.0.heard(words);
    }

    fn gave(&self, text: &str) {
        self.0.gave(text);
    }

    fn memory(&self) -> Option<Arc<dyn Any + Send + Sync>> {
        Some(self.0.clone())
    }

    fn go_on(&mut self, memory: Arc<dyn Any + Send + Sync>) {
        if let Some(links) = Links::before(memory) {
            self.0 = links;
        }
    }
}
