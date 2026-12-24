//! The page at Spotify where a user lets Jarvis in, for every sign-in: of an account and of this PC.

use std::io;

use base64::{Engine as _, prelude::BASE64_URL_SAFE_NO_PAD};
use jarvis_tools_web::text;
use sha2::{Digest as _, Sha256};

use crate::facts::FACTS;

/// One sign-in, from the page to the code it comes back with.
pub struct Consent {
    /// The address to open. It holds neither the verifier nor anything else that is worth a login.
    pub page: String,
    /// What the way back must say, in 43 letters, digits, dashes and underscores. Nobody can guess it.
    pub state: String,
    /// What the code is worth nothing without. Only this program knows it.
    pub verifier: String,
}

impl Consent {
    /// Spotify sends the browser back to `callback`, which the app `client_id` must list.
    /// `changes_playlists` asks to be allowed that as well.
    ///
    /// # Errors
    ///
    /// The system has no random numbers.
    pub fn new(client_id: &str, callback: &str, changes_playlists: bool) -> io::Result<Self> {
        let (state, verifier) = (secret::<32>()?, secret::<64>()?);
        let more: &[String] = match changes_playlists {
            true => &FACTS.playlist_scopes,
            false => &[],
        };
        let scopes: Vec<_> = FACTS
            .scopes
            .iter()
            .chain(more)
            .map(String::as_str)
            .collect();
        let query = text::query(&[
            ("client_id", client_id.to_owned()),
            ("response_type", "code".to_owned()),
            ("redirect_uri", callback.to_owned()),
            ("code_challenge_method", "S256".to_owned()),
            ("code_challenge", challenge(&verifier)),
            ("state", state.clone()),
            ("scope", scopes.join(" ")),
            // Whoever opens this sees what they agree to, also when they did so before.
            ("show_dialog", "true".to_owned()),
        ]);
        Ok(Self {
            page: format!("{}?{query}", FACTS.authorize),
            state,
            verifier,
        })
    }
}

/// What Spotify is told of a verifier beforehand.
fn challenge(verifier: &str) -> String {
    BASE64_URL_SAFE_NO_PAD.encode(Sha256::digest(verifier))
}

/// `N` bytes nobody can guess, as text for an address.
fn secret<const N: usize>() -> io::Result<String> {
    let mut bytes = [0; N];
    getrandom::fill(&mut bytes).map_err(io::Error::other)?;
    Ok(BASE64_URL_SAFE_NO_PAD.encode(bytes))
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::collections::HashMap;

    use url::Url;

    use super::*;

    #[test]
    fn the_challenge_is_the_one_of_the_standard() {
        // RFC 7636, appendix B.
        assert_eq!(
            challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
            "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        );
    }

    #[test]
    fn the_page_asks_for_what_a_login_needs_and_keeps_the_verifier_back() {
        let callback = "http://127.0.0.1:8765/callback";
        for changes in [false, true] {
            let consent = Consent::new("an id&more=1", callback, changes).unwrap();
            let page = Url::parse(&consent.page).unwrap();
            let asked: HashMap<_, _> = page.query_pairs().into_owned().collect();
            let mut scopes = FACTS.scopes.clone();
            if changes {
                scopes.extend(FACTS.playlist_scopes.clone());
            }

            assert!(
                consent
                    .page
                    .starts_with("https://accounts.spotify.com/authorize?")
            );
            assert_eq!(asked.len(), 8);
            assert_eq!(asked["show_dialog"], "true");
            assert_eq!(asked["client_id"], "an id&more=1");
            assert_eq!(asked["response_type"], "code");
            assert_eq!(asked["redirect_uri"], callback);
            assert_eq!(asked["code_challenge_method"], "S256");
            assert_eq!(asked["code_challenge"], challenge(&consent.verifier));
            assert_eq!(asked["state"], consent.state);
            assert_eq!(asked["scope"], scopes.join(" "));
            assert!(!consent.page.contains(&consent.verifier));
            assert_eq!((consent.state.len(), consent.verifier.len()), (43, 86));
        }
    }

    #[test]
    fn no_two_sign_ins_are_alike() {
        let [one, other] = [(), ()].map(|()| Consent::new("id", "back", false).unwrap());
        assert!(one.state != other.state && one.verifier != other.verifier);
    }
}
