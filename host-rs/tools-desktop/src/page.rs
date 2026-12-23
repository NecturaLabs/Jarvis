//! `open_url`: one web address, given to the user's own browser.

use std::{net::Ipv6Addr, path::PathBuf};

use jarvis_system::until::Until;
use jarvis_tools_web::text::is_printable;
use serde::{Deserialize, Serialize};
use unicode_normalization::UnicodeNormalization as _;

use crate::{
    caller::{Caller, asked_now},
    entries::Programs,
    facts::{FACTS, say},
    failed::Failed,
    going::Going,
    hyprland::Start,
    open::{may_begin, spare_game},
    shell::joined,
    windows::Desktop,
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Asked {
    url: String,
}

#[derive(Deserialize)]
pub struct Setting {
    caller: Option<Caller>,
    /// Until when it may be opened.
    #[serde(default)]
    pub until: Until,
}

#[derive(Debug, Serialize)]
pub struct Handed {
    text: String,
}

/// Gives the page to the browser, unless a fullscreen game is in sight: the browser's window could open
/// there.
pub fn open(
    asked: &Asked,
    setting: &Setting,
    entries: &[PathBuf],
    desktop: &Desktop,
    going: &Going,
) -> Result<Handed, Failed> {
    asked_now(setting.caller.as_ref(), &say("page", "action", &[]))?;
    may_open(&asked.url)?;
    let unreadable = |about| Failed::new(say(about, "unreadable", &[]));
    // The windows last, so that they are as fresh as can be when the page is given over.
    let programs = Programs::new(entries);
    programs.read();
    let showing = desktop.showing();
    let windows = desktop.placed().ok_or_else(|| unreadable("open"))?;
    let showing = showing.ok_or_else(|| unreadable("open"))?;
    if showing.is_empty() {
        return Err(unreadable("page"));
    }
    let outcome = say("page", "not_opened_there", &[]);
    for shown in &showing {
        spare_game(&windows, shown, &programs, &outcome, true)?;
    }
    let mut command = FACTS.page_launcher.clone();
    command.push(asked.url.clone());
    may_begin(going, "page")?;
    match desktop.start(&joined(&command)) {
        Start::Taken => Ok(Handed {
            text: say("page", "opened", &[]),
        }),
        Start::Unknown => Err(Failed::uncertain(say("page", "unanswered", &[]))),
        Start::Not => Err(Failed {
            note: say("open", "tell", &[]),
            ..Failed::new(say("page", "not_taken", &[]))
        }),
    }
}

/// The site of an address that may be opened in the user's browser, or why it may not be.
pub fn site_to_open(url: &str) -> Result<String, String> {
    may_open(url).map_err(|failed| failed.text)?;
    Ok(Site::of(url).map(|site| site.name).unwrap_or_default())
}

/// Refuses again what was refused before the user was asked: all but a plain web address whose site can
/// be named letter for letter. They are asked by that name, and a browser may read any other character as
/// another site. The launcher (systemd, behind
/// `uwsm-app`) would put a variable's value in the place of a `$`.
fn may_open(url: &str) -> Result<(), Failed> {
    let refuse = |why: &str| Err(Failed::refused(say("page", why, &[])));
    let is_plain = url.chars().all(|c| is_printable(c) && c != ' ');
    let Some(site) = Site::of(url).filter(|site| is_plain && !site.name.is_empty()) else {
        return refuse("not_web");
    };
    if url.contains('$') {
        return refuse("dollar");
    }
    let is_nameable = |byte: u8| matches!(byte, b'a'..=b'z' | b'0'..=b'9' | b'.' | b'-');
    if !site.name.bytes().all(is_nameable) {
        return refuse("unnameable");
    }
    if site.signs_in {
        return refuse("sign_in");
    }
    if site.name.len() > FACTS.limits.site {
        return refuse("long_site");
    }
    Ok(())
}

/// What `urllib.parse.urlsplit` tells of the site of an http or https address.
struct Site {
    name: String,
    signs_in: bool,
}

impl Site {
    /// Nothing for another kind of address, or one that cannot be read.
    fn of(url: &str) -> Option<Self> {
        let (scheme, rest) = url.split_once(':')?;
        if !["http", "https"].contains(&&*scheme.to_ascii_lowercase()) {
            return None;
        }
        let rest = rest.strip_prefix("//")?;
        let net = &rest[..rest.find(['/', '?', '#']).unwrap_or(rest.len())];
        if !is_whole(net) {
            return None;
        }
        let (user, host) = net
            .rsplit_once('@')
            .map_or((None, net), |(user, host)| (Some(user), host));
        let name = host.split_once('[').map_or_else(
            || host.split(':').next(),
            |(_, inside)| inside.split(']').next(),
        );
        Some(Self {
            name: name.unwrap_or_default().to_lowercase(),
            signs_in: user.is_some(),
        })
    }
}

/// Whether Python takes it: brackets hold an IPv6 address, and no character becomes a separator once
/// it is normalised.
fn is_whole(net: &str) -> bool {
    if net.contains(['[', ']']) {
        let host = net.rsplit_once('@').map_or(net, |(_, host)| host);
        let (address, port) = match host.split_once('[') {
            Some(("", inside)) => inside.split_once(']').unwrap_or((inside, "")),
            Some(_) => return false,
            None => (host.split(':').next().unwrap_or_default(), ""),
        };
        let is_port = port.is_empty() || port.starts_with(':');
        // Python also looks that both brackets are there, in any order.
        if !(net.contains('[') && net.contains(']') && is_port && is_bracketed(address)) {
            return false;
        }
    }
    let plain: String = net.chars().filter(|c| !"@:#?".contains(*c)).collect();
    let normal: String = plain.nfkc().collect();
    net.is_ascii() || normal == plain || !normal.contains(['/', '?', '#', '@', ':'])
}

/// What may stand in brackets: an IPv6 address, with its zone, or one of a later version.
fn is_bracketed(address: &str) -> bool {
    if let Some(later) = address.strip_prefix(['v', 'V']) {
        return later.split_once('.').is_some_and(|(version, rest)| {
            let is_version = version.bytes().all(|byte| byte.is_ascii_hexdigit());
            is_version && !version.is_empty() && !rest.is_empty()
        });
    }
    let (address, zone) = address.split_once('%').unwrap_or((address, "none"));
    !zone.is_empty() && !zone.contains('%') && address.parse::<Ipv6Addr>().is_ok()
}
