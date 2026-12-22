use super::*;
use serde_json::json;

fn fixture() -> Value {
    json!({"mode":"ask","context_pct":9,"resources":{"cpu":12,"ram":46,"gpu":8,"vram":31}})
}

fn styled(row: &Row, text: &str, ink: Ink) {
    assert!(
        row.spans
            .iter()
            .any(|s| s.ink == ink && s.text.contains(text)),
        "{text:?} expected {ink:?} in {:?}",
        row.spans
    );
}

#[test]
fn classic_footer_tightens_spacing_and_hint_before_removing_readings() {
    let data = fixture();
    for w in [80, 48, 40, 32, 40, 48, 80] {
        let row = footer(&data, w, false, None);
        let text = row.text();
        assert_eq!(row.width, w);
        assert!(text.starts_with("Ask"));
        let expected = match w {
            80 => "Ask (SHIFT+TAB to cycle) CTX 9% CPU 12% RAM 46% GPU 8% VRAM 31%",
            48 => "Ask CTX 9% CPU 12% RAM 46% GPU 8% VRAM 31%",
            40 => "Ask CTX 9% CPU 12% RAM 46% GPU 8%",
            _ => "Ask CTX 9% CPU 12% RAM 46%",
        };
        assert_eq!(
            text.split_whitespace().collect::<Vec<_>>().join(" "),
            expected
        );
        assert!(text.ends_with('%'));
    }
    let data = json!({"mode":"auto_edit","context_pct":100,"resources":{"cpu":100,"ram":100,"gpu":100,"vram":100}});
    let text = footer(&data, 80, false, None).text();
    assert!(
        text.starts_with("Auto-accept edits (SHIFT+TAB)") && text.ends_with("VRAM 100%"),
        "{text}"
    );
}

#[test]
fn controls_are_undimmed_and_explanations_are_dim() {
    let mut data = fixture();
    let row = footer(&data, 80, false, None);
    styled(&row, "SHIFT+TAB", Ink::Plain);
    styled(&row, "to cycle", Ink::Muted);
    data["ptt_recording"] = json!(true);
    let row = footer(
        &data,
        135,
        false,
        Some("ENTER steer · CTRL+ENTER send now · CTRL+Q queue"),
    );
    for key in ["ESC", "CTRL+G", "ENTER", "CTRL+ENTER", "CTRL+Q"] {
        styled(&row, key, Ink::Plain);
    }
    for explanation in ["interrupt", "stop", "steer", "send now", "queue"] {
        styled(&row, explanation, Ink::Muted);
    }
    let row = footer(&data, 80, true, None);
    styled(&row, "CTRL+C", Ink::Plain);
    styled(&row, "exit", Ink::Muted);
}

#[test]
fn busy_and_recording_keep_permission_interrupt_and_context_first() {
    let mut data = fixture();
    data["ptt_recording"] = json!(true);
    for width in 1..=160 {
        let row = footer(
            &data,
            width,
            false,
            Some("ENTER queue · CTRL+ENTER send now"),
        );
        assert!(row.width <= width);
        let text = row.text();
        if width >= 11 {
            for part in ["Ask", "REC", "ESC"] {
                assert!(text.contains(part), "{width} {text}");
            }
        }
        if width >= 18 {
            assert!(text.contains("CTX 9%"), "{width} {text}");
        }
        if width >= 80 {
            assert!(text.contains("VRAM 31%"), "{width} {text}");
        }
        assert!(!text.contains('…'), "{width} {text}");
    }
}

