//! `jarvisctl migrate-paths`: copies the host's older files into its own folders.

use std::{env, path::PathBuf};

use jarvis_services::{
    lifecycle::Talk as _,
    migrate::{Migrated, Migration},
    sentence,
};
use jarvis_settings::folders::{Folders, pure};

use crate::{
    change::Call,
    doctor::printable,
    door::{Done, Undone},
    line::Asked,
};

/// Does it.
pub fn answer(call: Call, asked: &Asked) -> Done {
    let folders = Folders::of_user().ok_or_else(Undone::fault)?;
    let given = env::var_os("XDG_CACHE_HOME").map(PathBuf::from);
    let cache = given.filter(|cache| cache.is_absolute());
    let cache = cache.unwrap_or_else(|| folders.home.join(".cache"));
    let migration = Migration::of(&folders, &cache);
    let migration = migration.map_err(|why| Undone::failed(&why))?;
    let [config, state, cache] = &migration.to;
    let to = [
        ("host_config_dir", pure(&config.to_string_lossy())),
        ("host_state_dir", pure(&state.to_string_lossy())),
        ("host_cache_dir", pure(&cache.to_string_lossy())),
    ];
    let only_looks = asked.has("--dry-run");
    Ok(call.goes(move |call| {
        let Migrated {
            copied,
            skipped,
            failed,
        } = migration.run(only_looks);
        let name = if only_looks {
            "moves_would"
        } else {
            "moves_copied"
        };
        for item in &copied {
            call.check(&printable(&sentence(name, &[("item", item.clone())])), None);
        }
        for (item, why) in &failed {
            let what = sentence("moves_failed", &[("item", item.clone())]);
            match call.agent {
                true => call.warn(&format!("{what}: {why}")),
                false => call.check(&printable(&what), Some(&printable(why))),
            }
        }
        if copied.is_empty() && failed.is_empty() {
            call.note(&sentence("moves_nothing", &[]));
        }
        if !skipped.is_empty() {
            let count = skipped.len().to_string();
            call.note(&sentence("moves_skipped", &[("count", count)]));
        }
        call.fields.insert("dry_run".into(), only_looks.into());
        call.fields.insert("copied".into(), copied.into());
        call.fields.insert("skipped".into(), skipped.into());
        for (name, folder) in to {
            call.fields.insert(name.into(), folder.into());
        }
        u8::from(!failed.is_empty())
    }))
}
