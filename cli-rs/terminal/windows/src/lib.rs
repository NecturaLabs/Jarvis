//! Windows system counters for the terminal. One query per interactive session.
#![cfg(any(windows, test))]

#[cfg(windows)]
mod native;
#[cfg(windows)]
pub use native::Counters;

#[derive(Clone, Copy)]
struct Times {
    idle: u64,
    kernel: u64,
    user: u64,
}

impl Times {
    fn utilization(self, previous: Self) -> Option<u64> {
        // GetSystemTimes includes idle ticks in the kernel total.
        let idle = self.idle.checked_sub(previous.idle)?;
        let kernel = self.kernel.checked_sub(previous.kernel)?;
        let user = self.user.checked_sub(previous.user)?;
        let total = kernel.checked_add(user)?;
        let active = kernel.checked_sub(idle)?.checked_add(user)?;
        (total != 0).then(|| (100. * active as f64 / total as f64).round_ties_even() as u64)
    }
}

fn engine_id(name: &str) -> Option<(&str, u32, u32)> {
    // PDH names individual clients. Group them by adapter and engine, excluding the PID.
    let (pid, instance) = name.strip_prefix("pid_")?.split_once('_')?;
    pid.parse::<u32>().ok()?;
    let (device, rest) = instance.split_once("_phys_")?;
    let (high, low) = device.strip_prefix("luid_0x")?.split_once("_0x")?;
    u32::from_str_radix(high, 16).ok()?;
    u32::from_str_radix(low, 16).ok()?;
    let (physical, rest) = rest.split_once("_eng_")?;
    let (engine, _) = rest.split_once('_')?;
    Some((device, physical.parse().ok()?, engine.parse().ok()?))
}

fn busiest(values: &[(String, f64)], adapter: &str) -> Option<u64> {
    let mut engines = std::collections::HashMap::new();
    for (name, value) in values {
        if !value.is_finite() || *value < 0. {
            continue;
        }
        let Some(id) = engine_id(name) else { continue };
        if adapter.is_empty() || id.0 == adapter {
            *engines.entry(id).or_insert(0.0) += value;
        }
    }
    engines
        .into_values()
        .reduce(f64::max)
        .map(|v| v.min(100.).round_ties_even() as u64)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cpu_counts_idle_as_part_of_kernel_and_rejects_resets() {
        let before = Times {
            idle: 12,
            kernel: 21,
            user: 9,
        };
        let after = Times {
            idle: 13,
            kernel: 24,
            user: 10,
        };
        assert_eq!(after.utilization(before), Some(75));
        assert_eq!(before.utilization(after), None);
        assert_eq!(before.utilization(before), None);
        assert_eq!(Times { idle: 18, ..after }.utilization(before), None);
    }

    #[test]
    fn malformed_instances_and_partial_samples_do_not_create_load() {
        let bad = [
            ("pid_none_luid_0x0_0x1_phys_0_eng_0_type".into(), 31.0),
            ("pid_1_luid_0x0_0x1_phys_a_eng_0_type".into(), 84.0),
            ("pid_1_luid_0x0_0x1_phys_0_eng_unknown_type".into(), 15.0),
            ("pid_1_luid_0x0_0x1_phys_0_eng_0_type".into(), -10.0),
        ];
        assert_eq!(busiest(&bad, ""), None);
        let ok = [
            ("pid_1_luid_0x0_0x1_phys_0_eng_2_type".into(), 61.0),
            ("pid_2_luid_0x0_0x1_phys_0_eng_2_type".into(), 42.0),
        ];
        assert_eq!(busiest(&ok, ""), Some(100));
    }

    #[test]
    fn selects_busiest_engine_on_one_adapter_and_omits_unavailable_gpu() {
        let adapter = "luid_0x00000000_0x00000001";
        let values = [
            (format!("pid_1_{adapter}_phys_0_eng_1_engtype_3d"), 25.0),
            (format!("pid_2_{adapter}_phys_0_eng_1_engtype_3d"), 20.0),
            (format!("pid_3_{adapter}_phys_0_eng_0_engtype_copy"), 40.0),
            (format!("pid_4_{adapter}_phys_0_eng_1_engtype_3d"), f64::NAN),
            (
                "pid_5_luid_0x00000000_0x00000002_phys_0_eng_0_engtype_3d".into(),
                90.0,
            ),
        ];
        assert_eq!(busiest(&values, adapter), Some(45));
        assert_eq!(busiest(&values, ""), Some(90));
        assert_eq!(busiest(&[], adapter), None);
        assert_eq!(busiest(&values[3..], adapter), None);
    }
}