#[test]
fn threshold_colours_cover_only_the_reading_in_footer_and_status() {
    for (pct, ink) in [
        (79, Ink::Muted),
        (80, Ink::Warn),
        (99, Ink::Warn),
        (100, Ink::Error),
    ] {
        let data = json!({"mode":"ask","context_pct":pct,"resources":{"cpu":pct,"ram":{"used_gb":pct,"total_gb":100,"percent":pct},"gpu":null,"vram":101}});
        let row = footer(&data, 120, false, None);
        let text = row.text();
        assert!(!text.contains("GPU") && !text.contains("VRAM"));
        for label in ["CTX", "CPU", "RAM"] {
            styled(&row, label, Ink::Plain);
        }
        let full = format!("{pct}/100 GB ({pct}%)");
        styled(&row, &full, ink);
        assert_eq!(
            row.spans
                .iter()
                .filter(|s| s.text == format!("{pct}%") && s.ink == ink)
                .count(),
            2
        );
        let status = panel(&data, 0, 80);
        let ram = status.iter().find(|r| r.text().contains(&full)).unwrap();
        styled(ram, &full, ink);
        styled(ram, "RAM", Ink::Muted);
    }
}

#[test]
fn status_aligns_pairs_stacks_paths_and_reports_service_state() {
    let mut data = json!({"session_id":"s-12","title":"Example","time_format":"24h","folder":"work/long-parent-folder/資料/project","spotify_linked":false});
    let rows = panel(&data, 0, 31);
    let lines = rows.iter().map(Row::text).collect::<Vec<_>>();
    let column = |s: &str| lines.iter().find_map(|l| l.find(s)).unwrap();
    for value in ["Example", "24h", "Disconnected"] {
        assert_eq!(column(value), column("s-12"));
    }
    assert!(lines.iter().any(|l| l.trim() == "Project"), "{lines:?}");
    assert!(
        lines
            .iter()
            .map(|s| s.trim())
            .collect::<String>()
            .contains("work/long-parent-folder/資料/project")
    );
    for (state, label) in [(json!(true), "Connected"), (Value::Null, "Unknown")] {
        data["spotify_linked"] = state;
        assert!(
            panel(&data, 0, 40)
                .iter()
                .any(|r| r.text().contains("Spotify") && r.text().contains(label))
        );
    }
}

fn usage() -> Value {
    json!({"usage":{"tier":"T1","paused":true,
        "five_hours":{"used":1,"limit":1000000,"resets_at":1800000000.5},
        "week":{"used":8000000,"limit":10000000,"resets":1800000000},
        "upload":{"used":1000,"limit":1000000},"download":{"used":1000000000,"limit":null}}})
}

#[test]
fn fractional_usage_and_decimal_units_fit_without_orphaned_tokens() {
    let rows = panel(&usage(), 2, 31);
    let lines = rows.iter().map(Row::text).collect::<Vec<_>>();
    assert!(rows.iter().all(|r| r.width <= 31));
    let text = lines.join("\n");
    for part in [
        "Paused",
        "▏",
        "<1% used",
        "80% used",
        "1.0 KB",
        "1.0 MB",
        "1.00 GB",
        "Unlimited",
    ] {
        assert!(text.contains(part), "{part} in {text}");
    }
    assert_eq!(text.matches("Resets").count(), 2, "{text}");
    assert!(!lines.iter().any(|l| l.trim() == "tokens"));
    let mut plain = usage();
    plain["plain"] = json!(true);
    let text = panel(&plain, 2, 80)
        .iter()
        .map(Row::text)
        .collect::<Vec<_>>()
        .join("\n");
    assert!(!text.contains(['█', '░', '▏']) && text.contains("80% used"));
}

#[test]
fn missing_and_invalid_usage_are_distinct_from_unlimited() {
    let data = json!({"usage":{"week":{"used":2,"limit":"oops"},"download":{"used":7,"limit":0}}});
    let text = panel(&data, 2, 40)
        .iter()
        .map(Row::text)
        .collect::<Vec<_>>()
        .join("\n");
    assert_eq!(text.matches("Unavailable").count(), 2, "{text}");
    assert_eq!(text.matches("Unlimited").count(), 1);
    assert!(text.contains("Hourly transfers"));
    assert!(!text.contains("Uploads"));
}

