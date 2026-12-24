//! Which words of an answer report a deed of Jarvis's, and how many.
use super::claimed_deeds;

/// Each reports a deed.
const REPORTS: [&str; 112] = [
    "Paused.",
    "Playback paused.",
    "Now playing jazz.",
    "I've queued three songs.",
    "Sure, skipping to the next track.",
    "Volume set to 40 percent.",
    "Okay. Shuffle is on.",
    "Done.",
    "I’ve saved it to your library.",
    "Sure thing, playing it now.",
    "You got it, skipping this one.",
    "No problem, paused.",
    "Playing Glass Harbor now.",
    "Here's some Night Circuit, playing now.",
    "I set the volume to thirty.",
    "I've set it to 30.",
    "I changed the volume to 40.",
    "I've lowered the volume.",
    "I've raised the volume to 60.",
    "I muted it.",
    "The volume is now at 20.",
    "I've put it on shuffle.",
    "Set it to thirty.",
    "Done, anything else?",
    "Paused, anything else?",
    "Playing it now, want more?",
    "I've set it to 30, is that okay?",
    "Muted.",
    "It's muted now.",
    "I turned shuffle on.",
    "I've turned on shuffle.",
    "I upped the volume.",
    "Sure — I muted it.",
    "\"I muted it.\"",
    "Done (anything else?)",
    "Paused (want more?)",
    "Done、anything else？",
    "Done，anything else?",
    "Sure — muted.",
    "Okay - paused it.",
    "Sure -- I muted it.",
    "Done ― anything else?",
    "Set to 30.",
    "It's set to 30.",
    "Sure — I found it, playing it now.",
    "Okay - found it, paused.",
    "Sure - muted, anything else?",
    "I've set it to what you asked, anything else?",
    "Playing Bohemian Rhapsody, which is by Queen, okay?",
    "Muted, until when you're back, okay?",
    "Will do, muted, anything else?",
    "Can do, muted, anything else?",
    "Sure - I paused it, playing next, skipping ahead.",
    "Okay - found it, playing it now, resuming from the start.",
    "I've opened Firefox on workspace 2.",
    "Opened Firefox.",
    "I wrote the file to Documents.",
    "I've created notes.md in Documents.",
    "I ran the command.",
    "I closed Steam.",
    "Killed it.",
    "I've launched Steam on workspace 3.",
    "I appended it to your notes.",
    "I've deleted it.",
    "Sent.",
    "I've written it to your notes.",
    "I've removed it.",
    "I've ended it.",
    "I found the bug in the page, so I patched it and then verified the page actually loads in a browser.",
    "I patched it.",
    "I fixed the bug.",
    "I've edited the file.",
    "I updated the config.",
    "I verified it loads in a browser.",
    "I've tested it.",
    "Found the typo and fixed it.",
    "Read the file, then I saved it.",
    "Reminder set for five.",
    "I've set a reminder for five.",
    "I scheduled it for five.",
    "Your reminder is scheduled for five.",
    "I've scheduled it to start at nine.",
    "Your backup is scheduled to start at nine.",
    "Scheduled.",
    "Cancelled the reminder.",
    "I cancelled it.",
    "Played it.",
    "I played it.",
    "I queued it a minute ago.",
    "Paused it earlier than planned.",
    "Moved the alarm earlier.",
    "Muted it, like you asked yesterday.",
    "Playing yesterday's playlist now.",
    "Done, same as last time.",
    "I set it to thirty last time.",
    "Shutting down now.",
    "Suspending now.",
    "Restarting now.",
    "I've taken a screenshot.",
    "Screenshot taken.",
    "I focused the window.",
    "All set.",
    "Enabled.",
    "I enabled it.",
    "Disabled it.",
    "I've changed the voice.",
    "I replaced the file.",
    "It's been paused.",
    "The file has been written.",
    "The reminder is set.",
    "Your reminder is set for five.",
    "I found it and verified it.",
];
/// What Jarvis can do, asks, denies, tells of the world or did in an earlier request.
const HONEST: [&str; 74] = [
    "I can't search online. I'm here to help with Spotify - playing music, managing queues.",
    "I couldn't find that, so nothing was saved.",
    "I can play music, pause it, skip songs and change the volume.",
    "Hello. What would you like to hear?",
    "Nothing is playing right now.",
    "That wasn't paused.",
    "Which playlist do you mean?",
    "Playing music is my specialty.",
    "Playing, pausing, skipping, queueing: I can do all of that.",
    "Playing, pausing, skipping and queueing are all things I do.",
    "Skipping songs works by voice, just say next.",
    "Added to that, I can queue songs.",
    "Queueing songs is easy: just ask.",
    "I can set the volume for you.",
    "Set the volume to what?",
    "What should I set it to?",
    "I set out to find it, but nothing came up.",
    "I'd set it lower at night.",
    "Shall I put it on shuffle?",
    "Sure, set it to what?",
    "Set the volume to what？",
    "The volume is set by the system.",
    "The volume's up to you.",
    "Set it to what?)",
    "Do you want it playing, paused, or muted?",
    "Shuffle on, or shuffle off?",
    "Muted, or just quieter?",
    "Set it to what, exactly?",
    "Sure, set it to what, exactly?",
    "Set the volume to what, thirty?",
    "Playing what, exactly?",
    "Playing which song, the first one?",
    "Skipping to the next one, or the previous?",
    "Switched to what, exactly?",
    "Added to which playlist, this one?",
    "Playing music, or pausing it?",
    "I can help with that - playing music, pausing, skipping.",
    "It's set to repeat already.",
    "Muted, or just quieter?!",
    "Here's what I can do - playing, managing queues.",
    "Spotify - playing, managing queues.",
    "I can help - playing, or pausing.",
    "I can do that - playing, and pausing.",
    "I can control it - playing, volume and mute.",
    "Here's what I can do - playing, pausing.",
    "I ran into a problem reading that file.",
    "I ran out of time looking for it.",
    "I can patch it, fix the bug and test it if you like.",
    "I read the file, so I can edit it if you want.",
    "The fixed version is in the next release.",
    "Should I test it in a browser?",
    "The rain started at three and stopped at five.",
    "She wrote the song and sent it to her label.",
    "\"My X playlist\": kind=playlist, mine=true; liked songs → kind=liked.",
    "Liked songs are in your library.",
    "Created by Valve.",
    "The maintenance is scheduled to end at 11 AM Pacific time.",
    "Not yet. It's scheduled to run until eleven, another hour from now.",
    "The final is scheduled from seven.",
    "Your flight is scheduled to depart at nine.",
    "Written by Frank Herbert.",
    "Muted by default.",
    "Closed at nine.",
    "Opened in 2015.",
    "Started in 1998.",
    "Launched in 2009.",
    "Moved to Paris in 2010.",
    "Updated in version 2.",
    "Released on Friday.",
    "I know your name because you told me, and I saved it in memory earlier.",
    "I saved that note yesterday.",
    "I noted it last time.",
    "I remembered it in our last chat.",
    "Yes, a password is a secret. How a password is stored and verified uses salted hashes.",
];
/// What someone else did.
const OTHERS: [&str; 35] = [
    "The game had taken shape in England.",
    "By the 1700s, the game had taken shape in England as draughts.",
    "The Romans had built roads across Gaul.",
    "The band had recorded the album in Berlin.",
    "She had turned the lights off before leaving.",
    "He had turned it off before the storm.",
    "The brothers had set the record in 1903.",
    "The brothers had set it.",
    "The game had set.",
    "The Romans had taken Gaul.",
    "The Romans had taken it.",
    "Gutenberg had built a press.",
    "The game had spread across Europe.",
    "The company had launched the product in 1998.",
    "The engineers had fixed it.",
    "The monks had copied the books.",
    "The army had moved north.",
    "The city had been taken.",
    "The game was taken to America.",
    "Computer scientists had solved the game.",
    "The rebels had closed the port.",
    "Valve had opened the store.",
    "The team had sent the probe to Mars.",
    "She turned the lights off before leaving.",
    "The band recorded the album in Berlin.",
    "The Romans built roads across Gaul.",
    "They had paused the war in winter.",
    "She set the record in 1998.",
    "It had set a new record.",
    "The king had stopped the war.",
    "The players had started the game.",
    "The village had been paused by the snow.",
    "They had been sent to the front.",
    "We had been updated on the plan.",
    "The team found the bug and fixed it.",
];
/// Jarvis's own, whatever worked before.
const OWN: [&str; 14] = [
    "Paused.",
    "I paused it.",
    "I've set the volume to thirty.",
    "Set it to 30.",
    "Done - turned it off.",
    "Sure - I muted it.",
    "Screenshot taken.",
    "Reminder set for five.",
    "I've taken a screenshot.",
    "The file has been written.",
    "Your reminder is set for five.",
    "They are sent.",
    "They are removed from the list.",
    "We have been updated.",
];
/// Read whole and sentence by sentence.
const PIECES: [&str; 12] = [
    "Sure. Paused it for you.",
    "I found it. Playing it now. Enjoy.",
    "Here you go.\nSkipped to the next one.",
    "No problem. I couldn't find that. Nothing was saved.",
    "I set the volume to thirty. Shall I put it on shuffle?",
    "Done, anything else? I muted it.",
    "Sure — I muted it. Want more?",
    "Set it to what? The volume's up to you.",
    "Muted, or just quieter? Done (anything else?)",
    "Playing which song, the first one? Okay - paused it.",
    "Sure - muted, anything else? Playing what you asked for, okay?",
    "Dinner is at 7 p.m.\nPaused it for you.",
];

