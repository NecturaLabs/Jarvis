//! `switch_profile` (`profileops.py`): the user's way between their own profile and the one for trying
//! things out. The toolbox holds it to the user's own words. This program goes on in its own profile,
//! and answers no request any more once another was chosen.

use std::time::Duration;

use jarvis_services::{profiles, sentence};
use serde_json::json;

use super::links::text;
use crate::tool::{Answer, Asked, Done, Facts, Failed, Group, How, Nobody};

const NAME: &str = "switch_profile";
/// The toolbox keeps nothing between two of these calls.
const SESSION: &str = "switching";
const WITHIN: Duration = Duration::from_secs(10);

pub struct Profile;

fn failed() -> Failed {
    Failed::new(How::Failed, sentence("profile_failed", &[]))
}

impl Group for Profile {
    fn has(&self, tool: &str) -> bool {
        tool == NAME
    }

    /// Serious only on the way to the user's own profile: the other takes power away and adds none.
    fn facts(&self, asked: &Asked<'_>) -> Result<Facts, Failed> {
        let is_serious = text(asked.args, "profile") == profiles::LIVE;
        let why = is_serious.then(|| sentence("profile_serious", &[]));
        Ok(Facts {
            serious: why.unwrap_or_default(),
            ..Facts::default()
        })
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let (place, to) = (&asked.desk.place, text(asked.args, "profile"));
        let setting = json!({
            "python": place.python,
            "search": place.search.to_string_lossy(),
            "sandbox": place.sandbox,
            "request": *asked.moment.request,
        });
        let was = profiles::chosen(place);
        let args = json!(asked.args);
        let told = asked.desk.ask(NAME, args, setting, WITHIN, SESSION, Nobody);
        let said = match told {
            Answer::Said(said) => said,
            // The profile that is chosen now holds.
            Answer::Unknown if profiles::chosen(place) == to => {
                let about = [("to", to.to_owned())];
                if was == to {
                    return Ok(Done::of(sentence("profile_same", &about)));
                }
                return Ok(Done {
                    spoken: sentence("profile_spoken", &about),
                    ..Done::of(sentence("profile_switched", &about))
                });
            }
            Answer::Unknown | Answer::NotTaken => return Err(failed()),
        };
        if let Some(why) = said["failed"]["text"].as_str() {
            let is_refused = said["failed"]["kind"] == "refused";
            let how = if is_refused {
                How::Refused
            } else {
                How::Failed
            };
            return Err(Failed::new(how, why));
        }
        let done = &said["done"];
        let (Some(text), Some(spoken)) = (done["text"].as_str(), done["spoken"].as_str()) else {
            return Err(failed());
        };
        Ok(Done {
            spoken: spoken.into(),
            ..Done::of(text)
        })
    }
}