#[test]
fn short_usage_view_starts_with_a_labeled_metric() {
    let mut config = crate::menu::Config::new(2);
    let page = config.draw(&usage(), 40, 3);
    assert!(
        page.iter().any(|row| row.text().contains("Five hours")
            && (row.text().contains('%') || row.text().contains("tokens"))),
        "{page:?}"
    );
}

#[test]
fn active_controls_do_not_disappear_as_the_terminal_grows() {
    let data = fixture();
    let mut shown = vec![];
    for width in 1..=150 {
        let text = footer(
            &data,
            width,
            false,
            Some("ENTER steer · CTRL+ENTER send now · CTRL+Q queue"),
        )
        .text();
        for key in ["ESC", "ENTER steer", "CTRL+ENTER send now", "CTRL+Q queue"] {
            if text.contains(key) && !shown.contains(&key) {
                shown.push(key);
            }
        }
        for key in &shown {
            assert!(text.contains(key), "{key} vanished at {width} in {text}");
        }
        if width >= 27 {
            assert!(
                text.contains("ENTER steer") && text.contains("CTX 9%"),
                "{text}"
            );
        }
    }
    assert_eq!(shown.len(), 4);
}

#[test]
fn readings_share_one_gap_and_stay_right_aligned_as_digits_change() {
    let mut data = fixture();
    for pct in [9, 10, 99, 100] {
        data["resources"]["gpu"] = json!(pct);
        for w in [120, 48, 45, 40, 80] {
            let row = footer(&data, w, false, None);
            let line = row.text();
            assert_eq!(row.width, w);
            assert!(line.ends_with('%'));
            let gap = if w >= 48 { "  " } else { " " };
            if w >= 48 {
                assert!(
                    line.ends_with(&format!(
                        "CTX 9%{gap}CPU 12%{gap}RAM 46%{gap}GPU {pct}%{gap}VRAM 31%"
                    )),
                    "{line}"
                );
            }
            let group = &line[line.find("CTX").unwrap()..];
            assert!(!group.contains("   "));
            assert!(!group.contains("%  ") || !group.replace("%  ", "").contains("% "));
        }
    }
    data["resources"]["scope"] = json!("WSL");
    data["resources"]["ram"] = json!({"percent":50,"used_gb":8,"total_gb":16});
    data["ptt_recording"] = json!(true);
    let line = footer(&data, 160, false, Some("ENTER queue")).text();
    assert!(line.contains("REC") && line.contains("ESC"));
    assert!(
        line.ends_with("CTX 9%  WSL CPU 12%  WSL RAM 8/16 GB (50%)  WSL GPU 100%  WSL VRAM 31%"),
        "{line}"
    );
}

#[test]
fn usage_offset_counts_complete_metrics_and_keeps_each_label_visible() {
    let data = usage();
    for w in [31, 40, 80] {
        for (index, label) in ["Five hours", "Weekly", "Uploads", "Downloads"]
            .into_iter()
            .enumerate()
        {
            for height in 1..=14 {
                let (rows, visible, total) = usage_page(&data, w, height, index);
                assert!(rows.len() <= height && rows.iter().all(|r| r.width <= w));
                assert_eq!(total, 4);
                let lines = rows.iter().map(Row::text).collect::<Vec<_>>();
                let text = lines.join("\n");
                assert!(text.contains(label), "{text}");
                assert_eq!(
                    visible,
                    ["Five hours", "Weekly", "Uploads", "Downloads"]
                        .iter()
                        .filter(|s| text.contains(**s))
                        .count()
                );
                assert!(!lines.iter().any(|s| s.trim() == "tokens"));
                if index >= 2 {
                    assert!(!text.contains("Token usage"), "{text}");
                }
            }
        }
    }
}