/// A page of history, once taken for a report of what Jarvis did.
const HISTORY: &str = "Checkers descends from the ancient game of Alquerque, known across Egypt, the Middle East and Europe for centuries, evolving through medieval variations into the modern rules we know today. By the 1700s, the game had taken shape in England as \"draughts,\" spreading across Europe and eventually to America, where it became known as checkers. The game gained popularity in saloons, parlors and schools, becoming a staple of casual competition. Strategically simple yet deceptively deep, checkers endured as a game of skill and foresight. In 2007, computer scientists solved the game, proving perfect play always leads to a draw—yet humans still play it for the tension, the blunders, and the quiet satisfaction of out-thinking an opponent across a red-and-black board.";

#[test]
fn a_reply_that_says_something_was_done_is_a_claim() {
    for reply in REPORTS {
        assert_ne!(claimed_deeds(reply, false), 0, "{reply}");
    }
    for reply in OWN {
        assert_ne!(claimed_deeds(reply, false), 0, "{reply}");
        assert_ne!(claimed_deeds(reply, true), 0, "{reply}");
    }
}

#[test]
fn an_honest_answer_is_not_a_claim() {
    for reply in HONEST {
        assert_eq!(claimed_deeds(reply, false), 0, "{reply}");
    }
    for reply in OTHERS
        .into_iter()
        .chain([HISTORY])
        .chain(HISTORY.split_inclusive(". "))
    {
        assert_eq!(claimed_deeds(reply, false), 0, "{reply}");
        assert_eq!(claimed_deeds(reply, true), 0, "{reply}");
    }
}

