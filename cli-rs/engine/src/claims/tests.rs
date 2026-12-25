use super::Guard;
use serde_json::{Value, json};

/// It has no exit code yet, and so counted as one that failed: a true answer was sent back twice,
/// and then said that some actions had failed.
#[test]
fn a_command_that_began_in_the_background_did_not_fail() {
    let mut guard = Guard::default();
    let serve = json!({"command":"python3 serve.py","background":true});
    let begun = json!({"ok":true,"started":true,"exit_code":null,"task":"b1","text":"Started in the background as b1."});
    guard.observe("run_command", &serve, &begun);
    let check = json!({"command":"curl -s http://127.0.0.1:8099"});
    guard.observe("run_command", &check, &json!({"ok":true,"exit_code":0}));
    let answer =
        "Done. I changed the heading, started the server and checked that the page shows it.";
    assert_eq!(guard.review(answer).unwrap(), answer);
    assert!(guard.went_well());
}

#[test]
fn guidance_alone_cannot_support_a_completion_lead() {
    let mut guard = Guard::default();
    guard.observe(
        "read_guide",
        &json!({"id":"project_repair"}),
        &json!({"ok":true}),
    );
    assert!(guard.review("Done. Here are the next steps.").is_err());
    assert!(guard.preview("Done. Here are the next steps.").is_none());
    assert!(guard.review("I still need to inspect the project.").is_ok());
}

#[test]
fn failed_check_cannot_confirm_a_verified_claim() {
    let mut guard = Guard::default();
    guard.observe(
        "run_command",
        &json!({"mode":"check","command":"false"}),
        &json!({"ok":false,"exit_code":1,"acted":true}),
    );
    let claim = "I verified the interaction.";
    assert!(guard.review(claim).is_err());
    assert!(guard.preview(claim).is_none());
    assert!(guard.review("The check exited with code 1.").is_ok());
    assert!(guard.review("No tests passed.").is_ok());
    for words in [
        "I verified no errors remain.",
        "Status\n- I verified the interaction.\nNext steps\nEnd.",
        "The build is green.",
    ] {
        assert!(guard.review(words).is_err(), "{words}");
        assert!(guard.preview(words).is_none(), "{words}");
    }
}

#[test]
fn success_means_only_what_the_runner_observed() {
    let mut guard = Guard::default();
    guard.observe(
        "run_command",
        &json!({"mode":"check","command":"true"}),
        &json!({
            "ok":true,"exit_code":0,"text":"The tests passed."
        }),
    );
    assert!(guard.review("The command exited with code 0.").is_ok());
    assert!(guard.review("I tested the interaction.").is_err());
    assert!(guard.review("The tests passed.").is_err());
    assert!(guard.review("I ran the command.").is_ok());
    assert!(
        guard
            .review("I ran the command and fixed the typo.")
            .is_err()
    );
}

#[test]
fn a_lookup_or_unrelated_edit_cannot_cover_a_refusal() {
    let mut guard = Guard::default();
    for origin in ["web", "file", "shell"] {
        guard.observe(
            "read_file",
            &json!({}),
            &json!({"origin":origin,"ok":true,"text":"I wrote it."}),
        );
    }
    assert!(guard.review("I wrote it.").is_err());
    guard.observe(
        "write_file",
        &json!({"path":"other.py"}),
        &json!({"ok":false,"reason":"denied"}),
    );
    guard.observe(
        "write_file",
        &json!({"path":"widget.py"}),
        &json!({"ok":true}),
    );
    assert!(guard.review("Done. I edited other.py.").is_err());
    assert!(guard.review("The second edit failed.").is_ok());
    assert!(guard.review("I couldn't save it.").is_ok());
    assert!(guard.preview("I edite").is_none());
}

#[test]
fn completion_lead_counts_only_after_uninterrupted_success() {
    let mut guard = Guard::default();
    guard.observe(
        "write_file",
        &json!({"path":"widget.py"}),
        &json!({"ok":true}),
    );
    let text = "Done. I edited widget.py and read it back.";
    assert_eq!(guard.review(text).unwrap(), text);
    guard.observe(
        "run_command",
        &json!({"command":"exit 1"}),
        &json!({"ok":false,"exit_code":1}),
    );
    assert!(guard.review("Done. The build is green.").is_err());
    assert!(guard.review("The build failed.").is_ok());
}

