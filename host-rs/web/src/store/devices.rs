//! Computers signed in with a code the account allows on the page (RFC 8628, ADR 0061).
//!
//! Only hashes of codes and tokens are kept. A refresh token used a second time can only be a
//! copy, so it ends its computer's sign-in.

use jarvis_contracts::{CHOICES, LIMITS};
use rusqlite::{OptionalExtension as _, Row, Transaction, params};
use serde_json::{Value, json};

use super::{Db, hashed, hex, limit, now, random, token};

pub const CODE_SECONDS: i64 = limit("device_code", "valid_s");
pub const POLL_SECONDS: i64 = limit("device_code", "poll_s");
use crate::words::{is_printable, split};

const SLOW_DOWN_SECONDS: i64 = limit("device_code", "slow_down_s");
pub const ACCESS_SECONDS: i64 = limit("device_code", "token_s");
const REFRESH_SECONDS: i64 = limit("computer", "refresh_s");
const IDLE_SECONDS: i64 = limit("computer", "idle_s");
/// A computer is noted as seen no more often than this.
const SEEN_SECONDS: i64 = limit("session", "seen_s");
const MOST_PENDING: i64 = limit("device_code", "waiting");
const MOST_COMPUTERS: i64 = limit("computer", "per_account");
const WRONG_CODES: i64 = limit("device_code", "wrong");
const WRONG_WINDOW: i64 = limit("device_code", "wrong_s");
const FIELD_LETTERS: usize = LIMITS.at("computer").at("name_characters").whole();
/// Consonants only, so that no code spells a word and no letter looks like a digit.
const CODE_ALPHABET: &str = CHOICES.at("device_code_letter").words();
const CODE_LETTERS: usize = LIMITS.at("device_code").at("letters").whole();
const LONGEST_TYPED: usize = LIMITS.at("device_code").at("typed_characters").whole();

/// Why something is refused, for the caller to put in words.
#[derive(Debug, PartialEq)]
pub enum Refused {
    /// Too many sign-ins wait, or the account has too many computers.
    Busy,
    /// This browser session typed too many wrong codes.
    WrongCodes,
}

/// A signed-in computer, as the page lists it.
#[derive(Debug)]
pub struct Computer {
    pub id: String,
    pub name: String,
    pub system: String,
    pub version: String,
    pub created: i64,
    pub seen: i64,
}

impl Computer {
    pub fn entry(&self) -> Value {
        json!({
            "id": self.id,
            "name": self.name,
            "system": self.system,
            "version": self.version,
            "created": self.created,
            "seen": self.seen,
        })
    }
}

/// A signed-in computer and whose it is.
#[derive(Clone, Debug, PartialEq)]
pub struct Holder {
    pub id: String,
    pub profile: String,
}

/// A sign-in that waits for its code to be allowed.
#[derive(Debug, PartialEq)]
pub struct Waiting {
    pub name: String,
    pub system: String,
    pub version: String,
    pub expires: i64,
}

#[derive(Debug)]
pub struct Tokens {
    pub access: String,
    pub refresh: String,
    pub device: String,
}

/// Tokens, or the OAuth name of why there are none.
pub type Grant = Result<Tokens, &'static str>;

pub struct Devices(pub Db);

impl Devices {
    /// Opens a sign-in and returns its device code and the code to type.
    pub fn start(
        &self,
        [name, system, version]: [&str; 3],
    ) -> anyhow::Result<Result<(String, String), Refused>> {
        let (device, now) = (token()?, now());
        let letters = code()?;
        self.0
            .change(|db| {
                sweep(db, now)?;
                let count: i64 =
                    db.query_row("SELECT COUNT(*) FROM pending", [], |row| row.get(0))?;
                if count >= MOST_PENDING {
                    return Ok(Err(Refused::Busy));
                }
                // The same code twice, one in 10^10, errs: the computer asks again.
                let name = Some(field(name)).filter(|name| !name.is_empty());
                db.execute(
                    "INSERT INTO pending (code, user, name, system, version, expires, interval) \
                     VALUES (?, ?, ?, ?, ?, ?, ?)",
                    params![
                        hashed(&device),
                        hashed(&letters),
                        name.unwrap_or_else(|| "A computer".to_owned()),
                        field(system),
                        field(version),
                        now + CODE_SECONDS,
                        POLL_SECONDS,
                    ],
                )?;
                Ok(Ok(()))
            })
            .map(|started| {
                started.map(|()| (device, format!("{}-{}", &letters[..4], &letters[4..])))
            })
    }

