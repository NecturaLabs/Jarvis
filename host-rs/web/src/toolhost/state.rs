//! The links of a chat between its requests (`webchat/web_state.py`). The server keeps them with the chat
//! in a form of its own; the look-ups take and give the record of `jarvis-tools-web`.

use std::collections::HashSet;

use jarvis_outgoing::{Given, text::is_printable};
use serde_json::{Value, json};

use crate::engine::turn::links::{
    Image, LONGEST_HEAD, LONGEST_TITLE, MOST_PIXELS, REMEMBERED, State, is_host, is_post, is_url,
    newest,
};

fn once<'a>(names: impl Iterator<Item = &'a String>) -> Vec<&'a String> {
    let mut seen = HashSet::new();
    names.filter(|name| seen.insert(*name)).collect()
}

/// The record of a chat that has `raw`. What is no such state leaves an empty one.
pub fn record(raw: &str) -> Value {
    let Some(state) = State::read(raw) else {
        return json!({});
    };
    let images = state.images.iter().map(|image| {
        json!([image.id, {
            "title": image.title,
            "image_url": image.image_url,
            "page_url": image.page_url,
            "width": image.width,
            "height": image.height,
            "thumbnail_url": image.thumbnail_url,
        }])
    });
    json!({
        "given": state.given,
        "web": state.web,
        "urls": once(state.results.iter().map(|(_, url)| url)),
        "posts": once(state.posts.iter().map(|(_, id)| id)),
        "post_heads": state.post_heads,
        "listed": {"last": state.last, "items": state.results},
        "listed_posts": {"last": state.post_last, "items": state.posts},
        "blocked": state.blocked,
        "unreadable": state.unreadable,
        "images": images.collect::<Vec<_>>(),
        "image_number": state.image_number,
    })
}

fn clean(text: &str, most: usize) -> String {
    text.chars()
        .filter(|c| is_printable(*c))
        .take(most)
        .collect()
}

fn rows(value: &Value) -> impl Iterator<Item = &Value> {
    value.as_array().into_iter().flatten()
}

fn words(value: &Value) -> impl Iterator<Item = &str> {
    rows(value).filter_map(Value::as_str)
}

/// The numbered rows of a list whose words are good.
fn numbered(value: &Value, is_good: fn(&str) -> bool) -> Vec<(u64, String)> {
    let rows = rows(&value["items"]).filter_map(|row| Some((row[0].as_u64()?, row[1].as_str()?)));
    let good = rows.filter(|(_, text)| is_good(text));
    good.map(|(number, text)| (number, text.to_owned()))
        .collect()
}

/// What is kept of `record` with the chat, with the addresses that were `given` since and whether text of
/// the web came.
pub fn kept(record: &Value, (given, has_web): (Vec<String>, bool)) -> String {
    let number = |value: &Value| value.as_u64().unwrap_or_default();
    let results = numbered(&record["listed"], is_url);
    let posts = numbered(&record["listed_posts"], is_post);
    let listed: HashSet<_> = results.iter().map(|(_, url)| &**url).collect();
    let unreadable = words(&record["unreadable"]).filter(|url| listed.contains(url));
    let unreadable = unreadable.map(str::to_owned).collect();
    let has_post = |id: &str| posts.iter().any(|(_, post)| post == id);
    let heads = rows(&record["post_heads"]).filter_map(|row| {
        let (id, head) = (row[0].as_str()?, clean(row[1].as_str()?, LONGEST_HEAD));
        (has_post(id) && !head.is_empty()).then(|| (id.to_owned(), head))
    });
    let image_number = number(&record["image_number"]);
    let images = rows(&record["images"]).filter_map(|row| {
        let of = |name: &str| row[1][name].as_str().unwrap_or_default().to_owned();
        let good = |name: &str| Some(of(name)).filter(|url| is_url(url)).unwrap_or_default();
        let image = Image {
            id: row[0].as_str()?.to_owned(),
            title: clean(&of("title"), LONGEST_TITLE),
            image_url: of("image_url"),
            page_url: good("page_url"),
            width: number(&row[1]["width"]).min(MOST_PIXELS),
            height: number(&row[1]["height"]).min(MOST_PIXELS),
            thumbnail_url: good("thumbnail_url"),
        };
        image.is_good(image_number).then_some(image)
    });
    let mut images: Vec<_> = images.collect();
    images.drain(..images.len().saturating_sub(REMEMBERED));
    let mut all: Vec<_> = words(&record["given"]).collect();
    all.retain(|digest| !given.iter().any(|new| new == digest));
    let all = Given::restored(all.into_iter().chain(given.iter().map(String::as_str)));
    let blocked = words(&record["blocked"]).filter(|host| is_host(host));
    let state = State {
        last: number(&record["listed"]["last"]),
        blocked: blocked.map(str::to_owned).collect(),
        unreadable,
        post_last: number(&record["listed_posts"]["last"]),
        post_heads: heads.collect(),
        image_number,
        images,
        given: newest(&all).into_iter().map(str::to_owned).collect(),
        web: has_web || record["web"] == true,
        results,
        posts,
        ..State::default()
    };
    state.fitted()
}