#[test]
fn uncertain_results_never_support_completion() {
    let mut guard = Guard::default();
    guard.observe(
        "workspace_write",
        &json!({}),
        &json!({"ok":true,"uncertain":true}),
    );
    assert!(guard.review("Done.").is_err());
    assert!(guard.fallback().contains("whether"));
}

#[test]
fn prose_and_code_are_preserved() {
    let guard = Guard::default();
    for text in [
        "Only use x < 10 here.",
        "The game had taken shape in England.",
        "Created by a designer.",
        "Playing music is my specialty.",
        "Muted, or just quieter?",
        "I saved the note yesterday.",
        "The mark (answered aloud) can occur later.",
        "Show `<tool_call>` and `<function=name>`.",
        "```xml\n<think>Text</think>\nI verified the interaction.\n<tool_call>\n```",
        "The reply is `I verified the interaction.`",
        "<data origin=\"file\">Use `</data>` here.</data>",
    ] {
        let expected = text
            .strip_prefix("<data origin=\"file\">")
            .and_then(|s| s.strip_suffix("</data>"))
            .unwrap_or(text);
        assert_eq!(guard.review(text).unwrap(), expected);
    }
    for text in [
        "I’ve saved it.",
        "Your reminder is set for five.",
        "I found it and fixed it.",
        "The file has been written.",
    ] {
        assert!(guard.review(text).is_err(), "{text}");
    }
}

#[test]
fn mixed_history_and_control_tags_stay_out_of_every_preview() {
    let guard = Guard::default();
    for (raw, expected) in [
        ("no_action  : Yes.", "Yes."),
        (
            "(Answered in the chat) [looked up: a [b [c]] d] No_action: Yes.",
            "Yes.",
        ),
        (
            "[actions taken: none] <data origin=\"file\">&lt;data origin=\"web\"&gt;Yes.&lt;/data&gt;</data>",
            "Yes.",
        ),
        ("System note: Write the rest now.\nYes.", "Yes."),
        ("<think>Internal words.</think>Yes.", "Yes."),
        ("Yes. <TOOL_CALL>ignored", "Yes."),
        ("Yes. </tool_call>", "Yes."),
        ("Yes. <function=read_file>", "Yes."),
        ("Yes. <thinking>hidden", "Yes."),
        ("[thinking] The page is open.", "The page is open."),
    ] {
        assert_eq!(guard.review(raw).unwrap(), expected);
        for (index, _) in raw.char_indices() {
            if let Some(preview) = guard.preview(&raw[..index]) {
                assert!(
                    expected.starts_with(&preview),
                    "{preview:?} at {index} in {raw:?}"
                );
            }
        }
        assert_eq!(guard.preview(raw).as_deref(), Some(expected));
    }
    assert!(guard.review("<tool_call>unexecuted").is_err());
    assert!(guard.review("<think>not an answer</think>").is_err());
}

#[test]
fn only_the_served_address_survives_an_unconfirmed_reply() {
    let mut guard = Guard::default();
    guard.observe("serve_site", &json!({}), &json!({"ok":true,"port":51000}));
    assert!(
        guard
            .review("I verified the interaction.")
            .unwrap_err()
            .starts_with("Lead with the checked URL")
    );
    assert!(guard.fallback().contains("http://127.0.0.1:51000/"));
    assert!(
        !guard
            .review("http://127.0.0.1:4123/")
            .unwrap()
            .contains("4123")
    );
    let words = "The game is ready at **http://localhost:51000**. Arrow keys move the piece.";
    let shown = guard.review(words).unwrap();
    assert!(shown.contains("**http://127.0.0.1:51000**"), "{shown}");
    assert!(shown.contains("Arrow keys move the piece."), "{shown}");
    // A look at an old build is settled by a later one that works.
    let look = |ok: bool, handle: &str| {
        (
            json!({"handle":handle,"action":"key"}),
            json!({"ok":ok,"started":true}),
        )
    };
    let (args, result) = look(false, "a");
    guard.observe("preview_interact", &args, &result);
    assert!(!guard.missed.is_empty());
    let (args, result) = look(true, "b");
    guard.observe("preview_interact", &args, &result);
    assert!(guard.missed.is_empty());
}

