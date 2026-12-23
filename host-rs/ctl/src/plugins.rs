//! `jarvisctl plugins`: lists, installs, uninstalls, updates and reviews the plugins
//! (`jarvis_host/pluginsync.py`). The work itself is in `jarvis_services::plugins`.

use std::cell::RefCell;

use jarvis_services::{
    lifecycle::Talk as _,
    plugins::{
        self, Action, Downloads, Listed, Reviewed, Trouble, Waiting, With, inventory, say, start_of,
    },
    runner::Runner,
    update::INTERRUPTED,
};
use serde_json::{Map, Value};

use crate::{
    change::{Call, Values},
    door::Answer,
    line::Asked,
};

/// Does it, or leaves it to Python before anything is said.
pub fn answer(call: Call, asked: &Asked, values: &Values) -> Option<Answer> {
    let (action, target) = (asked.value("action"), asked.value("target"));
    let accept = asked.value("--accept");
    let values = values.clone();
    if accept.is_some() && action != Some("review") {
        return Some(call.refused(say("accept_where", &[])));
    }
    let is_used = Downloads::is_used(&values);
    match action {
        Some("review") => {
            let (only, accept) = (target.map(str::to_owned), accept.unwrap_or_default());
            if !is_used {
                return Some(call.goes(|call| {
                    call.line(&say("nothing_to_review", &[]));
                    call.field("reviews", Value::Array(Vec::new()));
                    0
                }));
            }
            if let Some(why) = plugins::is_wrong(only.as_deref(), accept) {
                return Some(call.refused(why));
            }
            let accept = accept.to_owned();
            Some(call.goes(move |call| review(call, &values, only.as_deref(), &accept)))
        }
        Some("update") => Some(call.goes(move |call| {
            let code = match is_used {
                true => update(call, &values),
                false => {
                    call.line(&say("nothing_to_update", &[]));
                    0
                }
            };
            told(call, &values, code)
        })),
        Some(action @ ("install" | "uninstall")) => {
            let Some(plugin) = target.filter(|target| plugins::is_plugin(target)) else {
                return Some(call.refused(say("which_plugin", &[("action", action)])));
            };
            let plugin = plugin.to_owned();
            if action == "install" {
                // Python says what is wrong with one too many.
                call.place.planned(&[with(&values, &plugin)]).ok()?;
                return Some(call.goes(move |call| install(call, &values, &plugin)));
            }
            if !enabled(&values).contains(&plugin) {
                return Some(call.refused(say("uninstall_what", &[("plugin", &plugin)])));
            }
            Some(call.goes(move |call| uninstall(call, &values, &plugin)))
        }
        _ => Some(call.goes(move |call| list(call, &values))),
    }
}

