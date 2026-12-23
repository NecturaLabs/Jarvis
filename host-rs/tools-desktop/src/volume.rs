//! `pc_volume`: the PC's own output, through PipeWire's `wpctl`.

use std::sync::LazyLock;

use regex::Regex;
use serde::{Deserialize, Serialize};

use crate::{
    control::{ask, run},
    facts::say,
    failed::Failed,
    going::Going,
    open::may_begin,
    run::Environment,
};

/// `wpctl`'s name for the default output, whichever device it is.
const SINK: &str = "@DEFAULT_AUDIO_SINK@";
/// Never set louder than this: `wpctl` allows more, which distorts.
const FULL: i64 = 100;
static VOLUME: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"Volume:\s*([0-9]+(?:\.[0-9]+)?)(\s*\[MUTED\])?").expect("a fixed expression")
});

/// One way to change it, or none for a reading.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Asked {
    percent: Option<i64>,
    mute: Option<bool>,
    /// Where a step leads to, as `check` gave it.
    target: Option<i64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Step {
    delta: i64,
}

/// What a step starts from and leads to.
#[derive(Debug, Serialize)]
pub struct Bound {
    current: i64,
    target: i64,
}

/// What came of it, which is said as it is written.
#[derive(Debug, Serialize)]
pub struct Said {
    text: String,
    spoken: String,
    acted: bool,
}

pub struct Volume<'a> {
    pub environment: &'a Environment,
    pub going: &'a Going<'a>,
}

impl Volume<'_> {
    /// Where a step leads to. One that turns it up keeps what another program set above full.
    pub fn check(&self, step: &Step) -> Result<Bound, Failed> {
        let (current, _) = self.now()?;
        let target = current.saturating_add(step.delta);
        let target = target.min(current.max(FULL)).max(0);
        Ok(Bound { current, target })
    }

    pub fn call(&self, asked: &Asked) -> Result<Said, Failed> {
        let target = match (asked.percent, asked.mute, asked.target) {
            (None, None, None) => {
                let (now, muted) = self.now()?;
                let what = if muted { "is_muted" } else { "is" };
                let text = say("volume", what, &[("percent", &now.to_string())]);
                return Ok(Said {
                    spoken: text.clone(),
                    text,
                    acted: false,
                });
            }
            (None, Some(mute), None) => return self.mute(mute),
            (Some(percent), None, None) => percent.clamp(0, FULL),
            (None, None, Some(target)) => target.max(0),
            _ => return Err(Failed::new(say("volume", "one_way", &[]))),
        };
        self.set(
            "set-volume",
            &format!("{}.{:02}", target / 100, target % 100),
        )?;
        // A level does not lift a mute. One that cannot be read counts as none: the level was set.
        let muted = self.now().is_ok_and(|(_, muted)| muted);
        let what = if muted { "set_muted" } else { "set" };
        let text = say("volume", what, &[("percent", &target.to_string())]);
        Ok(Said {
            spoken: text.clone(),
            text,
            acted: true,
        })
    }

    fn mute(&self, mute: bool) -> Result<Said, Failed> {
        self.set("set-mute", if mute { "1" } else { "0" })?;
        let what = if mute { "muted" } else { "unmuted" };
        Ok(Said {
            text: say("volume", what, &[]),
            spoken: say("volume", &format!("{what}_spoken"), &[]),
            acted: true,
        })
    }

    fn now(&self) -> Result<(i64, bool), Failed> {
        let said = self.wpctl(&["get-volume", SINK], false)?;
        let unread = || Failed::new(say("volume", "unread", &[]));
        let found = VOLUME.captures(&said).ok_or_else(unread)?;
        let level: f64 = found[1].parse().map_err(|_| unread())?;
        #[expect(clippy::cast_possible_truncation, reason = "a level is near 1")]
        let percent = (level * 100.0).round_ties_even() as i64;
        Ok((percent, found.get(2).is_some()))
    }

    fn set(&self, how: &str, to: &str) -> Result<(), Failed> {
        may_begin(self.going, "volume")?;
        self.wpctl(&[how, SINK, to], true).map(drop)
    }

    fn wpctl(&self, args: &[&str], is_command: bool) -> Result<String, Failed> {
        let said = if is_command {
            run("wpctl", args, self.environment)
        } else {
            ask("wpctl", args, self.environment, self.going)
        };
        said.map_err(|trouble| trouble.failed("volume", is_command))
    }
}
