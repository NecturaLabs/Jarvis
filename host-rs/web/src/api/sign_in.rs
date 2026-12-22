//! Signing in and out: a browser with Google or Discord, a computer with a code.

use form_urlencoded::Serializer;
use http::StatusCode;
use jarvis_program::log::Outcome;
use serde_json::{Value, json};

use super::{
    AfterChange as _, Answer, Api, Asked, Halt, SESSION_COOKIE, SIGN_IN_FIRST, Said,
    gateway::Standing,
};
use crate::{
    link::Provider,
    query::Query,
    store::{
        access::{COOKIE_SECONDS, FLOW_SECONDS, Identity},
        base64url,
        devices::{self, ACCESS_SECONDS, CODE_SECONDS, Grant, POLL_SECONDS},
        hashed, random, sha256, token,
    },
    told::SignIn,
    words::TEXTS,
};

/// What marks a sign-in only to see something shared, which the Python server finishes.
const VIEWER: &str = "viewer:";
const LONGEST_CODE: usize = 2048;
pub(super) const MOST_FIELDS: usize = 8;
const GONE: &str = "Page not found.";

pub(super) fn redirect(to: String, cookies: Vec<(&'static str, String)>) -> Said {
    let mut extra = vec![("Location", to)];
    extra.extend(cookies);
    Said::empty(StatusCode::SEE_OTHER, extra)
}

/// The only value of a field in a query of `most` fields.
pub(super) fn only(query: &str, name: &str, most: usize) -> Option<String> {
    let fields = Query::read(query, most)?;
    fields.only(name).map(str::to_owned)
}

/// Whether a code of a provider is as long as one may be.
pub(super) fn is_code(code: &str) -> bool {
    code.chars().count() <= LONGEST_CODE
}

impl Api {
    /// The provider's page to send a browser to, and the cookie that binds the way back to it.
    /// `session` is the one to add the provider to, or "".
    fn begin(
        &self,
        asked: &Asked<'_>,
        provider: &Provider,
        session: &str,
    ) -> anyhow::Result<(String, (&'static str, String))> {
        let (state, verifier) = (token()?, base64url(&random::<48>()?));
        let back = format!("{}{}", asked.call.origin, provider.callback);
        let key = flow_key(provider, &back, &state);
        self.access.begin(&key, &format!("{verifier}:{session}"))?;
        let mut query = Serializer::new(String::new());
        query
            .append_pair("client_id", &provider.client_id)
            .append_pair("response_type", "code")
            .append_pair("redirect_uri", &back)
            .append_pair("scope", &provider.scope)
            .append_pair("state", &state)
            .append_pair("code_challenge", &base64url(&sha256(verifier.as_bytes())))
            .append_pair("code_challenge_method", "S256");
        if provider.scope.starts_with("openid") {
            query
                .append_pair("nonce", &hashed(&format!("nonce:{verifier}")))
                .append_pair("prompt", "select_account");
        }
        let to = format!("{}?{}", provider.authorization_url, query.finish());
        Ok((to, asked.set_cookie(&provider.cookie, &state, FLOW_SECONDS)))
    }

    pub(super) fn start(&self, asked: &Asked<'_>, provider: Option<&Provider>) -> Answer {
        let Some(provider) = provider else {
            return Ok(Said::error(StatusCode::NOT_FOUND, GONE));
        };
        let (to, cookie) = self.begin(asked, provider, "")?;
        Ok(redirect(to, vec![cookie]))
    }

    pub(super) fn link(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let name = asked.words("provider").unwrap_or_default();
        let provider = self.provider(name).filter(|_| user.provider() != name);
        let Some(provider) = provider else {
            let words = TEXTS.at("link_other").words();
            return Ok(Said::error(StatusCode::BAD_REQUEST, words));
        };
        let (to, cookie) = self.begin(asked, provider, &asked.session())?;
        let mut said = Said::json(StatusCode::OK, &json!({"url": to}));
        said.extra.push(cookie);
        Ok(said)
    }

    /// The way back from a provider.
    pub(super) fn finish(&self, asked: &Asked<'_>, provider: Option<&Provider>) -> Answer {
        let Some(provider) = provider else {
            return Ok(Said::error(StatusCode::NOT_FOUND, GONE));
        };
        let expired = asked.set_cookie(&provider.cookie, "", 0);
        let ended = |mut said: Said, outcome, linking| {
            let cookie = provider.cookie.as_str();
            said.sign_in = Some(SignIn {
                provider: cookie.strip_prefix("jarvis-").unwrap_or(cookie).to_owned(),
                outcome,
                linking,
            });
            said
        };
        let page = |path: &str| format!("{}{path}", self.page);
        let signed_in = self.identity(asked)?.is_some();
        let failed = || {
            let path = if signed_in {
                "/?link=failed"
            } else {
                "/?access=retry"
            };
            ended(
                redirect(page(path), vec![expired.clone()]),
                Outcome::Failed,
                false,
            )
        };
        let query = &asked.call.query;
        let (Some(code), Some(state)) = (
            only(query, "code", MOST_FIELDS),
            only(query, "state", MOST_FIELDS),
        ) else {
            return Ok(failed());
        };
        // `cookie` gives nothing but a token, so the state is one too.
        if !is_code(&code) || state != asked.cookie(&provider.cookie) {
            return Ok(failed());
        }
        let back = format!("{}{}", asked.call.origin, provider.callback);
        let key = flow_key(provider, &back, &state);
        let Some(waiting) = self.access.peek(&key)? else {
            return Ok(failed());
        };
        let is_viewer = |marker: &str| marker.starts_with(VIEWER);
        if !provider.exchange || waiting.split_once(':').is_some_and(|(_, m)| is_viewer(m)) {
            return Err(Halt::HandOn);
        }
        let Some(exchange) = self.access.take(&key)? else {
            return Ok(failed());
        };
        let (verifier, marker) = exchange.split_once(':').unwrap_or((&exchange, ""));
        let session = if signed_in {
            asked.session()
        } else {
            String::new()
        };
        if !marker.is_empty() && marker != session {
            return Ok(failed());
        }
        let Some(user) =
            self.exchange
                .identify(provider, &back, &code, verifier, &self.access.patterns)
        else {
            return Ok(failed());
        };
        if !marker.is_empty() {
            let linked = self.access.link(&session, &user).after_change()?;
            let (result, outcome) = if linked {
                ("connected", Outcome::Ok)
            } else {
                ("failed", Outcome::Refused)
            };
            let said = redirect(page(&format!("/?link={result}")), vec![expired]);
            return Ok(ended(said, outcome, true));
        }
        let Some(token) = self.access.grant(&user).after_change()? else {
            let said = redirect(page("/?access=denied"), vec![expired]);
            return Ok(ended(said, Outcome::Refused, false));
        };
        let before = asked.session();
        if !before.is_empty() {
            self.access.close(&before).after_change()?;
        }
        let session = asked.set_cookie(SESSION_COOKIE, &token, COOKIE_SECONDS);
        let said = redirect(page("/"), vec![expired, session]);
        Ok(ended(said, Outcome::Ok, false))
    }

    pub(super) fn sign_out(&self, asked: &Asked<'_>) -> Answer {
        let session = asked.session();
        if let Some(user) = self.identity(asked)? {
            self.end_session(&user.profile, &session)?;
        } else if !session.is_empty() {
            self.access.close(&session)?;
        }
        let cleared = asked.set_cookie(SESSION_COOKIE, "", 0);
        Ok(Said::empty(StatusCode::NO_CONTENT, vec![cleared]))
    }

    pub(super) fn consent(&self, asked: &Asked<'_>) -> Answer {
        let Some(user) = self.identity(asked)? else {
            return Ok(Said::error(StatusCode::UNAUTHORIZED, SIGN_IN_FIRST));
        };
        if asked.words("version") != Some(&self.consent.version) {
            let words = TEXTS.at("terms_changed").words();
            return Ok(Said::error(StatusCode::CONFLICT, words));
        }
        self.consent.accept(&user.profile)?;
        Ok(Said::json(StatusCode::OK, &json!({})))
    }

    pub(super) fn device_start(&self, asked: &Asked<'_>) -> Answer {
        let words = |name| asked.words(name).unwrap_or_default();
        let of = ["name", "system", "version"].map(words);
        if !of.iter().all(|words| devices::plain(words)) {
            return Err(Halt::HandOn);
        }
        let Ok((device, code)) = self.devices.start(of)? else {
            let words = TEXTS.at("device_busy").words();
            return Ok(refused(StatusCode::TOO_MANY_REQUESTS, "slow_down", words));
        };
        let site = if self.page.is_empty() {
            &asked.call.origin
        } else {
            &self.page
        };
        let link = format!("{site}/device");
        Ok(Said::json(
            StatusCode::OK,
            &json!({
                "device_code": device,
                "user_code": code,
                "verification_uri": link,
                "verification_uri_complete": format!("{link}?code={code}"),
                "expires_in": CODE_SECONDS,
                "interval": POLL_SECONDS,
            }),
        ))
    }

    pub(super) fn device_token(&self, asked: &Asked<'_>) -> Answer {
        match asked.words("grant_type") {
            Some("refresh_token") => {
                let token = asked.words("refresh_token").unwrap_or_default();
                self.refresh(asked, token)
            }
            Some("urn:ietf:params:oauth:grant-type:device_code") => {
                let device = asked.words("device_code").unwrap_or_default();
                Ok(granted(self.devices.poll(device)?))
            }
            _ => Ok(granted(Err("unsupported_grant_type"))),
        }
    }

    fn refresh(&self, asked: &Asked<'_>, token: &str) -> Answer {
        if let Some((computer, profile)) = self.devices.holder(token)? {
            asked.account.get_or_init(|| profile.clone());
            let words = match self.standing(&profile)? {
                Standing::Revoked => {
                    self.devices.end(&computer)?;
                    let words = TEXTS.at("revoked").words();
                    return Ok(refused(StatusCode::BAD_REQUEST, "invalid_grant", words));
                }
                Standing::Terms => TEXTS.at("terms").words(),
                Standing::Maintenance => super::MAINTENANCE,
                Standing::Paused => TEXTS.at("paused").words(),
                Standing::Ok => "",
            };
            if !words.is_empty() {
                return Ok(refused(StatusCode::FORBIDDEN, "access_denied", words));
            }
        }
        Ok(granted(self.devices.refresh(token)?))
    }

    pub(super) fn device_sign_out(&self, asked: &Asked<'_>) -> Answer {
        let token = match asked.call.bearer.as_str() {
            "" => asked.words("refresh_token").unwrap_or_default(),
            bearer => bearer,
        };
        self.devices.sign_out(token)?;
        Ok(Said::json(StatusCode::OK, &json!({})))
    }
}

fn flow_key(provider: &Provider, back: &str, state: &str) -> String {
    format!("{}:{back}:{}:{state}", provider.cookie, provider.client_id)
}

fn refused(status: StatusCode, error: &str, words: &str) -> Said {
    Said::json(status, &json!({"error": error, "error_description": words}))
}

fn granted(grant: Grant) -> Said {
    let (status, body): (_, Value) = match grant {
        Ok(tokens) => (
            StatusCode::OK,
            json!({
                "access_token": tokens.access,
                "refresh_token": tokens.refresh,
                "token_type": "Bearer",
                "expires_in": ACCESS_SECONDS,
                "device": tokens.device,
            }),
        ),
        Err(error) => (StatusCode::BAD_REQUEST, json!({"error": error})),
    };
    Said::json(status, &body)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_field_said_twice_or_among_too_many_is_none() {
        assert_eq!(only("a=b%20c+d&x=1", "a", MOST_FIELDS).unwrap(), "b c d");
        assert_eq!(only("a=&a=b", "a", MOST_FIELDS).unwrap(), "b");
        for query in ["", "a", "a=", "a=1&a=2", "b=1", "a=1&b&c&d&e&f&g&h&i"] {
            assert_eq!(only(query, "a", MOST_FIELDS), None, "{query}");
        }
    }
}
