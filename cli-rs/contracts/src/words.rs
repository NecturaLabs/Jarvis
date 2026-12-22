//! How the client words numbers, sizes and times. `contracts/cases/words.json` holds the server and
//! the web page to the same words.

/// A count of tokens: "842", "12.3k", "1.20M".
pub fn tokens(count: u64) -> String {
    let n = count as f64;
    match count {
        1_000_000.. => format!("{:.2}M", n / 1e6),
        1_000.. => format!("{:.1}k", n / 1e3),
        _ => count.to_string(),
    }
}

/// A number of bytes: "512 B", "1.2 KB", "16.8 MB", "5.37 GB".
pub fn bytes(count: u64) -> String {
    let n = count as f64;
    match count {
        1_000_000_000.. => format!("{:.2} GB", n / 1e9),
        1_000_000.. => format!("{:.1} MB", n / 1e6),
        1_000.. => format!("{:.1} KB", n / 1e3),
        _ => format!("{count} B"),
    }
}

/// Bytes as lowercase hexadecimal, such as a digest: "00ff".
pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

/// How much of a limit is used, in percent: "<1%", "33%", "120%".
pub fn used(percent: f64) -> String {
    if percent > 0. && percent < 1. {
        "<1%".into()
    } else {
        format!("{percent:.0}%")
    }
}

/// A time of day: "6:40 PM", or "18:40" on a 24-hour clock.
pub fn clock(hour: i8, minute: i8, day_clock: bool) -> String {
    if day_clock {
        return format!("{hour:02}:{minute:02}");
    }
    let half = if hour >= 12 { "PM" } else { "AM" };
    format!("{}:{minute:02} {half}", (hour + 11) % 12 + 1)
}

/// When a limit starts again, `days` from today: the time alone today, after its weekday within a
/// week, and after its date later.
pub fn reset(days: i64, weekday: &str, date: &str, clock: &str) -> String {
    match days {
        0 => clock.to_owned(),
        1..=6 => format!("{weekday} {clock}"),
        _ => format!("{date} {clock}"),
    }
}

/// How long something took: "42s", "1m 3s", "1h 2m 3s".
pub fn duration(seconds: u64) -> String {
    let (hours, minutes, rest) = (seconds / 3600, seconds / 60 % 60, seconds % 60);
    match (hours, minutes) {
        (0, 0) => format!("{rest}s"),
        (0, _) => format!("{minutes}m {rest}s"),
        _ => format!("{hours}h {minutes}m {rest}s"),
    }
}

/// How fast a reply was written: "81 TPS".
pub fn speed(tokens_per_second: f64) -> String {
    format!("{} TPS", tokens_per_second.round().max(1.))
}

#[test]
fn numbers_and_sizes_read_as_on_the_page() {
    let shared: serde_json::Value =
        serde_json::from_str(include_str!("../../../contracts/cases/words.json")).unwrap();
    let pairs = |name: &str| shared[name].as_array().unwrap().clone();
    for (name, words) in [("tokens", tokens as fn(u64) -> String), ("bytes", bytes)] {
        for case in pairs(name) {
            assert_eq!(words(case[0].as_u64().unwrap()), case[1], "{name}");
        }
    }
    for case in pairs("used") {
        let share = case[0].as_f64().unwrap() / case[1].as_f64().unwrap();
        assert_eq!(used(share * 100.), case[2]);
    }
}

#[test]
fn bytes_are_two_lowercase_digits_each() {
    assert_eq!(hex(&[0x00, 0x0f, 0xa0, 0xff]), "000fa0ff");
}