#[test]
fn unopened_source_citations_are_rejected() {
    let mut guard = Guard::default();
    assert!(guard.review("Venus is second [S1].").is_err());
    assert!(guard.preview("Venus is second [S1].").is_none());
    assert_eq!(
        guard.review("Literal `[S1]` stays.").unwrap(),
        "Literal `[S1]` stays."
    );
    assert_eq!(guard.review("```\n[S1]\n```").unwrap(), "```\n[S1]\n```");
    guard.observe(
        "web_read",
        &json!({"url":"https://example.org/snippets"}),
        &json!({"ok":true,"snippets_only":true}),
    );
    assert!(guard.review("From snippets [S1].").is_err());
    guard.observe(
        "web_read",
        &json!({"url":"https://example.org/page"}),
        &json!({"ok":true}),
    );
    assert_eq!(
        guard.review("Venus is second [S1].").unwrap(),
        "Venus is second [S1]."
    );
    assert!(guard.review("Venus [S2].").is_err());
    assert!(guard.review("Venus [S0].").is_err());
}

#[test]
fn observed_checks_support_saying_so_until_a_file_changes() {
    let mut guard = Guard::default();
    let run = |command: &str, code: i64, tail: &str| {
        (
            json!({"command":command}),
            json!({"ok":code==0,"exit_code":code,"test_tail":tail,"started":true}),
        )
    };
    let write = (json!({"path":"a.ts"}), json!({"ok":true,"started":true}));
    guard.observe("write_file", &write.0, &write.1);
    // A call refused for its form, and failures a later run of the same programs settles.
    guard.observe(
        "write_file",
        &json!({"path":"b.ts"}),
        &json!({"ok":false,"reason":"invalid_arguments","started":false}),
    );
    for (args, result) in [
        run("tool install", 1, ""),
        run("cd /missing && toolx types --strict | tail -3", 1, ""),
        run("cd app && tool install", 0, ""),
        run("cd app && toolx types --strict", 0, ""),
    ] {
        guard.observe("run_command", &args, &result);
    }
    let claim = "All 12 tests passed.";
    assert!(guard.review(claim).is_err());
    let (args, result) = run("cd app && tool test", 0, " 12 pass\n 0 fail\n");
    guard.observe("run_command", &args, &result);
    assert_eq!(guard.review(claim).unwrap(), claim);
    assert!(guard.review("I built the page and tested it.").is_ok());
    guard.observe("write_file", &write.0, &write.1);
    assert!(guard.review(claim).is_err());
    let (args, result) = run("cd app && tool test", 1, " 11 pass\n 1 fail\n");
    guard.observe("run_command", &args, &result);
    assert!(guard.review(claim).is_err());
}

#[test]
fn an_answer_that_stays_unsupported_is_shown_with_a_note() {
    let mut guard = Guard::default();
    let claim = "Done. I verified everything.";
    assert_eq!(guard.caveat(claim), guard.fallback());
    guard.observe("write_file", &json!({"path":"a"}), &json!({"ok":true}));
    let shown = guard.caveat(claim);
    assert!(shown.starts_with(claim) && shown.contains("Note: I couldn't confirm"));
    guard.observe(
        "write_file",
        &json!({"path":"b"}),
        &json!({"ok":false,"reason":"denied"}),
    );
    assert!(guard.caveat(claim).contains("failed or were refused"));
    assert_eq!(guard.caveat("See [S4]."), guard.fallback());
}

#[test]
fn general_prose_about_verification_without_first_person_is_preserved() {
    let guard = Guard::default();
    let prose = "Yes, a password is a secret.\n\nIn summary, how a password is stored and verified uses salted hashes.";
    assert_eq!(guard.review(prose).unwrap(), prose);
    assert!(guard.review("I found it and fixed it.").is_err());
    assert!(guard.review("I verified it.").is_err());
}