#[cfg(test)]
mod tests {
    use jarvis_tools_web::found::Record;

    use super::*;

    const PAGE: &str = "https://tides.example/today";

    #[test]
    fn the_links_of_a_chat_come_back_as_they_were_kept() {
        let state = json!({
            "last": 3, "results": [[1, PAGE], [3, "https://b.example/"]],
            "blocked": ["c.example"], "unreadable": [PAGE],
            "post_last": 4, "posts": [[4, "1abc"]], "post_heads": [["1abc", "A tide"]],
            "image_number": 2,
            "images": [{
                "id": "i2", "title": "A pier", "image_url": PAGE, "page_url": "", "width": 4,
                "height": 0, "thumbnail_url": "",
            }],
            "given": ["ab".repeat(16)], "web": true,
        });
        let record = record(&state.to_string());
        // The look-ups take it as it is.
        let taken: Record = serde_json::from_value(record.clone()).unwrap();
        let kept = kept(&json!(taken), (Vec::new(), false));
        assert_eq!(serde_json::from_str::<Value>(&kept).unwrap(), state);
        assert_eq!(super::record("no state"), json!({}));
        assert!(State::read(&super::kept(&json!({}), (Vec::new(), false))).is_some());
    }

    #[test]
    fn only_what_the_server_takes_is_kept_and_what_was_given_since_comes_last() {
        let (old, new) = ("ab".repeat(16), "cd".repeat(16));
        let record = json!({
            "listed": {"last": 9, "items": [[1, "ftp://a.example/"], [2, PAGE]]},
            "unreadable": ["ftp://a.example/", PAGE],
            "blocked": ["a b", "c.example"],
            "listed_posts": {"last": 2, "items": [[1, "NO"], [2, "yes1"]]},
            "post_heads": [["NO", "Lost"], ["yes1", "A\n tide"]],
            "image_number": 1,
            "images": [
                ["i1", {"title": "A\npier", "image_url": PAGE, "page_url": "file:///x", "width": 900_000}],
                ["i7", {"title": "Later", "image_url": PAGE}],
            ],
            "given": [new, old],
            "web": false,
        });
        let kept = kept(&record, (vec![new.clone()], true));
        assert!(State::read(&kept).is_some(), "{kept}");
        let kept: Value = serde_json::from_str(&kept).unwrap();
        assert_eq!(kept["results"], json!([[2, PAGE]]));
        assert_eq!(kept["unreadable"], json!([PAGE]));
        assert_eq!(kept["blocked"], json!(["c.example"]));
        assert_eq!(kept["post_heads"], json!([["yes1", "A tide"]]));
        assert_eq!(kept["images"].as_array().unwrap().len(), 1);
        assert_eq!(kept["images"][0]["title"], "Apier");
        assert_eq!(kept["images"][0]["page_url"], "");
        assert_eq!(kept["given"], json!([old, new]));
        assert_eq!(kept["web"], true);
    }
}