    /// The computer an access token belongs to, seen now.
    pub fn check(&self, access: &str) -> anyhow::Result<Option<Holder>> {
        if access.is_empty() {
            return Ok(None);
        }
        let (token, now) = (hashed(access), now());
        let found = self.0.read(|db| {
            db.prepare_cached(
                "SELECT c.id, c.profile, c.seen FROM access a JOIN computer c ON c.id = a.computer \
                 WHERE a.token = ? AND a.expires > ? AND c.seen > ? AND c.refresh_expires > ?",
            )?
            .query_row(params![token, now, now - IDLE_SECONDS, now], |row| {
                let holder = Holder {
                    id: row.get(0)?,
                    profile: row.get(1)?,
                };
                Ok((holder, row.get::<_, i64>(2)?))
            })
            .optional()
        })?;
        let Some((holder, seen)) = found else {
            return Ok(None);
        };
        if now - seen >= SEEN_SECONDS {
            self.0.change(|db| {
                let sql = "UPDATE computer SET seen = ? WHERE id = ?";
                db.execute(sql, params![now, holder.id])
            })?;
        }
        Ok(Some(holder))
    }

    /// Answers a computer that asks whether its code was allowed.
    pub fn poll(&self, device: &str) -> anyhow::Result<Grant> {
        let (code, now) = (hashed(device), now());
        let new = New::make()?;
        let computer = hex(&random::<8>()?);
        self.0.change(|db| {
            let found = db
                .query_row(
                    "SELECT expires, interval, polled, state, profile, name, system, version \
                     FROM pending WHERE code = ?",
                    [&code],
                    |row| {
                        let words = |at| row.get::<_, String>(at);
                        let times: [i64; 3] = [row.get(0)?, row.get(1)?, row.get(2)?];
                        Ok((
                            times,
                            words(3)?,
                            [words(4)?, words(5)?, words(6)?, words(7)?],
                        ))
                    },
                )
                .optional()?;
            let Some(([expires, interval, polled], state, of)) = found else {
                return Ok(Err("invalid_grant"));
            };
            let used_up = || db.execute("DELETE FROM pending WHERE code = ?", [&code]);
            if expires <= now {
                used_up()?;
                return Ok(Err("expired_token"));
            }
            if state == "denied" {
                used_up()?;
                return Ok(Err("access_denied"));
            }
            if now - polled < interval {
                db.execute(
                    "UPDATE pending SET interval = interval + ?, polled = ? WHERE code = ?",
                    params![SLOW_DOWN_SECONDS, now, code],
                )?;
                return Ok(Err("slow_down"));
            }
            if state != "allowed" {
                db.execute(
                    "UPDATE pending SET polled = ? WHERE code = ?",
                    params![now, code],
                )?;
                return Ok(Err("authorization_pending"));
            }
            used_up()?;
            let [profile, name, system, version] = of;
            db.execute(
                "INSERT INTO computer (id, profile, name, system, version, created, seen, \
                 refresh, refresh_expires) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                params![
                    computer,
                    profile,
                    name,
                    system,
                    version,
                    now,
                    now,
                    format!("new:{computer}"),
                    now + 1,
                ],
            )?;
            new.issue(db, computer, now).map(Ok)
        })
    }

    /// The computer and the account a current refresh token belongs to. It stays unused.
    pub fn holder(&self, refresh: &str) -> anyhow::Result<Option<(String, String)>> {
        self.0.read(|db| {
            db.query_row(
                "SELECT id, profile FROM computer WHERE refresh = ? AND refresh_expires > ?",
                params![hashed(refresh), now()],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
        })
    }

    /// Replaces a refresh token by a new pair.
    pub fn refresh(&self, refresh: &str) -> anyhow::Result<Grant> {
        let (token, now) = (hashed(refresh), now());
        let new = New::make()?;
        self.0.change(|db| {
            sweep(db, now)?;
            let computer: Option<String> = db
                .query_row(
                    "SELECT id FROM computer WHERE refresh = ?",
                    [&token],
                    |row| row.get(0),
                )
                .optional()?;
            let Some(computer) = computer else {
                db.execute("DELETE FROM computer WHERE previous = ?", [&token])?;
                return Ok(Err("invalid_grant"));
            };
            db.execute("DELETE FROM access WHERE computer = ?", [&computer])?;
            new.issue(db, computer, now).map(Ok)
        })
    }

    /// The sign-in that waits for the code a person typed, `None` when none does.
    pub fn waiting(
        &self,
        typed: &str,
        session: &str,
    ) -> anyhow::Result<Result<Option<Waiting>, Refused>> {
        self.0.change(|db| waiting(db, typed, session))
    }

    /// Allows or denies the sign-in that waits for a code; false when none does.
    pub fn decide(
        &self,
        typed: &str,
        session: &str,
        profile: &str,
        allow: bool,
    ) -> anyhow::Result<Result<bool, Refused>> {
        self.0.change(|db| {
            match waiting(db, typed, session)? {
                Ok(Some(_)) => {}
                Ok(None) => return Ok(Ok(false)),
                Err(refused) => return Ok(Err(refused)),
            }
            if allow {
                let count: i64 = db.query_row(
                    "SELECT (SELECT COUNT(*) FROM computer WHERE profile = ?1) + \
                     (SELECT COUNT(*) FROM pending WHERE profile = ?1 AND state = 'allowed')",
                    [profile],
                    |row| row.get(0),
                )?;
                if count >= MOST_COMPUTERS {
                    return Ok(Err(Refused::Busy));
                }
            }
            let state = if allow { "allowed" } else { "denied" };
            let changed = db.execute(
                "UPDATE pending SET state = ?, profile = ? WHERE user = ? AND state = 'pending'",
                params![state, profile, hashed(&letters(typed))],
            )?;
            Ok(Ok(changed == 1))
        })
    }

    /// Whether a computer is signed in, to the same account.
    pub fn has(&self, computer: &Holder) -> anyhow::Result<bool> {
        self.0.read(|db| {
            db.prepare_cached("SELECT 1 FROM computer WHERE id = ? AND profile = ?")?
                .exists([&computer.id, &computer.profile])
        })
    }

    /// An account's signed-in computers, the latest used first.
    pub fn computers(&self, profile: &str) -> anyhow::Result<Vec<Computer>> {
        self.0.change(|db| {
            sweep(db, now())?;
            db.prepare_cached(
                "SELECT id, name, system, version, created, seen FROM computer \
                 WHERE profile = ? ORDER BY seen DESC",
            )?
            .query_map([profile], computer)?
            .collect()
        })
    }

    /// Ends the sign-in of one of an account's computers.
    pub fn revoke(&self, computer: &str, profile: &str) -> anyhow::Result<bool> {
        let gone = self.0.change(|db| {
            db.execute(
                "DELETE FROM computer WHERE id = ? AND profile = ?",
                [computer, profile],
            )
        })?;
        Ok(gone == 1)
    }

    /// Ends the sign-in of a computer whose account is gone.
    pub fn end(&self, computer: &str) -> anyhow::Result<()> {
        self.0
            .change(|db| db.execute("DELETE FROM computer WHERE id = ?", [computer]))?;
        Ok(())
    }

    /// Ends the sign-in of all of an account's computers, and those it has yet to finish.
    pub fn revoke_profile(&self, profile: &str) -> anyhow::Result<()> {
        self.0.change(|db| {
            db.execute("DELETE FROM pending WHERE profile = ?", [profile])?;
            db.execute("DELETE FROM computer WHERE profile = ?", [profile])
        })?;
        Ok(())
    }

    /// Ends the sign-in of the computer an access or refresh token belongs to.
    pub fn sign_out(&self, token: &str) -> anyhow::Result<()> {
        let token = hashed(token);
        self.0.change(|db| {
            db.execute(
                "DELETE FROM computer WHERE refresh = ?1 \
                 OR id = (SELECT computer FROM access WHERE token = ?1)",
                [token],
            )
        })?;
        Ok(())
    }
}

