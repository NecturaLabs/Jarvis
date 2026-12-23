//! The account's hosted Web sites. The server checks ownership and builds every release.
use std::sync::atomic::AtomicBool;

use serde_json::{Value, json};

use crate::{
    Gateway,
    http::{Failure, Result},
    tools::{answer, invalid_args, required},
};

const ROUTE: &str = "/gateway/v1/sites";
const VISIBILITY: [&str; 2] = jarvis_contracts::CHOICES.at("site_visibility").names();

/// One site on one line, with its address on the next.
fn line(site: &Value) -> Option<String> {
    let until = site["expires_at"]
        .as_f64()
        .filter(|at| *at > 0.)
        .and_then(|at| jiff::Timestamp::from_second(at as i64).ok())
        .map(|at| jiff::tz::TimeZone::system().to_datetime(at))
        .map(|at| at.strftime(" until %Y-%m-%d %H:%M").to_string())
        .unwrap_or_default();
    let state = if site["live"] == true {
        format!("online{until}")
    } else if site["expired"] == true {
        "expired, no longer online".into()
    } else {
        "not published yet".into()
    };
    Some(format!(
        "{} (folder {}, ID {}): {}, {state}\n  {}",
        site["title"].as_str()?,
        site["path"].as_str()?,
        site["id"].as_str()?,
        site["visibility"].as_str()?,
        site["url"].as_str()?,
    ))
}

/// The result with the addresses of these sites. The server made them; a title or a folder may
/// be the model's own words.
fn giving(mut result: Value, sites: &[Value]) -> Value {
    result["gives"] = sites.iter().map(|site| site["url"].clone()).collect();
    result
}

/// The one site with this ID, folder or title.
fn find<'a>(rows: &'a [Value], wanted: &str) -> Result<&'a Value> {
    for key in ["id", "path", "title"] {
        let mut same = rows.iter().filter(|row| {
            row[key]
                .as_str()
                .is_some_and(|s| s.eq_ignore_ascii_case(wanted))
        });
        if let Some(row) = same.next() {
            return if same.next().is_none() {
                Ok(row)
            } else {
                Err(Failure::new(
                    "invalid_arguments",
                    format!("Several sites have this {key}. Use the ID from site_list."),
                ))
            };
        }
    }
    Err(Failure::new(
        "invalid_arguments",
        "No site has this ID, folder or title. See site_list.",
    ))
}

impl Gateway {
    fn site_rows(&self, cancel: &AtomicBool) -> Result<Vec<Value>> {
        let data = self
            .session
            .json("GET", ROUTE, &Value::Null, cancel)
            .map_err(|error| match error.status {
                404 => Failure::new(
                    "unsupported",
                    "This Jarvis server cannot manage sites from the CLI yet. Use Sites in Jarvis Web.",
                ),
                _ => error,
            })?;
        data["sites"]
            .as_array()
            .cloned()
            .ok_or_else(Failure::invalid)
    }

    pub(crate) fn sites(&self, name: &str, args: &Value, cancel: &AtomicBool) -> Result<Value> {
        let rows = self.site_rows(cancel)?;
        if name == "site_list" {
            let lines: Vec<_> = rows.iter().filter_map(line).collect();
            let text = if lines.is_empty() {
                "No hosted sites.".into()
            } else {
                lines.join("\n")
            };
            return Ok(giving(answer(true, text, "file"), &rows));
        }
        let action = required(args, "action")?;
        if action == "publish" {
            let mut body = json!({"path":required(args, "folder")?});
            for key in ["title", "ttl_hours"] {
                if !args[key].is_null() {
                    body[key] = args[key].clone();
                }
            }
            let folder = body["path"].as_str().unwrap_or_default().trim_matches('/');
            if rows.iter().any(|row| row["path"] == folder) {
                return Err(Failure::new(
                    "invalid_arguments",
                    "This folder already has a site. Use action=update for new content.",
                ));
            }
            return self.changed("create", &body, cancel);
        }
        let row = find(&rows, required(args, "site")?)?;
        // Another window may change the site in between. The server then refuses.
        let mut body = json!({"id":row["id"],"revision":row["revision"]});
        match action {
            "update" | "resume" => {
                body["action"] = json!(if action == "update" {
                    "release"
                } else {
                    action
                });
                if !args["ttl_hours"].is_null() {
                    body["ttl_hours"] = args["ttl_hours"].clone();
                }
            }
            "rollback" => body["action"] = json!(action),
            "rename" => body["title"] = json!(required(args, "title")?),
            shown if VISIBILITY.contains(&shown) => body["visibility"] = json!(shown),
            "stop" => {
                let done = self
                    .session
                    .json("POST", &format!("{ROUTE}/delete"), &body, cancel)?;
                if done["deleted"] != true {
                    return Err(Failure::invalid());
                }
                let title = row["title"].as_str().unwrap_or_default();
                return Ok(answer(
                    true,
                    format!("Stopped hosting {title}. Its files are still in the workspace."),
                    "tool_status",
                ));
            }
            _ => return Err(invalid_args()),
        }
        self.changed("update", &body, cancel)
    }

    fn changed(&self, route: &str, body: &Value, cancel: &AtomicBool) -> Result<Value> {
        let done = self
            .session
            .json("POST", &format!("{ROUTE}/{route}"), body, cancel)?;
        let site = &done["site"];
        let text = line(site).ok_or_else(Failure::invalid)?;
        let shown = answer(true, text, "tool_status");
        Ok(giving(shown, std::slice::from_ref(site)))
    }
}
