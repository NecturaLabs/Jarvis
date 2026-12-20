//! Read local counters away from the input loop. No project process or network
//! lookup is launched for a status update.
use serde_json::{Value, json};
#[cfg(target_os = "linux")]
use std::{
    fs,
    io::{BufRead, BufReader},
    path::{Path, PathBuf},
};
use std::{
    sync::mpsc::{self, Receiver},
    thread,
    time::Duration,
};

pub(crate) fn watch() -> Receiver<Value> {
    let (tx, rx) = mpsc::sync_channel(1);
    thread::spawn(move || {
        #[cfg(windows)]
        let mut sampler = Sampler::default();
        #[cfg(target_os = "linux")]
        let mut sampler = Sampler::new(Path::new("/proc"), Path::new("/sys/class/drm"));
        while tx.send(sampler.read()).is_ok() {
            thread::sleep(Duration::from_secs(2));
        }
    });
    rx
}

fn memory(used: u64, total: u64) -> Option<Value> {
    if total == 0 || used > total {
        return None;
    }
    let percent = (100. * used as f64 / total as f64).round();
    let gib = 1024_f64.powi(3);
    let total = (total as f64 / gib).round();
    if total == 0. {
        return Some(json!(percent));
    }
    let used = used as f64 / gib;
    let shown = if (100. * used.round() / total - percent).abs() > 2. {
        (used * 10.).round() / 10.
    } else {
        used.round()
    };
    Some(json!({"percent":percent,"used_gb":shown,"total_gb":total}))
}

#[cfg(windows)]
#[derive(Default)]
struct Sampler(jarvis_windows_counters::Counters);

#[cfg(windows)]
impl Sampler {
    fn read(&mut self) -> Value {
        let sample = self.0.read();
        let usage = |(used, total)| memory(used, total);
        json!({"cpu":sample.cpu,"ram":sample.ram.and_then(usage),
            "gpu":sample.gpu,"vram":sample.vram.and_then(usage)})
    }
}

#[cfg(target_os = "linux")]
fn number(path: PathBuf) -> Option<u64> {
    fs::read_to_string(path).ok()?.trim().parse().ok()
}

#[cfg(target_os = "linux")]
struct Sampler {
    proc: PathBuf,
    wsl: bool,
    previous: Option<(u64, u64)>,
    gpu: Option<(u64, PathBuf)>,
}
#[cfg(target_os = "linux")]
impl Sampler {
    fn new(proc: &Path, drm: &Path) -> Self {
        let gpu = fs::read_dir(drm)
            .into_iter()
            .flatten()
            .flatten()
            .filter_map(|entry| {
                entry
                    .file_name()
                    .to_str()?
                    .strip_prefix("card")?
                    .parse::<u32>()
                    .ok()?;
                let dev = entry.path().join("device");
                let total = number(dev.join("mem_info_vram_total")).unwrap_or_default();
                (total > 0 || dev.join("gpu_busy_percent").is_file()).then_some((total, dev))
            })
            .max_by_key(|(total, _)| *total);
        Self {
            proc: proc.to_owned(),
            wsl: fs::read_to_string(proc.join("sys/kernel/osrelease"))
                .is_ok_and(|release| release.to_ascii_lowercase().contains("microsoft")),
            previous: None,
            gpu,
        }
    }

    fn ram(&self) -> Option<Value> {
        let raw = fs::read_to_string(self.proc.join("meminfo")).ok()?;
        let read = |key: &str| {
            raw.lines()
                .find_map(|s| {
                    s.strip_prefix(key)?
                        .split_whitespace()
                        .next()?
                        .parse::<u64>()
                        .ok()
                })?
                .checked_mul(1024)
        };
        let total = read("MemTotal:")?;
        memory(total.checked_sub(read("MemAvailable:")?)?, total)
    }

    fn cpu(&mut self) -> Option<u64> {
        let stat = fs::File::open(self.proc.join("stat")).ok()?;
        let line = BufReader::new(stat).lines().next()?.ok()?;
        let counters: Vec<u64> = line
            .strip_prefix("cpu ")?
            .split_whitespace()
            .take(8)
            .map(|n| n.parse().ok())
            .collect::<Option<_>>()?;
        let total = counters.iter().try_fold(0u64, |a, &b| a.checked_add(b))?;
        let idle = counters.get(3)?.checked_add(*counters.get(4)?)?;
        let (last, sleeping) = self.previous.replace((total, idle))?;
        let delta = total.checked_sub(last)?;
        let active = delta.checked_sub(idle.checked_sub(sleeping)?)?;
        (delta != 0).then(|| (100. * active as f64 / delta as f64).round() as u64)
    }