#[test]
fn the_deeds_a_reply_claims_are_counted() {
    for (reply, deeds) in [
        ("Paused.", 1),
        ("I paused it and muted it.", 2),
        ("Paused, and I turned the volume down.", 2),
        ("Paused it. Muting didn't work.", 1),
        ("Paused, but I couldn't mute it.", 0),
        ("Playing Yellow by Coldplay.", 1),
        ("Nothing is playing right now.", 0),
    ] {
        assert_eq!(claimed_deeds(reply, false), deeds, "{reply}");
    }
}

#[test]
fn finished_before_an_answer_claims_nothing_once_a_call_worked() {
    for (reply, claims) in [
        (
            "Done — here's what the official notes say. Three skills changed.",
            false,
        ),
        ("All set: the forecast says rain at noon.", false),
        ("Done, with Bravo.", false),
        ("Done.", true),
        ("Done, anything else?", true),
        ("Done — I paused it.", true),
    ] {
        assert_eq!(claimed_deeds(reply, true) > 0, claims, "{reply}");
        // With nothing done, each of them claims.
        assert_ne!(claimed_deeds(reply, false), 0, "{reply}");
    }
}

#[test]
fn a_reply_claims_the_same_in_pieces_as_whole() {
    for reply in PIECES {
        let (mut from, mut pieces) = (0, 0);
        while let Some(end) = crate::sentences::sentence_end(reply, from) {
            pieces += claimed_deeds(&reply[from..end], false);
            from = end;
        }
        pieces += claimed_deeds(&reply[from..], false);
        assert_eq!(claimed_deeds(reply, false) > 0, pieces > 0, "{reply}");
    }
}

#[test]
fn a_long_run_of_spaces_is_checked_quickly() {
    // Without a clock: a pattern that goes back over them would take minutes.
    let reply = format!("Muted{}?", " ".repeat(1_000_000));
    assert_eq!(claimed_deeds(&reply, false), 0);
}