#[test]
fn footer_stays_in_bounds_with_wide_voice_and_mode_indicators() {
    for &(mode, ..) in &MODES {
        let data = json!({"mode":mode,"context_pct":100,"resources":{"cpu":100,"ram":{"used_gb":2,"total_gb":2,"percent":100}},"shell_allowed":true,"voice":"音声","branch":"資料","folder":"作業","ci":"passing","tests":"25 passed"});
        for width in 1..160 {
            for (exit, busy) in [(false, None), (true, None), (false, Some("12s · step 2"))] {
                let row = footer(&data, width, exit, busy);
                assert_eq!(row.width, cells(&row.text()));
                assert!(row.width <= width, "{width} {:?}", row.text());
                if mode == "read_only" {
                    assert!(!row.text().contains("SHIFT+TAB"));
                }
            }
        }
    }
}

#[test]
fn compact_usage_aligns_amounts_and_uses_one_bar_scale() {
    let rows = usage_page(&usage(), 31, 14, 0).0;
    let lines = rows.iter().map(Row::text).collect::<Vec<_>>();
    let column = |s: &str| {
        lines
            .iter()
            .find_map(|l| l.find(s).map(|p| cells(&l[..p])))
            .unwrap()
    };
    for amount in ["8.00M /", "1.0 KB /", "1.00 GB"] {
        assert_eq!(column(amount), column("1 /"), "{lines:?}");
    }
    assert_eq!(column("80%"), column("<1%"));
    assert!(lines.iter().any(|l| l.contains("T1")), "{lines:?}");
    let weekly = rows.iter().find(|r| r.text().contains("80%")).unwrap();
    styled(weekly, "80%", Ink::Warn);
    styled(weekly, "used", Ink::Muted);
    styled(weekly, "Weekly", Ink::Bold);
}

#[test]
fn usage_full_percent_and_minimum_nonzero_fill_match_the_reference() {
    let data =
        json!({"usage":{"five_hours":{"used":1,"limit":1},"week":{"used":1,"limit":999999999}}});
    let (rows, visible, total) = usage_page(&data, 80, 20, 0);
    assert_eq!((visible, total), (2, 2));
    let full = rows.iter().find(|r| r.text().contains("100%")).unwrap();
    styled(full, "100%", Ink::Error);
    assert!(!full.text().contains('░'));
    let tiny = rows.iter().find(|r| r.text().contains("<1%")).unwrap();
    styled(tiny, "<1%", Ink::Plain);
    assert_eq!(tiny.text().matches('▏').count(), 1);
    assert!(!tiny.text().contains('█'));
}

#[test]
fn desktop_footer_groups_readings() {
    let text = footer(&fixture(), 120, false, None).text();
    assert!(
        text.ends_with("CTX 9%  CPU 12%  RAM 46%  GPU 8%  VRAM 31%"),
        "{text}"
    );
}

#[test]
fn desktop_usage_aligns_values_and_separates_groups() {
    let lines = usage_page(&usage(), 100, 22, 0)
        .0
        .iter()
        .map(Row::text)
        .collect::<Vec<_>>();
    assert_eq!(lines[1], "");
    assert_eq!(lines[2].find("1 /"), Some(54));
    assert_eq!(cells(lines[3].split("<1%").next().unwrap()), 54);
    assert!(
        lines
            .iter()
            .any(|s| s.contains("Hourly transfers (cloud workspace)"))
    );
    assert_eq!(lines.last().unwrap(), "  Unlimited");
}

#[test]
fn resets_and_replies_read_as_on_the_page() {
    let shared: Value =
        serde_json::from_str(include_str!("../../../contracts/cases/words.json")).unwrap();
    for case in shared["reset"].as_array().unwrap() {
        let at = |name: &str| {
            let moment: jiff::Timestamp = case[name].as_str().unwrap().parse().unwrap();
            moment.to_zoned_datetime(jiff::tz::TimeZone::UTC)
        };
        let said = reset_at(&at("resets"), &at("now"), case["clock"].as_str().unwrap());
        assert_eq!(said, case["text"]);
    }
    for case in shared["reply"].as_array().unwrap() {
        let ended =
            json!({"elapsed":case["seconds"], "tps":case["tokens_per_second"], "clock":"12:15"});
        let said = crate::history::timing(&ended, std::time::Duration::ZERO, None);
        assert_eq!(said, format!("{} · 12:15", case["text"].as_str().unwrap()));
    }
}

