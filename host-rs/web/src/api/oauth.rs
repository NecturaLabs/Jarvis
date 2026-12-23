//! Asking Google or Discord who a person is, once their browser came back with a code.

use std::{path::Path, sync::Arc, time::Duration};

use anyhow::{Context as _, ensure};
use base64::{
    Engine as _,
    prelude::{BASE64_STANDARD, BASE64_URL_SAFE_NO_PAD},
};
use bytes::Bytes;
use form_urlencoded::Serializer;
use http::{Method, Request, Uri, header};
use http_body_util::{BodyExt as _, Full, Limited};
use hyper::client::conn::http1;
use hyper_util::rt::TokioIo;
use rustls::{
    ClientConfig, RootCertStore,
    pki_types::{CertificateDer, ServerName, pem::PemObject as _},
};
use serde_json::Value;
use tokio::{
    io::{AsyncRead, AsyncWrite},
    net::TcpStream,
    runtime::Handle,
    time::timeout,
};
use tokio_rustls::TlsConnector;

use crate::{
    link::Provider,
    store::{access::Verified, hashed, now},
    words::{Patterns, split},
};

const PATIENCE: Duration = Duration::from_secs(8);
const LARGEST_ANSWER: usize = 256 * 1024;
const LONGEST_NAME: usize = 80;
const LOOPBACK: &str = "127.0.0.1";

/// How Google names itself, and where its pictures are.
pub struct Google {
    pub issuers: Vec<String>,
    pub pictures: String,
}

pub struct Exchange {
    tls: TlsConnector,
    user_agent: String,
    google: Google,
    discord_pictures: String,
}

/// The certificate authorities in a file.
pub fn authorities(file: &Path) -> anyhow::Result<RootCertStore> {
    let mut roots = RootCertStore::empty();
    let read = CertificateDer::pem_file_iter(file);
    for certificate in read.context("no certificate authorities")? {
        roots.add(certificate?)?;
    }
    Ok(roots)
}

impl Exchange {
    pub fn new(
        roots: RootCertStore,
        user_agent: String,
        google: Google,
        discord_pictures: String,
    ) -> anyhow::Result<Self> {
        let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
        let tls = ClientConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()?
            .with_root_certificates(roots)
            .with_no_client_auth();
        Ok(Self {
            tls: Arc::new(tls).into(),
            user_agent,
            google,
            discord_pictures,
        })
    }

    /// Trades a code for who it belongs to, or `None` when the provider does not say it plainly.
    pub fn identify(
        &self,
        provider: &Provider,
        back: &str,
        code: &str,
        verifier: &str,
        patterns: &Patterns,
    ) -> Option<Verified> {
        Handle::current().block_on(async {
            let google = provider.user_url.is_empty();
            let mut form = Serializer::new(String::new());
            if google {
                form.append_pair("client_id", &provider.client_id)
                    .append_pair("client_secret", &provider.client_secret);
            }
            form.append_pair("grant_type", "authorization_code")
                .append_pair("code", code)
                .append_pair("code_verifier", verifier)
                .append_pair("redirect_uri", back);
            let secret = format!("{}:{}", provider.client_id, provider.client_secret);
            let basic = format!("Basic {}", BASE64_STANDARD.encode(secret));
            let basic = (!google).then_some(basic);
            let form = Some(form.finish());
            let answer = self.ask(&provider.exchange_url, basic, form).await.ok()?;
            if google {
                // Its token came straight from Google over TLS, so its signature adds nothing. A
                // token that a browser brings must never get here.
                let claims = claims(answer.get("id_token")?.as_str()?)?;
                let nonce = hashed(&format!("nonce:{verifier}"));
                return self
                    .google
                    .user(&claims, &provider.client_id, &nonce, now(), patterns);
            }
            let access = answer.get("access_token")?.as_str()?;
            let is_plain = |byte: u8| byte.is_ascii_alphanumeric() || b"_.~-".contains(&byte);
            if !(1..=1024).contains(&access.len()) || !access.bytes().all(is_plain) {
                return None;
            }
            let bearer = Some(format!("Bearer {access}"));
            let user = self.ask(&provider.user_url, bearer, None).await.ok()?;
            discord_user(&user, &self.discord_pictures, patterns)
        })
    }

