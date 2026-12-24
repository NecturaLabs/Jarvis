//! What a chat's web tools listed so far, and which addresses it was given: `webchat/web_state.py` in
//! Rust. The tools write it, so it is read as strictly as anything a sandbox says. A reply never adds
//! to it.

use std::collections::HashSet;

use jarvis_contracts::Json;
use jarvis_outgoing::{
    Given,
    text::{is_printable, is_space},
    url::split,
};
use serde::{Deserialize, Serialize};

/// Its bytes at most, as text.
const MOST: usize = 32_768;
const LONGEST_URL: usize = 2_048;
pub const LONGEST_HEAD: usize = 200;
pub const LONGEST_TITLE: usize = Json::new(include_str!("../../../../../contracts/web.json"))
    .at("limits")
    .at("search_title")
    .whole();
/// Of each kind that is remembered.
pub const REMEMBERED: usize = 60;
/// Addresses given in a chat that are kept with it, as digests.
const MOST_GIVEN: usize = 120;
pub const MOST_PIXELS: u64 = 100_000;
const MOST_NUMBER: u64 = (1 << 53) - 1;

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Image {
    pub id: String,
    pub title: String,
    pub image_url: String,
    #[serde(default)]
    pub page_url: String,
    #[serde(default)]
    pub width: u64,
    #[serde(default)]
    pub height: u64,
    #[serde(default)]
    pub thumbnail_url: String,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct State {
    pub last: u64,
    pub results: Vec<(u64, String)>,
    /// Of older chats. Read, never written.
    #[serde(default, skip_serializing)]
    pub owner_hashes: Vec<String>,
    pub blocked: Vec<String>,
    pub unreadable: Vec<String>,
    #[serde(default)]
    pub post_last: u64,
    #[serde(default)]
    pub posts: Vec<(u64, String)>,
    #[serde(default)]
    pub post_heads: Vec<(String, String)>,
    #[serde(default)]
    pub image_number: u64,
    #[serde(default)]
    pub images: Vec<Image>,
    #[serde(default)]
    pub given: Vec<String>,
    /// Whether text of the web is in the chat.
    #[serde(default)]
    pub web: bool,
}

fn is_long(text: &str, most: usize) -> bool {
    text.chars().count() > most
}

pub fn is_url(url: &str) -> bool {
    let is_word = !url.chars().any(|c| is_space(c) || c < ' ');
    let Some(parts) = split(url).filter(|_| is_word && !is_long(url, LONGEST_URL)) else {
        return false;
    };
    let is_web = parts
        .scheme
        .as_deref()
        .is_some_and(|it| ["http", "https"].contains(&it));
    let has_host = !parts.host_and_port().0.is_empty();
    let port = matches!(parts.port(), Ok(None | Some(80 | 443)));
    is_web && has_host && !parts.has_user() && port
}

/// Whether `text` has from one to `most` characters, all of them good.
pub fn is_made_of(text: &str, most: usize, is_good: fn(char) -> bool) -> bool {
    !text.is_empty() && !is_long(text, most) && text.chars().all(is_good)
}

pub fn is_host(host: &str) -> bool {
    is_made_of(host, 253, |c| {
        c.is_ascii_alphanumeric() || ".:-".contains(c)
    })
}

fn is_hex(c: char) -> bool {
    matches!(c, '0'..='9' | 'a'..='f')
}

pub fn is_post(id: &str) -> bool {
    is_made_of(id, 12, |c| matches!(c, '0'..='9' | 'a'..='z'))
}

/// Whether the numbers rise, up to `last`.
fn rise<T>(rows: &[(u64, T)], last: u64) -> bool {
    let is_in = rows.iter().all(|(at, _)| (1..=last).contains(at));
    is_in && rows.windows(2).all(|two| two[0].0 < two[1].0)
}

impl Image {
    pub fn is_good(&self, last: u64) -> bool {
        let number = self.id.strip_prefix('i');
        let number = number.filter(|it| is_made_of(it, 10, |c| c.is_ascii_digit()));
        let number = number.filter(|it| !it.starts_with('0'));
        let is_known = number
            .and_then(|it| it.parse::<u64>().ok())
            .is_some_and(|it| it <= last);
        let is_none_or_url = |url: &str| url.is_empty() || is_url(url);
        is_known
            && !is_long(&self.title, LONGEST_TITLE)
            && self.title.chars().all(is_printable)
            && is_url(&self.image_url)
            && is_none_or_url(&self.page_url)
            && is_none_or_url(&self.thumbnail_url)
            && self.width.max(self.height) <= MOST_PIXELS
    }
}

impl State {
    pub fn read(raw: &str) -> Option<Self> {
        let state: Self = Some(raw)
            .filter(|raw| raw.len() <= MOST)
            .and_then(|raw| serde_json::from_str(raw).ok())?;
        state.is_good().then_some(state)
    }

    fn is_good(&self) -> bool {
        let lists = [
            self.results.len(),
            self.owner_hashes.len(),
            self.blocked.len(),
            self.unreadable.len(),
            self.posts.len(),
            self.post_heads.len(),
            self.images.len(),
        ];
        let numbers = [self.last, self.post_last, self.image_number];
        let listed: HashSet<_> = self.results.iter().map(|(_, url)| url).collect();
        let posts: HashSet<_> = self.posts.iter().map(|(_, id)| id).collect();
        let images: HashSet<_> = self.images.iter().map(|image| &image.id).collect();
        lists.into_iter().all(|count| count <= REMEMBERED)
            && numbers.into_iter().all(|number| number <= MOST_NUMBER)
            && self.given.len() <= MOST_GIVEN
            && rise(&self.results, self.last)
            && self.results.iter().all(|(_, url)| is_url(url))
            && self
                .owner_hashes
                .iter()
                .all(|it| it.len() == 64 && it.chars().all(is_hex))
            && self.blocked.iter().all(|host| is_host(host))
            && self.unreadable.iter().all(|url| listed.contains(url))
            && rise(&self.posts, self.post_last)
            && self.posts.iter().all(|(_, id)| is_post(id))
            && self.post_heads.iter().all(|(id, head)| {
                posts.contains(id) && is_made_of(head, LONGEST_HEAD, is_printable)
            })
            && images.len() == self.images.len()
            && self
                .images
                .iter()
                .all(|image| image.is_good(self.image_number))
            && self
                .given
                .iter()
                .all(|it| it.len() == 32 && it.chars().all(is_hex))
    }

    fn text(&self) -> String {
        serde_json::to_string(self).unwrap_or_default()
    }

    /// As it is kept, with what does not fit left out, the oldest first.
    pub fn fitted(mut self) -> String {
        self.unreadable.sort();
        self.unreadable.dedup();
        let mut heads: Vec<(String, String)> = Vec::new();
        for (id, head) in std::mem::take(&mut self.post_heads) {
            match heads.iter_mut().find(|(of, _)| *of == id) {
                Some((_, kept)) => *kept = head,
                None => heads.push((id, head)),
            }
        }
        self.post_heads = heads;
        loop {
            let text = self.text();
            if text.len() <= MOST {
                return text;
            }
            if !self.images.is_empty() {
                self.images.remove(0);
            } else if !self.posts.is_empty() {
                let (_, id) = self.posts.remove(0);
                self.post_heads.retain(|(of, _)| *of != id);
            } else if !self.given.is_empty() {
                self.given.remove(0);
            } else if self.results.is_empty() {
                return text;
            } else {
                let (_, url) = self.results.remove(0);
                self.unreadable.retain(|of| *of != url);
            }
        }
    }
}

/// The links of one request.
pub struct Links {
    /// What the chat had before it.
    before: State,
    /// What the tools say of it now.
    now: Option<State>,
    /// The addresses its files and commands gave.
    given: Given,
}

impl Links {
    pub fn new(before: &str) -> Self {
        let before = State::read(before);
        Self {
            now: before.clone(),
            before: before.unwrap_or_default(),
            given: Given::default(),
        }
    }

    /// Takes what the tools say of them now. What is no such state leaves none.
    pub fn told(&mut self, state: &str) {
        self.now = State::read(state);
    }

    /// The addresses and posts that allowed searches listed.
    pub fn listed(&self) -> HashSet<String> {
        let state = self.now.as_ref();
        let rows = state.map(|state| state.results.iter().chain(&state.posts));
        let rows = rows.into_iter().flatten();
        rows.map(|(_, listed)| listed.clone()).collect()
    }

    /// The address that a search listed under this number.
    pub fn numbered(&self, number: u64) -> Option<String> {
        let mut rows = self.now.as_ref()?.results.iter();
        let (_, url) = rows.find(|(at, _)| *at == number)?;
        Some(url.clone())
    }

    /// Remembers the addresses in what a file or a command gave. Only
    /// while the chat holds no text of the web: a page could have the model write one there and read it
    /// back. `has_web`: this request read such text itself.
    pub fn read(&mut self, text: &str, has_web: bool) {
        if !has_web {
            self.gave(text);
        }
    }

    /// The same for words that were added.
    pub fn gave(&mut self, text: &str) {
        if !self.before.web {
            self.given.read(text);
        }
    }

    /// The state to keep with the chat, with the addresses that `words` and the request's work gave.
    /// None changes nothing. Without a reply (`has_reply`) what its tools listed is not kept.
    pub fn kept(self, words: &str, has_reply: bool) -> Option<String> {
        let now = self.now.filter(|_| has_reply);
        let said = now.as_ref().map(State::text);
        let mut state = now.unwrap_or(self.before);
        // An address that was there already keeps its place.
        let mut all: Vec<_> = state.given.iter().map(String::as_str).collect();
        for digest in newest(&self.given) {
            if !all.contains(&digest) {
                all.push(digest);
            }
        }
        let mut given = Given::restored(all);
        given.read(words);
        let given: Vec<_> = newest(&given).into_iter().map(str::to_owned).collect();
        if state.given == given {
            return said;
        }
        state.given = given;
        Some(state.fitted())
    }
}

pub fn newest(given: &Given) -> Vec<&str> {
    let all = given.newest();
    let from = all.len().saturating_sub(MOST_GIVEN);
    all[from..].to_vec()
}

#[cfg(test)]
mod tests {
    use serde_json::{Value, json};

    use super::*;

    const PAGE: &str = "https://tides.example/today";

    fn state(with: &Value) -> String {
        let mut state = json!({
            "last": 2, "results": [[1, PAGE], [2, "https://b.example/"]],
            "blocked": ["c.example"], "unreadable": [PAGE],
            "post_last": 3, "posts": [[3, "1abc"]], "post_heads": [["1abc", "A tide"]],
            "image_number": 1, "images": [], "given": [], "web": false,
        });
        let with = with.as_object().cloned().unwrap();
        state.as_object_mut().unwrap().extend(with);
        state.to_string()
    }

    #[test]
    fn a_state_that_no_tool_wrote_so_is_none() {
        let image = |with: Value| {
            let mut image = json!({"id": "i1", "title": "A pier", "image_url": PAGE});
            let with = with.as_object().cloned().unwrap();
            image.as_object_mut().unwrap().extend(with);
            json!({"images": [image]})
        };
        for good in [
            json!({}),
            image(json!({})),
            image(json!({"page_url": PAGE, "width": 4})),
            json!({"owner_hashes": ["ab".repeat(32)]}),
        ] {
            assert!(State::read(&state(&good)).is_some(), "{good}");
        }
        for bad in [
            json!({"last": 1}),
            json!({"last": 2.5}),
            json!({"last": -1}),
            json!({"web": 1}),
            json!({"more": 1}),
            json!({"results": [[2, PAGE], [1, PAGE]]}),
            json!({"results": [[0, PAGE]]}),
            json!({"results": [[1, "ftp://a.example/"]]}),
            json!({"results": [[1, "https://a.example:8080/"]]}),
            json!({"results": [[1, "https://me@a.example/"]]}),
            json!({"results": [[1, "https://a.example/a b"]]}),
            json!({"results": [[1, format!("https://a.example/{}", "x".repeat(LONGEST_URL))]]}),
            json!({"unreadable": ["https://other.example/"]}),
            json!({"blocked": ["a b"]}),
            json!({"posts": [[3, "A"]]}),
            json!({"post_heads": [["zzz", "A tide"]]}),
            json!({"post_heads": [["1abc", "A\ntide"]]}),
            json!({"given": ["xyz"]}),
            json!({"given": vec!["ab".repeat(16); MOST_GIVEN + 1]}),
            image(json!({"id": "i2"})),
            image(json!({"id": "i01"})),
            image(json!({"image_url": "file:///etc/passwd"})),
            image(json!({"width": MOST_PIXELS + 1})),
        ] {
            assert_eq!(State::read(&state(&bad)), None, "{bad}");
        }
        assert_eq!(State::read(""), None);
        assert_eq!(
            State::read(&format!("{}{}", state(&json!({})), " ".repeat(MOST))),
            None
        );
    }

    #[test]
    fn what_a_search_listed_is_kept_only_with_a_reply() {
        let mut links = Links::new("");
        assert!(links.listed().is_empty());
        links.told(&state(&json!({})));
        assert!(links.listed().contains(PAGE));
        assert!(links.listed().contains("1abc"));
        assert!(links.kept("No address.", true).unwrap().contains(PAGE));
        let mut links = Links::new("");
        links.told(&state(&json!({})));
        assert_eq!(links.kept("No address.", false), None);
    }

    #[test]
    fn addresses_of_the_work_and_the_words_are_kept_the_newest_last() {
        let mut links = Links::new("");
        links.gave("See https://a.example/1 and https://a.example/2 there");
        let kept = links.kept("Read https://a.example/1 again", false).unwrap();
        let given = State::read(&kept).unwrap().given;
        assert_eq!(given.len(), 2);
        let mut again = Links::new(&kept);
        again.gave("https://a.example/2");
        assert_eq!(
            again.kept("https://a.example/1", false),
            None,
            "nothing is new"
        );
    }

    #[test]
    fn a_page_can_give_no_address_through_a_file() {
        let mut links = Links::new(&state(&json!({"web": true})));
        links.gave("https://a.example/1");
        assert_eq!(links.kept("", false), None);
    }

    #[test]
    fn a_state_too_long_to_keep_loses_its_oldest_rows() {
        let url = |at: usize| format!("https://a.example/{at}/{}", "x".repeat(465));
        let results: Vec<_> = (1..=REMEMBERED).map(|at| json!([at, url(at)])).collect();
        let given: Vec<_> = (0..40).map(|at| format!("{at:032x}")).collect();
        let before = state(&json!({
            "last": REMEMBERED, "results": results, "unreadable": [url(2), url(1)], "given": given,
        }));
        assert!(before.len() <= MOST, "{}", before.len());
        let many: Vec<_> = (0..80)
            .map(|at| format!("https://b.example/{at}"))
            .collect();
        let kept = Links::new(&before).kept(&many.join(" "), false).unwrap();
        let state = State::read(&kept).unwrap();
        assert!(state.posts.is_empty() && state.post_heads.is_empty());
        assert!(state.given.len() < 120, "{}", state.given.len());
        assert_eq!(state.unreadable, [url(1), url(2)]);
        assert_eq!(state.results.len(), REMEMBERED);
    }
}