    fn read(&mut self) -> Value {
        let mut stats = json!({"cpu":self.cpu(),"ram":self.ram()});
        if self.wsl {
            stats["scope"] = json!("WSL");
        }
        if let Some((total, path)) = &self.gpu {
            if let Some(pct) = number(path.join("gpu_busy_percent")).filter(|&n| n <= 100) {
                stats["gpu"] = json!(pct);
            }
            if let Some(mem) =
                number(path.join("mem_info_vram_used")).and_then(|used| memory(used, *total))
            {
                stats["vram"] = mem;
            }
        }
        stats
    }
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::*;

    #[test]
    fn gpu_utilization_without_a_vram_counter_is_still_available() {
        let root = std::env::temp_dir().join(format!("jarvis-gpu-only-{}", std::process::id()));
        let device = root.join("card0/device");
        fs::create_dir_all(&device).unwrap();
        fs::write(device.join("gpu_busy_percent"), "42").unwrap();
        let stats = Sampler::new(&root, &root).read();
        fs::remove_dir_all(root).unwrap();
        assert_eq!(stats["gpu"], 42);
        assert!(stats["vram"].is_null());
    }

    #[test]
    fn linux_release_identifies_guest_counters_without_a_shell() {
        let dir = std::env::temp_dir().join(format!("jarvis-guest-{}", std::process::id()));
        fs::create_dir_all(dir.join("sys/kernel")).unwrap();
        fs::write(
            dir.join("meminfo"),
            "MemTotal: 8388608 kB\nMemAvailable: 7801405 kB\n",
        )
        .unwrap();
        let release = dir.join("sys/kernel/osrelease");
        fs::write(&release, "6.6.87.2-microsoft-standard-WSL2\n").unwrap();
        let guest = Sampler::new(&dir, &dir).read();
        fs::write(&release, "6.12.1-generic\n").unwrap();
        let host = Sampler::new(&dir, &dir).read();
        fs::remove_dir_all(dir).unwrap();
        assert_eq!(guest["scope"], "WSL");
        assert!(host["scope"].is_null());
        let data = json!({"resources":guest,"mode":"ask"});
        let line = crate::status::footer(&data, 80, false, None).text();
        assert!(line.ends_with("WSL RAM 0.6/8 GB (7%)"), "{line}");
    }

    #[test]
    fn samples_deltas_available_memory_and_largest_card() {
        let dir =
            std::env::temp_dir().join(format!("jarvis-terminal-counters-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        fs::write(dir.join("stat"), "cpu 1 0 1 1 1 0 0 0").unwrap();
        fs::write(
            dir.join("meminfo"),
            "MemTotal: 16777216 kB\nMemAvailable: 4194304 kB",
        )
        .unwrap();
        for (n, size) in [(0, 1), (1, 4)] {
            let gpu = dir.join(format!("card{n}")).join("device");
            fs::create_dir_all(&gpu).unwrap();
            fs::write(
                gpu.join("mem_info_vram_total"),
                (size as u64 * (1 << 30)).to_string(),
            )
            .unwrap();
            fs::write(gpu.join("mem_info_vram_used"), "1073741824").unwrap();
            fs::write(gpu.join("gpu_busy_percent"), (12 + n).to_string()).unwrap();
        }
        let mut sampler = Sampler::new(&dir, &dir);
        assert_eq!(sampler.cpu(), None);
        fs::write(dir.join("stat"), "cpu 4 0 1 2 1 0 0 0").unwrap();
        let stats = sampler.read();
        assert_eq!(stats["cpu"], 75);
        assert_eq!(stats["ram"]["percent"], 75.0);
        assert_eq!(stats["gpu"], 13);
        assert_eq!(stats["vram"]["percent"], 25.0);
        assert_eq!(memory(2, 1), None);
        assert_eq!(memory(0, 0), None);
        fs::remove_dir_all(dir).unwrap();
    }
}