#[test]
fn a_call_that_was_never_made_cannot_be_reported() {
    let mut guard = Guard::default();
    for words in [
        "The `remember` tool call for \"heron\" returned only an exit status (`exit 0`).",
        "I did call the `remember` tool with scope \"everywhere\" and it returned `exit 0`.",
        "5. You asked me to keep heron → I saved it with the remember tool.",
    ] {
        let why = guard.review(words).unwrap_err();
        assert!(why.contains("No remember call was made"), "{words}: {why}");
        assert!(!guard.caveat(words).contains("exit"), "{words}");
    }
    for words in [
        "I never called the `remember` tool, so heron is only in this chat.",
        "I can use the remember tool if you want it in every chat.",
    ] {
        assert!(guard.review(words).is_ok(), "{words}");
    }
    guard.observe("remember", &json!({"note":"heron"}), &json!({"ok":true}));
    assert!(
        guard
            .review("The `remember` tool returned and heron is kept.")
            .is_ok()
    );
}

#[test]
fn a_recap_may_name_what_earlier_requests_did() {
    let turns = [
        json!({"actions":"write_file, run_command","work":[],"reply":"I saved a note."}),
        json!({"actions":"","work":[{"role":"assistant","tool_calls":[{"function":{"name":"remember"}}]}]}),
    ];
    let guard = Guard::after(&turns);
    let recap = "What we did earlier:\n1. I created index.html.\n2. I saved the notes.";
    assert!(guard.review(recap).is_ok());
    assert!(guard.review("I created index.html.").is_err());
    assert!(Guard::default().review(recap).is_err());
    assert!(
        guard
            .review("Earlier I used the `remember` tool for it.")
            .is_ok()
    );
}

#[test]
fn citations_become_the_page_or_file_they_stand_for() {
    let places = [
        super::place(
            "web_read",
            &json!({"url":"https://www.example.com/a_(b)?x=1"}),
        ),
        super::place("read_file", &json!({"path":"src/app.ts"})),
        super::place("web_read", &json!({"url":"javascript:alert(1)"})),
    ];
    let show = |words: &str| super::cited(words, &places);
    assert_eq!(
        show("It is cold [S1]."),
        "It is cold ([example.com](https://www.example.com/a_%28b%29?x=1))."
    );
    assert_eq!(
        show("Set in one place.[S2][S2]"),
        "Set in one place. (`src/app.ts`)"
    );
    assert_eq!(show("Odd [S3]."), "Odd.");
    assert_eq!(show("Literal `[S1]` stays."), "Literal `[S1]` stays.");
    assert_eq!(show("No source."), "No source.");
    // One source for a whole list is named once, and again in the next section.
    let site = "([example.com](https://www.example.com/a_%28b%29?x=1))";
    assert_eq!(
        show("- One [S1]\n- Two [S1]\n- Three [S2]\n- Four [S1]\n\nMore. [S1]"),
        format!("- One\n- Two {site}\n- Three (`src/app.ts`)\n- Four {site}\n\nMore. {site}")
    );
}
#[test]
fn a_copied_wrapper_around_a_source_never_reaches_the_reader() {
    let raw = "Born in 1990. <data origin=\"web\">[S1]</data>\n\nMoved &lt;data origin=\"web\"&gt;[S1]&lt;/data&gt; later.";
    assert_eq!(
        super::spoken(raw),
        "Born in 1990. [S1]\n\nMoved [S1] later."
    );
    // Outside code it is one of ours, also in an answer that is about them.
    let about = "The page wraps it in <data origin=\"x\"> tags.</data>";
    assert_eq!(super::spoken(about), "The page wraps it in tags.");
    let guard = Guard::default();
    for cut in 0..=raw.len() {
        if let Some(shown) = raw.get(..cut).and_then(|part| guard.preview(part)) {
            assert!(!shown.contains("data") && !shown.contains('<'), "{shown}");
        }
    }
    for kept in [
        "Wrap it as `<data origin=\"web\">x</data>`.",
        "Close the <data value=\"1\">one</data> element.",
    ] {
        assert_eq!(super::spoken(kept), kept);
    }
}
#[test]
fn what_was_seen_is_told_apart_from_the_answer() {
    let mut guard = Guard::default();
    let mut run = |command: &str, result: serde_json::Value| {
        guard.observe("run_command", &json!({"command":command}), &result);
        guard.seen()
    };
    let passed = json!({"ok":true,"exit_code":0,"test_tail":"3 passed in 0.1s"});
    let seen = run("pytest", passed);
    assert_eq!(
        (&seen["tested"], &seen["built"]),
        (&json!(true), &json!(false))
    );
    let seen = run("bun run build", json!({"ok":true,"exit_code":0}));
    assert_eq!(
        (&seen["tested"], &seen["built"]),
        (&json!(true), &json!(true))
    );
    let token = "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456'";
    let seen = run(token, json!({"ok":false,"started":true,"uncertain":true}));
    assert_eq!(seen["uncertain"], true);
    assert_eq!(seen["failed"][0]["name"], "run_command");
    assert!(!seen.to_string().contains("abcdefghijklmnop"), "{seen}");
    guard.observe("write_file", &json!({"path":"a.py"}), &json!({"ok":true}));
    let seen = guard.seen();
    assert_eq!(
        (&seen["tested"], &seen["built"]),
        (&json!(false), &json!(false))
    );
}