#[test]
fn today_reset_only_shows_the_local_clock() {
    let now = jiff::ZonedDateTime::now();
    assert_eq!(
        reset_time(&json!({"resets":now.timestamp().as_second()}), "24h")
            .unwrap()
            .text(),
        format!("Resets {}", clock(now.hour(), now.minute(), "24h"))
    );
}

#[test]
fn status_paths_keep_the_value_column_on_desktop() {
    let data = json!({"folder": "long-path/".repeat(14)});
    let lines = panel(&data, 0, 80);
    let project = lines
        .iter()
        .position(|r| r.text().contains("Project"))
        .unwrap();
    assert!(
        lines[project]
            .text()
            .starts_with("  Project             long-path")
    );
    assert_eq!(
        lines[project + 1].text().find(|c: char| !c.is_whitespace()),
        Some(22)
    );
}

#[test]
fn owner_windows_show_counts_and_neutral_tracks_without_resets() {
    let mut data = json!({"usage":{"tier":"T0"}});
    for key in ["five_hours", "week", "upload", "download"] {
        data["usage"][key] = json!({"used":42,"limit":null,"resets_at":1800000000});
    }
    for width in [60, 80, 120] {
        let (rows, visible, _) = usage_page(&data, width, 18, 0);
        let lines = rows.iter().map(Row::text).collect::<Vec<_>>();
        assert_eq!(visible, 4);
        assert_eq!(
            lines
                .iter()
                .filter(|l| l.contains('░') && l.ends_with("  Unlimited"))
                .count(),
            4
        );
        assert!(rows.iter().all(|r| {
            r.width <= width
                && r.spans
                    .iter()
                    .all(|s| !matches!(s.ink, Ink::Warn | Ink::Danger))
        }));
        let column = |v: &str| {
            lines
                .iter()
                .find_map(|s| s.split_once(v).map(|p| cells(p.0)))
                .unwrap()
        };
        assert_eq!(column("42"), column("Unlimited"));
        assert_eq!(lines.iter().filter(|l| l.contains("42")).count(), 4);
        assert!(!lines.join("").contains(['∞', '█', '%']));
        assert!(!lines.join("").contains("Resets"));
    }
}

#[test]
fn a_limit_is_marked_from_the_share_the_server_warns_at() {
    let ink = |warn_at: Value, used: u64| {
        let week = json!({"used":used, "limit":1000});
        let data = json!({"usage":{"week":week, "warn_at":warn_at}});
        let rows = window(&data, "week", "Weekly", false, 60, false);
        let mut spans = rows.iter().flat_map(|row| &row.spans);
        spans.find(|span| span.text.contains('%')).unwrap().ink
    };
    assert!(ink(json!(0.5), 500) == Ink::Warn);
    assert!(ink(json!(0.9), 850) == Ink::Plain);
    assert!(ink(Value::Null, 850) == Ink::Warn);
    assert!(ink(json!(0.9), 1000) == Ink::Error);
}

#[test]
fn one_unlimited_token_uses_the_singular() {
    let data = json!({"usage":{"five_hours":{"used":1,"limit":null}}});
    let rows = usage_page(&data, 60, 18, 0).0;
    assert!(rows.iter().any(|row| row.text().ends_with("1 token")));
}

#[test]
fn narrow_usage_keeps_the_tier_and_pause_warning() {
    for width in 31..=45 {
        let rows = usage_page(&usage(), width, 14, 0).0;
        let text = rows.iter().map(Row::text).collect::<String>();
        assert!(
            text.contains("Paused") && text.contains("T1"),
            "{width}: {text}"
        );
    }
}

#[test]
fn short_usage_keeps_pause_warning_inline() {
    let rows = usage_page(&usage(), 40, 3, 0).0;
    assert!(rows[0].text().contains("Paused"));
}
