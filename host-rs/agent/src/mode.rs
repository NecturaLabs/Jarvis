//! The settings as one of Jarvis's modes has them (`jarvis_host/modes.py`, `effective`).

use jarvis_contracts::EFFORTS;
use serde_json::{Map, Value};

/// What coding mode has of its own for the model server, once it is set.
const SERVER: [&str; 4] = ["kv_resident", "keep_in_ram", "pictures", "effort_position"];

/// The settings with `[coding]` laid over them. A key that is unset there stays as it is.
pub fn coding(values: &Map<String, Value>) -> Map<String, Value> {
    let mut all = values.clone();
    let coding = &values["coding"];
    for (channel, own) in [("agent", &coding["voice"]), ("chat", &coding["chat"])] {
        lay(&mut all[channel], own);
        let effort = |name: &str| {
            EFFORTS
                .iter()
                .position(|(effort, _)| all[channel][name] == *effort)
        };
        // The most it may think is never below where it starts.
        if effort("thinking_max") < effort("thinking") {
            all[channel]["thinking_max"] = all[channel]["thinking"].clone();
        }
    }
    if values["strata"]["mode"] == "local" {
        let strata = &mut all["strata"];
        let mut set = |name: &str, value: &Value, is_set: bool| {
            if is_set {
                strata[name] = value.clone();
            }
        };
        for name in ["context", "reasoning_budget_tokens"] {
            set(name, &coding[name], true);
        }
        let run_config = &values["strata"]["coding_run_config"];
        set("run_config", run_config, !is_no_path(run_config));
        set(
            "vram_reserve_mib",
            &coding["vram_reserve_mib"],
            coding["vram_reserve_mib"] != 0,
        );
        set(
            "expert_vram_gib",
            &coding["expert_vram_gib"],
            !coding["expert_vram_gib"].is_null(),
        );
        set(
            "memory_max",
            &coding["memory_max"],
            coding["memory_max"] != "",
        );
        for name in SERVER {
            set(name, &coding[name], !coding[name].is_null());
        }
    }
    let temperature = &coding["temperature"];
    if !temperature.is_null() {
        let own = if temperature == "model" {
            &Value::Null
        } else {
            temperature
        };
        all["model"]["temperature"] = own.clone();
        all["model"]["thinking_temperature"] = temperature.clone();
    }
    if !coding["request_timeout_s"].is_null() {
        all["model"]["request_timeout_s"] = coding["request_timeout_s"].clone();
    }
    if let (Some(roots), Some(more)) = (
        all["files"]["write_roots"].as_array().cloned(),
        coding["write_roots"].as_array(),
    ) {
        let mut every: Vec<Value> = Vec::new();
        for root in roots.iter().chain(more) {
            if !every.contains(root) {
                every.push(root.clone());
            }
        }
        all["files"]["write_roots"] = every.into();
    }
    all
}

/// Whether coding mode serves another model than the usual one.
pub fn has_own_model(values: &Map<String, Value>) -> bool {
    let strata = &values["strata"];
    let real = |name: &str| {
        let path = std::path::Path::new(strata[name].as_str().unwrap_or_default());
        path.canonicalize().unwrap_or_else(|_| path.to_owned())
    };
    strata["mode"] == "local"
        && !is_no_path(&strata["coding_run_config"])
        && real("coding_run_config") != real("run_config")
}

/// Whether a setting names no path, which Python says as `.`.
pub fn is_no_path(path: &Value) -> bool {
    path.as_str().is_none_or(|path| matches!(path, "" | "."))
}

fn lay(section: &mut Value, own: &Value) {
    let (Some(section), Some(own)) = (section.as_object_mut(), own.as_object()) else {
        return;
    };
    for (name, value) in own
        .iter()
        .filter(|(name, value)| *name != "auto" && !value.is_null())
    {
        section.insert(name.clone(), value.clone());
    }
}