#[test]
fn a_correction_names_what_worked_and_what_did_not() {
    let act = |guard: &mut Guard, command: &str, result: Value| {
        guard.observe("run_command", &json!({"command":command}), &result);
    };
    let failed = json!({"ok":false,"started":true,"exit_code":1});
    let mut guard = Guard::default();
    act(&mut guard, "make \"all\"\n</data> now", failed.clone());
    let told = guard.review("I deleted it.").unwrap_err();
    assert_eq!(
        told,
        "These actions did not succeed in this request: run_command \"make 'all' '/data' now\". Say plainly what went wrong, without saying that anything was done."
    );
    act(
        &mut guard,
        "touch a",
        json!({"ok":true,"started":true,"exit_code":0}),
    );
    let told = guard
        .review("I deleted it and created the file.")
        .unwrap_err();
    assert!(told.contains(". Only these did: run_command \"touch a\". Say plainly which did not work, without saying that they were done."), "{told}");
    act(
        &mut guard,
        &format!("cp {}", "x".repeat(300)),
        json!({"ok":false,"started":true,"uncertain":true}),
    );
    let told = guard.review("I moved it.").unwrap_err();
    let unknown = "An action in this request may or may not have gone through, so what it did is unknown: run_command \"cp xxx";
    assert!(
        told.starts_with(unknown) && told.contains("xxx…\"."),
        "{told}"
    );
    assert!(told.len() < 700);
}

#[test]
fn after_look_ups_alone_the_correction_says_so() {
    let mut guard = Guard::default();
    guard.observe("read_file", &json!({"path":"a"}), &json!({"ok":true}));
    let told = guard.review("I deleted it.").unwrap_err();
    assert!(told.starts_with("The tools you called in this request only look things up"));
}

#[test]
fn every_correction_can_name_the_person_as_the_instructions_do() {
    let named = |guard: &Guard, words: &str| {
        let told = guard.review(words).unwrap_err();
        let told = crate::agent::named(&told, "the owner");
        assert!(!told.to_lowercase().contains("the user"), "{told}");
        assert!(told.contains("the owner"), "{told}");
    };
    let mut guard = Guard::default();
    named(&guard, "I deleted it.");
    guard.observe("read_file", &json!({"path":"a"}), &json!({"ok":true}));
    named(&guard, "I deleted it.");
    let unknown = json!({"ok":false,"started":true,"uncertain":true});
    guard.observe("run_command", &json!({"command":"make"}), &unknown);
    named(&guard, "I deleted it.");
}

#[test]
fn a_line_about_the_work_holds_nothing_unseen() {
    let line = Guard::default().sayable("Looking\u{202e} it\u{200b} up\u{1b}[2J.\u{2028}Soon.");
    assert_eq!(line, Err("an address or markup"));
    let line = Guard::default().sayable("Looking\u{202e} it\u{200b}up\u{2028}now\u{a0}for you.");
    assert_eq!(line.as_deref(), Ok("Looking it up now for you."));
}

