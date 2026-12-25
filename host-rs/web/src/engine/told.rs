//! What the reply of a request says beside the model's own words.

use jarvis_contracts::{Json, TEXTS};

use crate::shown::Shown;

const SAYS: Json = TEXTS.at("receipt");
/// The last thing a request did may be done or not: only the user can look.
const UNCERTAIN: &str = SAYS.at("known").at("uncertain").words();
const NOTHING_MORE: &str = SAYS.at("nothing_more").words();

/// The reply without what the model repeats of the notes that older replies began with. `is_unsure`
/// says that nobody knows how the last action ended, which is told under it.
pub fn told(shown: &Shown, reply: &str, is_unsure: bool) -> anyhow::Result<String> {
    let mut clean = shown.without_echoes(reply)?;
    if is_unsure && !clean.contains(UNCERTAIN) {
        let gap = if clean.is_empty() { "" } else { "\n\n" };
        clean = format!("{clean}{gap}{UNCERTAIN}");
    }
    Ok(if clean.is_empty() && clean != reply {
        NOTHING_MORE.to_owned()
    } else {
        clean
    })
}

#[cfg(test)]
mod tests {
    use serde_json::Value;

    use super::*;

    #[test]
    fn a_reply_has_no_note_of_the_server_but_that_nobody_knows() -> anyhow::Result<()> {
        let folder = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/cases");
        let cases = std::fs::read(format!("{folder}/shown.json"))?;
        let mut cases: Value = serde_json::from_slice(&cases)?;
        let shown = Shown::new(serde_json::from_value(cases["told"].take())?)?;
        let echo = "**Verification** Changes saved. Behavior remains unverified.";
        for (reply, is_unsure, says) in [
            ("Done.", false, "Done.".to_owned()),
            ("", false, String::new()),
            (&*format!("{echo}\n\nDone."), false, "Done.".to_owned()),
            (echo, false, NOTHING_MORE.to_owned()),
            ("Done.", true, format!("Done.\n\n{UNCERTAIN}")),
            ("", true, UNCERTAIN.to_owned()),
            (echo, true, UNCERTAIN.to_owned()),
            (UNCERTAIN, true, UNCERTAIN.to_owned()),
        ] {
            assert_eq!(told(&shown, reply, is_unsure)?, says, "{reply:?}");
        }
        Ok(())
    }
}