    /// Sends a form, or asks without one, and reads the JSON of a good answer. It follows nothing
    /// and reads no proxy setting.
    async fn ask(
        &self,
        url: &str,
        authorization: Option<String>,
        form: Option<String>,
    ) -> anyhow::Result<Value> {
        let url: Uri = url.parse()?;
        let host = url.host().context("no host")?.to_owned();
        let mut request = Request::builder()
            .uri(url.path())
            .header(header::HOST, url.authority().context("no host")?.as_str())
            .header(header::ACCEPT, "*/*")
            .header(header::USER_AGENT, &self.user_agent)
            .header(header::CONNECTION, "close");
        if let Some(authorization) = authorization {
            request = request.header(header::AUTHORIZATION, authorization);
        }
        if form.is_some() {
            request = request
                .method(Method::POST)
                .header(header::CONTENT_TYPE, "application/x-www-form-urlencoded");
        }
        let request = request.body(Full::from(form.unwrap_or_default()))?;
        let secure = url.scheme_str() == Some("https");
        ensure!(secure || host == LOOPBACK, "not over TLS");
        let port = url.port_u16().unwrap_or(if secure { 443 } else { 80 });
        let connected = TcpStream::connect((host.as_str(), port));
        let stream = timeout(PATIENCE, connected).await??;
        if secure {
            let connected = self.tls.connect(ServerName::try_from(host)?, stream);
            send(timeout(PATIENCE, connected).await??, request).await
        } else {
            send(stream, request).await
        }
    }
}

async fn send<S>(stream: S, request: Request<Full<Bytes>>) -> anyhow::Result<Value>
where
    S: AsyncRead + AsyncWrite + Send + Unpin + 'static,
{
    let (mut sender, connection) = http1::handshake(TokioIo::new(stream)).await?;
    let asked = async {
        let answer = sender.send_request(request).await?;
        ensure!(answer.status().is_success(), "refused");
        let body = Limited::new(answer.into_body(), LARGEST_ANSWER);
        let body = body.collect().await.map_err(anyhow::Error::from_boxed)?;
        Ok(serde_json::from_slice(&body.to_bytes())?)
    };
    let both = async {
        tokio::pin!(connection);
        tokio::pin!(asked);
        tokio::select! {
            biased;
            answer = &mut asked => answer,
            // The answer may still be on its way out of the connection.
            _ = &mut connection => asked.await,
        }
    };
    timeout(PATIENCE, both).await?
}

/// What a signed token says, without its signature checked.
fn claims(token: &str) -> Option<Value> {
    let parts: Vec<_> = token.split('.').collect();
    let [head, body, signature] = parts[..] else {
        return None;
    };
    let fits = |part: &str, longest| {
        let is_plain = |byte: u8| byte.is_ascii_alphanumeric() || b"_-".contains(&byte);
        (1..=longest).contains(&part.len()) && part.bytes().all(is_plain)
    };
    if !fits(head, 1024) || !fits(body, 8192) || !fits(signature, 1024) {
        return None;
    }
    let claims = BASE64_URL_SAFE_NO_PAD.decode(body).ok()?;
    serde_json::from_slice(&claims).ok()
}

impl Google {
    fn user(
        &self,
        claims: &Value,
        client: &str,
        nonce: &str,
        now: i64,
        patterns: &Patterns,
    ) -> Option<Verified> {
        let words = |name: &str| claims.get(name).and_then(Value::as_str);
        let issuer = words("iss")?;
        let is_ours = self.issuers.iter().any(|known| known == issuer)
            && words("aud") == Some(client)
            && claims.get("azp").is_none_or(|azp| azp == client)
            && words("nonce") == Some(nonce)
            && claims.get("exp")?.as_i64()? > now
            && claims.get("email_verified") == Some(&Value::Bool(true));
        let subject = words("sub")?;
        let is_plain =
            (1..=255).contains(&subject.len()) && subject.bytes().all(|b| b.is_ascii_graphic());
        if !is_ours || !is_plain {
            return None;
        }
        let email = patterns.email(words("email")?)?;
        // Google answers for its own addresses and those of the organisations it hosts, not for one
        // that only an account was made with.
        let hosted = words("hd").is_some_and(|domain| !domain.is_empty());
        if !email.ends_with("@gmail.com") && !hosted {
            return None;
        }
        Some(Verified {
            principal: format!("google:{}", hashed(&format!("google:{subject}"))),
            name: name(words("name"), "Google tester"),
            avatar: words("picture")
                .filter(|picture| self.is_picture(picture))
                .unwrap_or_default()
                .to_owned(),
            email,
        })
    }

    fn is_picture(&self, picture: &str) -> bool {
        let id = picture
            .strip_prefix(self.pictures.as_str())
            .and_then(|rest| rest.strip_prefix("/a"))
            .map(|rest| rest.strip_prefix('-').unwrap_or(rest))
            .and_then(|rest| rest.strip_prefix('/'));
        id.is_some_and(|id| {
            let is_plain = |byte: u8| byte.is_ascii_alphanumeric() || b"_=-".contains(&byte);
            (1..=512).contains(&id.len()) && id.bytes().all(is_plain)
        })
    }
}