/// Works on the plugins while no other program does. Returns the exit code when that failed.
fn work<T>(
    call: &mut Call,
    values: &Values,
    does: impl FnOnce(&mut Call, Downloads<'_>) -> Result<T, Trouble>,
) -> Result<T, u8> {
    let place = call.place.clone();
    let unnoted = RefCell::new(None);
    let log = call.log(values);
    let audit = |name: &str, event: Map<String, Value>| {
        let mut whole = Map::from_iter([("event".to_owned(), name.into())]);
        whole.extend(event);
        if let Err(why) = log.record(&whole.into()) {
            unnoted.borrow_mut().get_or_insert(why.to_string());
        }
    };
    let done = Runner::new(&place)
        .map_err(Trouble::from)
        .and_then(|mut ways| {
            let with = With::now(&place, values, &mut ways, &audit);
            does(call, Downloads::begin(with)?)
        });
    if let Some(why) = unnoted.take() {
        call.not_noted(&why);
    }
    done.map_err(|why| {
        call.warn(&why.to_string());
        match why {
            Trouble::Stopped => INTERRUPTED as u8,
            _ => 1,
        }
    })
}

/// Gives an agent the list as it is afterwards.
fn told(call: &mut Call, values: &Values, code: u8) -> u8 {
    if call.agent && code == 0 {
        let place = call.place.clone();
        let mut ways = Runner::of_a_look(&place);
        let rows = inventory(&place, values, &mut ways).unwrap_or_default();
        call.field("marketplaces", as_json(&rows));
    }
    code
}

fn as_json(rows: &impl serde::Serialize) -> Value {
    serde_json::to_value(rows).unwrap_or_default()
}

fn list(call: &mut Call, values: &Values) -> u8 {
    let place = call.place.clone();
    let mut ways = Runner::of_a_look(&place);
    let rows = inventory(&place, values, &mut ways).unwrap_or_default();
    if rows.is_empty() {
        call.line(&say("no_marketplaces", &[]));
    }
    for row in &rows {
        for line in listed(row) {
            call.line(&line);
        }
    }
    call.line(&say("only_skills", &[]));
    call.field("marketplaces", as_json(&rows));
    0
}

fn listed(row: &Listed) -> Vec<String> {
    let Some(name) = &row.name else {
        let mut lines = vec![say("listed_missing", &[("source", &row.source)])];
        lines.extend(
            row.error
                .iter()
                .map(|why| say("listed_error", &[("why", why)])),
        );
        return lines;
    };
    let at = match (&row.commit, &row.date) {
        (Some(commit), Some(date)) => {
            let day = date.get(..10).unwrap_or(date);
            say("listed_at", &[("commit", start_of(commit)), ("day", day)])
        }
        _ => String::new(),
    };
    let mut lines = vec![say(
        "listed",
        &[("name", name), ("source", &row.source), ("at", &at)],
    )];
    for plugin in &row.plugins {
        let state = match plugin.enabled {
            true => say("enabled", &[("count", &plugin.guides.len().to_string())]),
            false => say("not_enabled", &[]),
        };
        let about = [("name", &*plugin.name), ("state", &state)];
        lines.push(say("listed_plugin", &about));
        if !plugin.ignored.is_empty() {
            let parts = plugin.ignored.join(", ");
            lines.push(say("listed_ignored", &[("parts", &parts)]));
        }
    }
    let refused = row.refused.iter().flatten();
    lines.extend(refused.map(|why| say("listed_refused", &[("why", why)])));
    lines
}

fn update(call: &mut Call, values: &Values) -> u8 {
    let changes = match work(call, values, |_, mut downloads| downloads.sync(true)) {
        Ok(changes) => changes,
        Err(code) => return code,
    };
    let has = |wanted: Action| changes.iter().any(|change| change.action == wanted);
    for change in &changes {
        match change.action {
            Action::Failed => call.trouble(&change.line()),
            _ => call.line(&change.line()),
        }
    }
    if has(Action::Downloaded) || has(Action::Updated) {
        call.line(&say("after_restart", &[]));
    }
    u8::from(has(Action::Failed))
}

fn review(call: &mut Call, values: &Values, only: Option<&str>, accept: &str) -> u8 {
    let rows = work(call, values, |_, mut downloads| {
        downloads.review(only, accept)
    });
    let rows = match rows {
        Ok(rows) => rows,
        Err(code) => return code,
    };
    if rows.is_empty() {
        call.line(&say("nothing_downloaded", &[]));
    }
    let mut code = 0;
    for row in &rows {
        let refused = row
            .waits
            .as_ref()
            .is_some_and(|waits| waits.refused.is_some());
        code |= u8::from(row.error.is_some() || refused);
        show(call, row);
    }
    call.field("reviews", as_json(&rows));
    code
}

fn show(call: &mut Call, row: &Reviewed) {
    let name = ("name", &*row.name);
    if let Some(why) = &row.error {
        call.trouble(&say("review_failed", &[name, ("why", why)]));
        return;
    }
    let installed = match &*row.installed {
        "" => say("review_nothing", &[]),
        commit => start_of(commit).to_owned(),
    };
    let installed = ("installed", &*installed);
    let Some(waits) = &row.waits else {
        call.line(&say("review_current", &[name, installed]));
        return;
    };
    let about = [
        name,
        installed,
        ("waiting", start_of(&waits.waiting)),
        ("first_seen", &waits.first_seen),
        ("eligible", &waits.eligible),
    ];
    call.line(&say("review_held", &about));
    show_changes(call, waits);
    let (most, _) = plugins::most_shown();
    if waits.diff_cut {
        call.line(&say("review_cut", &[("limit", &most.to_string())]));
    }
    if waits.accepted {
        call.line(&say("review_accepted", &[]));
    } else if let Some(why) = &waits.refused {
        call.trouble(&say("review_refused", &[("why", why)]));
    } else if !waits.diff_cut {
        call.line(&say("review_how", &[name, ("waiting", &waits.waiting)]));
    }
}

fn show_changes(call: &mut Call, waits: &Waiting) {
    let (_, most) = plugins::most_shown();
    let others = waits
        .files
        .iter()
        .filter(|file| !waits.guides.contains(file));
    let others: Vec<_> = others.take(most).map(String::as_str).collect();
    let others = match &*others {
        [] => String::new(),
        _ => say("review_others", &[("others", &others.join(", "))]),
    };
    let (files, guides) = (waits.files.len(), waits.guides.len());
    let about = [
        ("files", &*files.to_string()),
        ("skills", &guides.to_string()),
        ("others", &others),
    ];
    call.line(&say("review_files", &about));
    if !waits.sources.is_empty() {
        let sources = waits.sources.join(", ");
        call.line(&say("review_sources", &[("sources", &sources)]));
        call.line(&say("review_sources_wait", &[]));
    }
    let mut print = |label: &str, text: &str| {
        call.line(&say(label, &[]));
        for line in plugins::lines(text) {
            call.line(&say("review_line", &[("line", line)]));
        }
    };
    if !waits.market_diff.is_empty() {
        print("review_market", &waits.market_diff);
    }
    match waits.diff.is_empty() {
        true => print("review_no_skills", ""),
        false => print("review_skills", &waits.diff),
    }
}

fn enabled(values: &Values) -> Vec<String> {
    let enabled = values["plugins"]["enabled"]
        .as_array()
        .into_iter()
        .flatten();
    enabled
        .filter_map(Value::as_str)
        .map(str::to_owned)
        .collect()
}

type Change = (&'static [&'static str], Value);