/// The two secrets of a computer, made before the file is locked.
struct New {
    access: String,
    refresh: String,
}

impl New {
    fn make() -> anyhow::Result<Self> {
        Ok(Self {
            access: token()?,
            refresh: token()?,
        })
    }

    fn issue(self, db: &Transaction<'_>, computer: String, now: i64) -> rusqlite::Result<Tokens> {
        db.execute(
            "INSERT INTO access VALUES (?, ?, ?)",
            params![hashed(&self.access), computer, now + ACCESS_SECONDS],
        )?;
        db.execute(
            "UPDATE computer SET previous = refresh, refresh = ?, refresh_expires = ?, seen = ? \
             WHERE id = ?",
            params![hashed(&self.refresh), now + REFRESH_SECONDS, now, computer],
        )?;
        Ok(Tokens {
            access: self.access,
            refresh: self.refresh,
            device: computer,
        })
    }
}

fn computer(row: &Row<'_>) -> rusqlite::Result<Computer> {
    Ok(Computer {
        id: row.get(0)?,
        name: row.get(1)?,
        system: row.get(2)?,
        version: row.get(3)?,
        created: row.get(4)?,
        seen: row.get(5)?,
    })
}

fn sweep(db: &Transaction<'_>, now: i64) -> rusqlite::Result<()> {
    db.execute("DELETE FROM pending WHERE expires <= ?", [now])?;
    db.execute("DELETE FROM access WHERE expires <= ?", [now])?;
    db.execute("DELETE FROM miss WHERE at <= ?", [now - WRONG_WINDOW])?;
    db.execute(
        "DELETE FROM computer WHERE seen <= ? OR refresh_expires <= ?",
        [now - IDLE_SECONDS, now],
    )?;
    Ok(())
}