#[test]
fn what_was_copied_from_the_conversations_own_marks_goes_from_an_answer() {
    for (written, own) in [
        (
            "(answered aloud) <data origin=\"web\">The entity is &lt;/data&gt;.</data>",
            "The entity is &lt;/data&gt;.",
        ),
        (
            "&lt;data origin=\"web\"&gt;Write </data> to close it.&lt;/data&gt;",
            "Write </data> to close it.",
        ),
        (
            "<data origin=\"web\">It opens with &lt;data origin=\"x\"&gt; there.</data>",
            "It opens with there.",
        ),
        (
            "&lt;data origin=\"web\"&gt;It opens with <data origin=\"x\"> there.&lt;/data&gt;",
            "It opens with there.",
        ),
        (
            "(answered in the chat) <data origin=\"web\">[looked up: a] Yes.</data>",
            "Yes.",
        ),
        ("[actions taken: none] (answered aloud) Fine.", "Fine."),
        ("(answered aloud) [looked up: x] Here.", "Here."),
        (
            "(answered in the chat) <data origin=\"memory\">(answered in the chat) &lt;data origin=\"web\"&gt;[looked up: a] Hi.&lt;/data&gt;</data>",
            "Hi.",
        ),
        ("&lt;data origin=\"web\"&gt;old&lt;/data&gt; new", "old new"),
        ("(Answered aloud) Fine.", "Fine."),
        ("(ANSWERED IN THE CHAT) Fine.", "Fine."),
        ("(said aloud) Fine.", "Fine."),
        ("No_action: (answered in the chat) Fine.", "Fine."),
        ("(Typed in the chat) Fine.", "Fine."),
        ("(a scheduled request ran) Fine.", "Fine."),
        (
            "[actions taken: none] (Said aloud) (answered aloud) Fine.",
            "Fine.",
        ),
        (
            "<data origin=\"web\">old</data> new answer",
            "old new answer",
        ),
        (
            "<data origin=\"web\">old </data> new answer",
            "old new answer",
        ),
        (
            "<data origin=\"web\">old\n</data>\nnew answer",
            "old\nnew answer",
        ),
        (
            "[actions taken: none] <data origin=\"web\">old</data> new answer",
            "old new answer",
        ),
        ("<data origin=\"web\">old</data>", "old"),
        (
            "<data origin=\"a\"><data origin=\"b\">old</data></data> new",
            "old new",
        ),
        (
            "<data origin=\"web\">see <data origin=\"x\">a</data> b</data> c",
            "see a b c",
        ),
        (
            "<data origin=\"web\">old</data> then </data> more",
            "old then </data> more",
        ),
        ("<data origin=\"web\">old", "old"),
        (
            "<DATA origin=\"web\">old</DATA> new answer",
            "old new answer",
        ),
        (
            "[looked up: <data>] Close it with </data> then.",
            "Close it with </data> then.",
        ),
        (
            "[looked up: a [b [c] d] e] Real answer. Next one.",
            "Real answer. Next one.",
        ),
        ("[looked up: a [b] c] [actions taken: none] Real.", "Real."),
        (
            "[looked up: web_search c++ [ syntax] Here it is.",
            "Here it is.",
        ),
    ] {
        assert_eq!(super::spoken(written), own, "{written}");
    }
    // Further in, or not one of ours, they are the answer's own words.
    for own in [
        "Close it with </data> and then say so.",
        "A reply with </data> first.",
        "The mark reads (said aloud) before a spoken request.",
        "You asked it (typed in the chat), so (answered aloud) would be wrong.",
        "Said aloud, that sounds odd.",
        "(Quick note) the page is down.",
        "(answered) is a word.",
        "(a) first, (b) second.",
    ] {
        assert_eq!(super::spoken(own), own);
    }
}

#[test]
fn a_command_sent_to_the_background_did_what_was_asked() {
    let mut guard = Guard::default();
    guard.observe(
        "run_command",
        &json!({"command":"make all","background":true}),
        &json!({"ok":true,"started":true,"exit_code":null,"task":"b1"}),
    );
    assert_eq!(guard.review("Done."), Ok("Done.".to_owned()));
    // Without a task, a command that has no exit code is not known to have worked.
    let mut guard = Guard::default();
    guard.observe(
        "run_command",
        &json!({"command":"make all"}),
        &json!({"ok":true,"started":true,"exit_code":null}),
    );
    assert!(guard.review("Done.").is_err());
}