fn discord_user(user: &Value, pictures: &str, patterns: &Patterns) -> Option<Verified> {
    let words = |name: &str| user.get(name).and_then(Value::as_str);
    let id = words("id").filter(|id| patterns.is_discord(id))?;
    let is_bot = user.get("bot").is_some_and(is_truthy);
    if is_bot || user.get("verified") != Some(&Value::Bool(true)) {
        return None;
    }
    let email = patterns.email(words("email")?)?;
    let given = user.get("global_name").filter(|name| is_truthy(name));
    let given = given.or_else(|| user.get("username"));
    let avatar = words("avatar").filter(|avatar| {
        let hash = avatar.strip_prefix("a_").unwrap_or(avatar);
        hash.len() == 32 && hash.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    });
    let avatar = match avatar {
        Some(avatar) => {
            format!("{pictures}/avatars/{id}/{avatar}.webp?size=64")
        }
        None => {
            // Accounts from before 2023 have a four-digit number, which chose their picture.
            let number = words("discriminator")
                .filter(|number| number.len() == 4 && number.bytes().all(|b| b.is_ascii_digit()));
            let picture = match number {
                Some(number) => number.parse::<u128>().ok()? % 5,
                None => (id.parse::<u128>().ok()? >> 22) % 6,
            };
            format!("{pictures}/embed/avatars/{picture}.png")
        }
    };
    Some(Verified {
        principal: id.to_owned(),
        name: name(given.and_then(Value::as_str), "Discord tester"),
        avatar,
        email,
    })
}

/// A name on one line and not too long, or `other` when there is none.
fn name(given: Option<&str>, other: &str) -> String {
    let words: Vec<_> = split(given.unwrap_or_default()).collect();
    let name: String = words.join(" ").chars().take(LONGEST_NAME).collect();
    if name.is_empty() {
        other.to_owned()
    } else {
        name
    }
}

/// As Python's `bool` has it.
fn is_truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(yes) => *yes,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(words) => !words.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(items) => !items.is_empty(),
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn a_google_token_counts_only_when_every_part_of_it_is_right() {
        let google = Google {
            issuers: vec!["https://google.test".to_owned(), "google.test".to_owned()],
            pictures: "https://pictures.test".to_owned(),
        };
        let good = json!({
            "iss": "google.test", "aud": "me", "azp": "me", "nonce": "n", "exp": 11,
            "sub": "1", "email": (["A", "Gmail.com"].join("@")), "email_verified": true, "name": " A \n B ",
            "picture": "https://pictures.test/a-/x_=-",
        });
        let read =
            |claims: &Value| google.user(claims, "me", "n", 10, &Patterns::of_contract().unwrap());
        let user = read(&good).unwrap();
        assert_eq!(
            (user.email.as_str(), user.name.as_str()),
            (["a", "gmail.com"].join("@").as_str(), "A B")
        );
        assert_eq!(user.avatar, good["picture"]);
        for (name, value) in [
            ("iss", json!("https://google.test.evil.test")),
            ("aud", json!("other")),
            ("aud", json!(["me"])),
            ("azp", json!("other")),
            ("azp", Value::Null),
            ("nonce", json!("")),
            ("exp", json!(10)),
            ("exp", json!(11.5)),
            ("exp", json!("11")),
            ("sub", json!("a b")),
            ("sub", json!("")),
            ("email", json!("a@b.test")),
            ("email", Value::Null),
            ("email_verified", json!("true")),
            ("email_verified", json!(1)),
        ] {
            let mut bad = good.clone();
            bad[name] = value;
            assert_eq!(read(&bad), None, "{name}");
        }
        let mut hosted = good.clone();
        hosted["email"] = "a@b.test".into();
        hosted["hd"] = "b.test".into();
        hosted["picture"] = "https://pictures.test.evil.test/a/x".into();
        hosted["name"] = "".into();
        let user = read(&hosted).unwrap();
        assert_eq!(
            (user.avatar.as_str(), user.name.as_str()),
            ("", "Google tester")
        );
        for token in ["", "a.b", "a..c", "a.!.c", "a.e30.c.d", "a.e30=.c"] {
            assert_eq!(claims(token), None, "{token}");
        }
        assert_eq!(claims("a.e30.c"), Some(json!({})));
    }

    #[test]
    fn a_discord_account_needs_a_verified_email_and_a_person() {
        let good = json!({
            "id": "4194304", "username": "u", "global_name": "", "email": "a@b.test",
            "verified": true, "discriminator": "0",
        });
        let read = |user: &Value| {
            discord_user(
                user,
                "https://pictures.test",
                &Patterns::of_contract().unwrap(),
            )
        };
        let user = read(&good).unwrap();
        assert_eq!(
            (user.principal.as_str(), user.name.as_str()),
            ("4194304", "u")
        );
        assert!(user.avatar.ends_with("/embed/avatars/1.png"));
        let mut old = good.clone();
        old["discriminator"] = "0007".into();
        assert!(read(&old).unwrap().avatar.ends_with("/embed/avatars/2.png"));
        old["avatar"] = format!("a_{}", "0f".repeat(16)).into();
        assert!(read(&old).unwrap().avatar.contains("/4194304/a_0f0f"));
        for (name, value) in [
            ("id", json!(4_194_304)),
            ("id", json!("x")),
            ("bot", json!(true)),
            ("verified", json!(1)),
            ("email", Value::Null),
        ] {
            let mut bad = good.clone();
            bad[name] = value;
            assert_eq!(read(&bad), None, "{name}");
        }
    }
}
