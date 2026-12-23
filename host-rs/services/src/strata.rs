//! The settings of `[strata]`, and what coding mode changes of them.

use jarvis_settings::is_this_computer;
use serde::Deserialize;
use serde_json::{Map, Value};

use crate::place::Place;

/// Where the model server runs.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Role {
    /// Here, for the voice service beside it.
    Local,
    /// On another computer.
    Remote,
    /// Here, for a Jarvis on another computer.
    Backend,
}

/// What Jarvis is used for just now (ADR 0017).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    Normal,
    Coding,
}

impl Mode {
    pub fn name(self) -> &'static str {
        match self {
            Self::Normal => "normal",
            Self::Coding => "coding",
        }
    }
}

/// `[strata]` as `jarvis-settings` read and checked it.
#[derive(Clone, Debug, Deserialize)]
pub struct Strata {
    pub mode: Role,
    /// Where the server of another computer is.
    pub url: String,
    /// Who vouches for that server, if it is the user's own certificate.
    pub tls_ca: String,
    pub listen: String,
    pub home: String,
    pub components_parent: String,
    pub run_config: String,
    pub coding_run_config: String,
    pub port: u64,
    pub context: u64,
    pub expert_vram_gib: f64,
    pub idle_unload_s: u64,
    pub reasoning_budget_tokens: u64,
    pub effort_position: String,
    pub memory_max: String,
    pub keep_in_ram: bool,
    pub min_free_ram_mib: u64,
    pub allow_low_ram: bool,
    pub speed_projection: bool,
    pub vram_reserve_mib: u64,
    pub kv_resident: u64,
    pub conversation_cache_mib: u64,
    pub conversation_cache_slots: u64,
    pub conversation_cache_min_tokens: u64,
    pub resident_experts: bool,
    pub learn_experts: bool,
    pub pictures: bool,
    pub remote_pictures: bool,
    pub vision_idle_s: u64,
    pub picture_reader: String,
    /// The model another computer is asked for: `model` in `[model]`.
    #[serde(skip)]
    pub far_model: String,
}

/// What `[coding]` says about the model server.
#[derive(Deserialize)]
struct Coding {
    context: u64,
    reasoning_budget_tokens: u64,
    vram_reserve_mib: u64,
    expert_vram_gib: Option<f64>,
    memory_max: String,
    kv_resident: Option<u64>,
    keep_in_ram: Option<bool>,
    pictures: Option<bool>,
    effort_position: Option<String>,
}

/// A path that is set. An unset one is `.`, as Python writes it.
pub(crate) fn set(path: &str) -> Option<&str> {
    (!matches!(path, "" | ".")).then_some(path)
}

impl Strata {
    /// The model server's settings in `mode`, from all of the settings.
    pub fn of(values: &Map<String, Value>, mode: Mode) -> Self {
        let strata = Self::read(values, mode);
        strata.expect("the settings are checked against the contract that has these keys")
    }

    /// The same from settings that another program sent. `None` when they are not the ones known here.
    pub fn read(values: &Map<String, Value>, mode: Mode) -> Option<Self> {
        let mut strata: Self = section(values, "strata")?;
        let model = values.get("model")?.get("model")?.as_str()?;
        strata.far_model = model.to_owned();
        Some(match (mode, strata.mode) {
            (Mode::Coding, Role::Local) => strata.with(section(values, "coding")?),
            _ => strata,
        })
    }

    fn with(self, coding: Coding) -> Self {
        let own = |own: String, usual: String| if own.is_empty() { usual } else { own };
        Self {
            context: coding.context,
            reasoning_budget_tokens: coding.reasoning_budget_tokens,
            run_config: match set(&self.coding_run_config) {
                Some(path) => path.to_owned(),
                None => self.run_config,
            },
            vram_reserve_mib: match coding.vram_reserve_mib {
                0 => self.vram_reserve_mib,
                own => own,
            },
            expert_vram_gib: coding.expert_vram_gib.unwrap_or(self.expert_vram_gib),
            memory_max: own(coding.memory_max, self.memory_max),
            kv_resident: coding.kv_resident.unwrap_or(self.kv_resident),
            keep_in_ram: coding.keep_in_ram.unwrap_or(self.keep_in_ram),
            pictures: coding.pictures.unwrap_or(self.pictures),
            effort_position: coding.effort_position.unwrap_or(self.effort_position),
            ..self
        }
    }

    /// The size the setting `name` gives, for the list in the contract.
    pub(crate) fn size(&self, name: &str) -> u64 {
        match name {
            "vram_reserve_mib" => self.vram_reserve_mib,
            "kv_resident" => self.kv_resident,
            "conversation_cache_mib" => self.conversation_cache_mib,
            "conversation_cache_slots" => self.conversation_cache_slots,
            "conversation_cache_min_tokens" => self.conversation_cache_min_tokens,
            _ => unreachable!("the contract names no other size"),
        }
    }

    /// Whether other computers reach the server here, without encryption.
    pub fn serves_others(&self) -> bool {
        self.mode == Role::Backend && !is_this_computer(&self.listen)
    }

    /// The host in the address of the server on another computer.
    pub fn far_host(&self) -> String {
        let (_, rest) = self.url.split_once("://").unwrap_or_default();
        let host = rest.split(['/', '?', '#']).next().unwrap_or_default();
        let host = match host.strip_prefix('[') {
            Some(six) => six.split(']').next(),
            None => host.split(':').next(),
        };
        host.unwrap_or_default().to_ascii_lowercase()
    }

    /// Where the server on another computer is asked.
    pub fn far_address(&self) -> String {
        let url = self.url.trim_end_matches('/');
        let way = url
            .split_once("://")
            .and_then(|(_, rest)| rest.split_once('/'));
        match way {
            Some((_, path)) if format!("/{path}").ends_with("/v1") => url.to_owned(),
            _ => format!("{url}/v1"),
        }
    }

    /// The file with the key of the model server in this role.
    pub fn key_file(&self, place: &Place) -> String {
        let name = match self.mode {
            Role::Local => "strata.env",
            Role::Remote => "strata-remote.json",
            Role::Backend => "strata-backend.env",
        };
        format!("{}/{name}", place.state)
    }
}

fn section<T: for<'de> Deserialize<'de>>(values: &Map<String, Value>, name: &str) -> Option<T> {
    T::deserialize(values.get(name)?).ok()
}

#[cfg(test)]
mod tests {
    use jarvis_settings::folders::Folders;

    use super::*;

    fn far(url: &str) -> Strata {
        let folders = Folders {
            home: "/h".into(),
            config: "/h/c".into(),
            state: "/h/s".into(),
            data: "/h/d".into(),
        };
        let text =
            format!("[strata]\nmode = \"remote\"\nurl = \"{url}\"\nallow_plain_http = true\n");
        Strata::of(
            &jarvis_settings::parse(&text, &folders).unwrap().values,
            Mode::Normal,
        )
    }

    #[test]
    fn the_address_of_another_computer_is_taken_apart() {
        for (url, host, address) in [
            ("https://Model.test", "model.test", "https://Model.test/v1"),
            (
                "http://127.0.0.1:80/",
                "127.0.0.1",
                "http://127.0.0.1:80/v1",
            ),
            ("http://[::1]:80", "::1", "http://[::1]:80/v1"),
            ("https://a.test/x/v1", "a.test", "https://a.test/x/v1"),
        ] {
            let strata = far(url);
            assert_eq!(
                (strata.far_host().as_str(), strata.far_address().as_str()),
                (host, address)
            );
        }
    }
}