/// The change that enables a plugin beside those that are.
fn with(values: &Values, plugin: &str) -> Change {
    let mut enabled = enabled(values);
    if !enabled.iter().any(|one| one == plugin) {
        enabled.push(plugin.to_owned());
    }
    (&["plugins", "enabled"], enabled.into())
}

/// The changes that disable a plugin, and take its guides out of what is always on.
fn without(values: &Values, plugin: &str) -> Vec<Change> {
    let name = plugin.split_once('@').map_or(plugin, |(name, _)| name);
    let is_its = |guide: &str| guide.split_once(':').is_some_and(|(of, _)| of == name);
    let mut left = enabled(values);
    left.retain(|one| one != plugin);
    let mut changes: Vec<Change> = vec![(&["plugins", "enabled"], left.into())];
    let on = &values["plugins"]["always_on"];
    let channels: [&'static [&'static str]; 3] = [
        &["plugins", "always_on", "chat"],
        &["plugins", "always_on", "voice"],
        &["plugins", "always_on", "coding"],
    ];
    for way in channels {
        let guides = on[way[2]].as_array().into_iter().flatten();
        let left = guides.filter(|guide| !guide.as_str().is_some_and(is_its));
        changes.push((way, left.cloned().collect()));
    }
    let arguments = values["plugins"]["always_on_args"].as_object();
    let left = arguments
        .into_iter()
        .flatten()
        .filter(|(guide, _)| !is_its(guide));
    let left = left.map(|(guide, value)| (guide.clone(), value.clone()));
    changes.push((
        &["plugins", "always_on_args"],
        Value::Object(left.collect()),
    ));
    changes
}

fn install(call: &mut Call, values: &Values, plugin: &str) -> u8 {
    let installed = work(call, values, |_, mut downloads| downloads.install(plugin));
    let installed = match installed {
        Ok(installed) => installed,
        Err(code) => return code,
    };
    if !installed.fetched.is_empty() {
        let marketplaces = installed.fetched.join(", ");
        call.line(&say(
            "installed_fetched",
            &[("marketplaces", &marketplaces)],
        ));
    }
    // What another program enabled meanwhile stays.
    let values = match call.save_what(|now| Ok(Some(vec![with(now, plugin)]))) {
        Ok(values) => values,
        Err(code) => return code,
    };
    let name = plugin.split_once('@').map_or(plugin, |(name, _)| name);
    let place = call.place.clone();
    let guides = plugins::skills_of(&place, &values, name);
    let skills = match &*guides {
        [] => say("none", &[]),
        _ => guides.join(", "),
    };
    let count = guides.len().to_string();
    let about = [("plugin", plugin), ("count", &count), ("skills", &skills)];
    call.line(&say("installed", &about));
    if let Some(waits) = &installed.waits {
        let about = [("line", &*waits.line()), ("plugin", plugin)];
        call.line(&say("installed_waits", &about));
    }
    let ignored = plugins::ignored_of(&values, plugin);
    if !ignored.is_empty() {
        let parts = ignored.join(", ");
        call.line(&say("installed_ignored", &[("parts", &parts)]));
    }
    let marketplace = ("marketplace", &*installed.marketplace);
    call.line(&say("installed_how", &[marketplace]));
    told(call, &values, 0)
}

fn uninstall(call: &mut Call, values: &Values, plugin: &str) -> u8 {
    let mut after = None;
    let done = work(call, values, |call, mut downloads| {
        let own = downloads.only_of(plugin);
        // Ending after this leaves folders that nothing uses, and not a plugin without its folder.
        let saved = call.save_what(|now| Ok(Some(without(now, plugin))));
        let is_saved = saved.is_ok();
        after = Some(saved);
        match is_saved {
            true => downloads.uninstalled(plugin, &own),
            false => Ok(()),
        }
    });
    let values = match (done, after) {
        (Err(code), _) | (Ok(()), Some(Err(code))) => return code,
        (Ok(()), Some(Ok(values))) => values,
        (Ok(()), None) => return 1,
    };
    call.line(&say("uninstalled", &[("plugin", plugin)]));
    told(call, &values, 0)
}
