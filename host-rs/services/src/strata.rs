//! The settings of `[strata]`, and what coding mode changes of them.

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

/// `[strata]` as `jarvis-settings` read and checked it.
#[derive(Clone, Debug, Deserialize)]
pub struct Strata {
    pub mode: Role,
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
        let mut strata: Self = section(values, "strata");
        let model = values["model"]["model"].as_str();
        strata.far_model = model.unwrap_or_default().to_owned();
        match (mode, strata.mode) {
            (Mode::Coding, Role::Local) => strata.with(section(values, "coding")),
            _ => strata,
        }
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

fn section<T: for<'de> Deserialize<'de>>(values: &Map<String, Value>, name: &str) -> T {
    let section = T::deserialize(&values[name]);
    section.expect("the settings are checked against the contract that has these keys")
}