fn waiting(
    db: &Transaction<'_>,
    typed: &str,
    session: &str,
) -> rusqlite::Result<Result<Option<Waiting>, Refused>> {
    let (now, letters, session) = (now(), letters(typed), hashed(session));
    sweep(db, now)?;
    let misses: i64 = db.query_row(
        "SELECT COUNT(*) FROM miss WHERE session = ?",
        [&session],
        |row| row.get(0),
    )?;
    if misses >= WRONG_CODES {
        return Ok(Err(Refused::WrongCodes));
    }
    let found = if letters.is_empty() {
        None
    } else {
        db.query_row(
            "SELECT name, system, version, expires FROM pending \
             WHERE user = ? AND state = 'pending'",
            [hashed(&letters)],
            |row| {
                Ok(Waiting {
                    name: row.get(0)?,
                    system: row.get(1)?,
                    version: row.get(2)?,
                    expires: row.get(3)?,
                })
            },
        )
        .optional()?
    };
    if found.is_none() {
        db.execute("INSERT INTO miss VALUES (?, ?)", params![session, now])?;
    }
    Ok(Ok(found))
}

/// The letters of a code as a person types it, in any case and with dashes or spaces, or "".
fn letters(typed: &str) -> String {
    if typed.chars().count() > LONGEST_TYPED {
        return String::new();
    }
    let letters: String = typed
        .to_uppercase()
        .chars()
        .filter(char::is_ascii_alphabetic)
        .collect();
    let known = letters.chars().all(|letter| CODE_ALPHABET.contains(letter));
    if letters.len() == CODE_LETTERS && known {
        letters
    } else {
        String::new()
    }
}

/// A new code, each letter as likely as any other.
fn code() -> anyhow::Result<String> {
    let alphabet = CODE_ALPHABET.as_bytes();
    let fair = 256 - 256 % alphabet.len();
    let mut letters = String::with_capacity(CODE_LETTERS);
    while letters.len() < CODE_LETTERS {
        let drawn = random::<16>()?;
        let drawn = drawn.iter().map(|byte| usize::from(*byte));
        for number in drawn.filter(|number| *number < fair) {
            if letters.len() < CODE_LETTERS {
                letters.push(char::from(alphabet[number % alphabet.len()]));
            }
        }
    }
    Ok(letters)
}

/// What a computer says of itself, short and without what cannot be printed.
fn field(words: &str) -> String {
    let shown = split(words).map(|word| word.chars().filter(|letter| is_printable(*letter)));
    let shown = shown.map(String::from_iter).filter(|word| !word.is_empty());
    let words = shown.collect::<Vec<_>>().join(" ");
    words.chars().take(FIELD_LETTERS).collect()
}

#[cfg(test)]
mod tests {
    use super::{super::tests::Kept, *};

    const SCHEMA: &str = "
        CREATE TABLE pending (code TEXT PRIMARY KEY, user TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
            system TEXT NOT NULL, version TEXT NOT NULL, expires INTEGER NOT NULL,
            interval INTEGER NOT NULL, polled INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'pending', profile TEXT NOT NULL DEFAULT '');
        CREATE TABLE computer (id TEXT PRIMARY KEY, profile TEXT NOT NULL, name TEXT NOT NULL,
            system TEXT NOT NULL, version TEXT NOT NULL, created INTEGER NOT NULL,
            seen INTEGER NOT NULL, refresh TEXT NOT NULL UNIQUE, previous TEXT NOT NULL DEFAULT '',
            refresh_expires INTEGER NOT NULL);
        CREATE TABLE access (token TEXT PRIMARY KEY,
            computer TEXT NOT NULL REFERENCES computer(id) ON DELETE CASCADE,
            expires INTEGER NOT NULL);
        CREATE TABLE miss (session TEXT NOT NULL, at INTEGER NOT NULL);";

    #[test]
    fn what_a_computer_says_of_itself_is_short_and_can_be_shown() {
        for (said, shown) in [
            ("  My \t PC\n", "My PC"),
            ("a\u{202e}b \u{200b} c\0", "ab c"),
            ("\u{7}", ""),
            ("\u{e9}t\u{e9}", "\u{e9}t\u{e9}"),
        ] {
            assert_eq!(field(said), shown);
        }
        assert_eq!(
            field(&"\u{e9}".repeat(FIELD_LETTERS + 1)).chars().count(),
            FIELD_LETTERS
        );
    }

    #[test]
    fn a_code_is_allowed_once_and_a_token_used_twice_ends_its_computer() {
        let kept = Kept::new(SCHEMA);
        let store = Devices(kept.db());
        let (device, code) = store.start(["  lap  top ", "Linux", "1"]).unwrap().unwrap();
        assert_eq!(
            store.poll(&device).unwrap().unwrap_err(),
            "authorization_pending"
        );
        assert_eq!(store.poll(&device).unwrap().unwrap_err(), "slow_down");
        let typed = code.to_lowercase().replace('-', " ");
        let found = store.waiting(&typed, "s").unwrap().unwrap().unwrap();
        assert_eq!(
            (found.name.as_str(), found.system.as_str()),
            ("lap top", "Linux")
        );
        assert_eq!(store.decide(&typed, "s", "me", true).unwrap(), Ok(true));
        assert_eq!(store.decide(&typed, "s", "me", true).unwrap(), Ok(false));
        let wait = |db: &Transaction<'_>| db.execute("UPDATE pending SET polled = 0", []);
        store.0.change(wait).unwrap();
        let first = store.poll(&device).unwrap().unwrap();
        assert_eq!(store.poll(&device).unwrap().unwrap_err(), "invalid_grant");
        let held = store.holder(&first.refresh).unwrap();
        assert_eq!(held, Some((first.device.clone(), "me".to_owned())));
        let second = store.refresh(&first.refresh).unwrap().unwrap();
        assert_eq!(second.device, first.device);
        assert!(!store.revoke(&first.device, "another").unwrap());
        assert_eq!(store.computers("me").unwrap().len(), 1);
        assert!(store.refresh(&first.refresh).unwrap().is_err());
        assert!(store.computers("me").unwrap().is_empty());
        assert!(store.refresh(&second.refresh).unwrap().is_err());
    }

    #[test]
    fn five_wrong_codes_end_the_guessing_of_a_session() {
        let kept = Kept::new(SCHEMA);
        let store = Devices(kept.db());
        for typed in [
            "BCDF-GHJK",
            "",
            "AEIO-AEIO",
            "BCDF",
            "x".repeat(40).as_str(),
        ] {
            assert_eq!(store.waiting(typed, "s").unwrap(), Ok(None));
        }
        assert_eq!(
            store.waiting("BCDF-GHJK", "s").unwrap(),
            Err(Refused::WrongCodes)
        );
        assert_eq!(store.waiting("BCDF-GHJK", "other").unwrap(), Ok(None));
    }

    #[test]
    fn what_waits_ends_with_its_time_or_a_no_and_only_so_many_wait() {
        let kept = Kept::new(SCHEMA);
        let store = Devices(kept.db());
        let sql = |change: &str| {
            store.0.change(|db| db.execute(change, [])).unwrap();
        };
        let ask = || store.start(["PC", "", ""]).unwrap();
        let (device, code) = ask().unwrap();
        assert_eq!(store.decide(&code, "s", "me", false).unwrap(), Ok(true));
        assert_eq!(store.poll(&device).unwrap().unwrap_err(), "access_denied");
        assert_eq!(store.poll(&device).unwrap().unwrap_err(), "invalid_grant");
        let (late, code) = ask().unwrap();
        assert_eq!(store.decide(&code, "s", "me", true).unwrap(), Ok(true));
        sql("UPDATE pending SET expires = expires - 100000");
        assert_eq!(store.poll(&late).unwrap().unwrap_err(), "expired_token");
        for _ in 0..MOST_PENDING {
            ask().unwrap();
        }
        assert_eq!(ask(), Err(Refused::Busy));
        sql("UPDATE pending SET expires = expires - 100000");
        ask().unwrap();
        assert!(store.computers("me").unwrap().is_empty());
    }

    #[test]
    fn wrong_codes_are_forgotten_after_a_while() {
        let kept = Kept::new(SCHEMA);
        let store = Devices(kept.db());
        let (_, code) = store.start(["PC", "", ""]).unwrap().unwrap();
        while store.waiting("BCDF-GHJK", "s").unwrap() == Ok(None) {}
        assert_eq!(store.waiting(&code, "s").unwrap(), Err(Refused::WrongCodes));
        let refused = store.decide(&code, "s", "me", true).unwrap();
        assert_eq!(refused, Err(Refused::WrongCodes));
        let earlier = |db: &Transaction<'_>| db.execute("UPDATE miss SET at = at - 100000", []);
        store.0.change(earlier).unwrap();
        assert!(store.waiting(&code, "s").unwrap().unwrap().is_some());
    }

    #[test]
    fn codes_have_only_letters_of_the_alphabet() {
        for _ in 0..50 {
            let code = code().unwrap();
            assert_eq!(letters(&code), code);
        }
    }
}
