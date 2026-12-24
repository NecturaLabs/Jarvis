//! How many actions an answer says were done.
use regex::Regex;
use std::sync::LazyLock;

const LEAD: &str = r"(?:(?:ok|okay|sure|sure thing|alright|right|done|got it|you got it|no problem|no worries|certainly|of course)[,.!]? )?";
const SUBJECT: &str = concat!(
    r"(?:(?:i've|i have|i) (?:just |now |also )?|(?:i'm|i am) (?:now |also )?|",
    r"(?:it's been|it's|it is|it has been|that's been|that's|that is) (?:now )?|now |",
    r"(?:playback|the (?:music|song|track)) (?:is |has been )?(?:now )?)"
);
const PAST: &str = concat!(
    r"paused|resumed|skipped|queued|added|saved|liked|started|stopped|switched|done|muted|",
    r"unmuted|opened|launched|written|created|appended|closed|killed|ended|deleted|removed|sent|",
    r"moved|patched|fixed|edited|updated|installed|renamed|scheduled|cancell?ed|focused|",
    r"enabled|disabled|replaced|taken|verified|tested"
);
const ACTIVE: &str = concat!(
    r"resuming|playing|skipping|wrote|played|suspending|restarting|shutting down|all set|ran|",
    r"turned (?:it |the volume |shuffle |repeat )?(?:up|down|on|off)|",
    r"(?:set|changed|lowered|raised|increased|decreased|upped|put) (?:it|that|this|",
    r"(?:the|your) (?:volume|music|song|track|playlist|queue|voice|style|language)|a|an)|",
    r"set to (?:\d+|ten|eleven|twelve|\w+teen|\w+ty)|",
    r"volume(?:'s| is| has been)? (?:now )?(?:set|changed|increased|decreased|raised|lowered|up|down|at)|",
    r"the volume(?:'s| is| has been)? (?:now )?(?:at (?:\d+|ten|eleven|twelve|\w+teen|\w+ty)|",
    r"(?:set|changed|raised|lowered|turned (?:up|down)) to)|",
    r"(?:shuffle|repeat)(?:'s| is)? (?:now )?(?:on|off|set)"
);
const GERUND: &str = r"(?i:playing|pausing|skipping|queueing|queuing|resuming|liking|saving|adding|changing|shuffling|repeating)";

pub(super) fn claimed_deeds(reply: &str, worked: bool) -> usize {
    let mut text = reply.replace('’', "'").replace('？', "?");
    if worked && let Some(lead) = pattern!(r"(?i)^\s*(?:(?:ok|okay|alright|right)[,.!]? +)?(?:all )?(?:done|finished|set)\s*(?:[‒–—―-]+|[.!:,])\s+").find(&text)
        && !text.trim_end().ends_with('?') {
        text.drain(..lead.end());
    }
    let mut count = 0;
    let mut from = 0;
    for end in pattern!(r"[.!?;:]\s+|\n+").find_iter(&text) {
        count += sentence_deeds(&text[from..end.end()]);
        from = end.end();
    }
    count + sentence_deeds(&text[from..])
}

fn asks(words: &str) -> bool {
    if pattern!(
        r"(?i)^(?:do|does|did|shall|should|would|could|can|will|is|are|was|were|want|may)\b"
    )
    .is_match(words)
        && !pattern!(r"(?i)^\w+ do\b").is_match(words)
    {
        return true;
    }
    pattern!(r"(?i)\b(?:what|which|who|whom|where|when|why|how)\b")
        .find_iter(words)
        .any(|m| {
            !pattern!(r"(?i)^ (?:you|i|he|she|they|we|it|is|was|are|were)\b")
                .is_match(&words[m.end()..])
        })
}

fn sentence_deeds(sentence: &str) -> usize {
    let normalized = sentence.split_whitespace().collect::<Vec<_>>().join(" ");
    let text = normalized.trim_matches([
        '"', '\'', '“', '”', '‘', ')', ']', '(', '[', '*', '#', '-', ' ',
    ]);
    let direct = pattern!(r"(?i)^no (?:problem|worries)\b[,.!]?\s*").replace(text, "");
    if text.is_empty()
        || pattern!(r"(?i)\b(?:not|no|nothing|never|cannot|unable|failed|cant|couldnt)\b|n't\b").is_match(&direct)
        || pattern!(&format!(r"^(?i:{LEAD}){GERUND}\b(?:[^,.;:!?]{{0,40}}?\b(?:is|are|was|were|works|work|can|will|means|lets|makes|takes)\b|\s*,\s*{GERUND}\b)|^(?i:added to (?:that|this))\b")).is_match(text)
    {
        return 0;
    }
    let mut clauses = Vec::new();
    for (index, part) in pattern!(r"\s*(?:[‒–—―−]|--)\s*|\s-\s")
        .split(text)
        .enumerate()
    {
        let pieces: Vec<_> = part
            .split([',', '、', '，', '(', '['])
            .map(|s| {
                s.trim()
                    .trim_matches(['"', '\'', '“', '”', '‘', ')', ']', '*'])
            })
            .filter(|s| !s.is_empty())
            .collect();
        let lone = pattern!(&format!(r"^{GERUND}[.!]?$"));
        let listed = pieces.iter().filter(|piece| lone.is_match(piece)).count() > 1;
        for words in &pieces {
            let bare = !listed && !(pieces.len() > 1 && lone.is_match(words));
            clauses.push((*words, index > 0, bare));
        }
    }
    if text.trim_end_matches('!').ends_with('?') {
        if clauses
            .iter()
            .any(|(s, _, _)| s.to_ascii_lowercase().starts_with("or "))
            || clauses
                .iter()
                .take(clauses.len().saturating_sub(1))
                .any(|(s, _, _)| asks(s))
        {
            return 0;
        }
        clauses.pop();
    }
    clauses
        .into_iter()
        .map(|(words, dash, bare)| clause_deeds(words, dash, bare))
        .sum()
}

fn passive(words: &str) -> bool {
    let Some(caps) = pattern!(&format!(concat!(
        r"(?i)^(?:the |your |my |a |an )?([a-z]+)(?: ([a-z]+))?? ",
        r"(?:(?:(?:has|have|'s) been|is|are|'s) (?:now )?(?:{}|changed|set(?: for|[.!]?$))|taken|set(?: for|[.!]?$))"
    ), PAST)).captures(words) else {return false};
    let aux = pattern!(
        r"(?i)^(?:i|he|she|you|who|had|has|have|was|were|be|been|being|is|are|am|did|does|do|will|would|can|could|should|may|might|must)$"
    );
    !pattern!(r"(?i)^(?:then|and|so|but|it|that|this|there|which|what)\b").is_match(words)
        && !aux.is_match(&caps[1])
        && !caps.get(2).is_some_and(|m| {
            aux.is_match(m.as_str())
                || matches!(m.as_str().to_ascii_lowercase().as_str(), "they" | "we")
        })
}

fn clause_deeds(words: &str, dash: bool, bare: bool) -> usize {
    let claim = pattern!(&format!(r"(?i)^{LEAD}({SUBJECT})?(?:{PAST}|{ACTIVE})\b"));
    let direct = claim.captures(words).is_some_and(|m| {
        if !dash || m.get(1).is_some() {
            return true;
        }
        bare && pattern!(r"(?i)^(?: (?:it|that|this|now|for you))*[.!]?$")
            .is_match(&words[m.get(0).unwrap().end()..])
    });
    let opens = direct || (!dash && passive(words));
    let joined_subject = pattern!(&format!(
        r"(?i)\b(?:and|so|then|but)(?: then)? (?:i've|i have|i) (?:just |now |also |then )?(?:{PAST}|{ACTIVE})\b"
    ));
    let joined_bare = pattern!(
        r"(?i)\b(?:and|so|then|but)(?: then)? (?:patched|fixed|edited|updated|verified|tested|installed|renamed)\b"
    );
    let first_person = pattern!(r"(?i)\b(?:i|we|i've|we've|i'm|we're)\b").is_match(words);
    // "Found the typo and fixed it": a report leaves its "I" out.
    let reports = pattern!(&format!(
        r"(?i)^{LEAD}(?:found|read|checked|spotted|traced|reproduced|looked)\b"
    ));
    let joined = joined_subject.is_match(words)
        || ((first_person || reports.is_match(words)) && joined_bare.is_match(words));
    if !(opens || joined) || describes_prior_work(words) {
        return 0;
    }
    let more = pattern!(&format!(
        r"(?i)\b(?:and|then)(?: then)? (?:(?:i've|i have|i) )?(?:just |also |then )?(?:{PAST}|{ACTIVE})\b"
    ));
    (usize::from(opens) + more.find_iter(words).count()).max(1)
}

// Dates, bylines, timetables and remembered actions are descriptions of other events.
fn describes_prior_work(words: &str) -> bool {
    let earlier = pattern!(concat!(
        r"(?i)^(?:(?:and|so|but|then) )?i (?:saved|remembered|noted|stored|kept|wrote|",
        r"told|mentioned)\b.*\b(?:earlier|yesterday|last time|before|in (?:our|an|the) ",
        r"(?:last|earlier|previous|other) (?:chat|conversation|request|session))[.!]*$"
    ));
    if earlier.is_match(words)
        || pattern!(r"(?i)\b(?:ran (?:into|out|across|over)|liked songs)\b").is_match(words)
    {
        return true;
    }
    if pattern!(r"(?i)\b(?:i|we)\b").is_match(words) {
        return false;
    }
    let byline = pattern!(&format!(
        concat!(
            r"(?i:{}|{}) (?:by\b|(?:in|at|on|since|during|until|from) (?:version |v)?",
            r"(?:[A-Z0-9]|(?i:one|two|three|four|five|six|seven|eight|nine|ten|eleven|",
            r"twelve|noon|midnight)\b))|\b(?:1\d|20)\d\d\b"
        ),
        PAST, ACTIVE
    ));
    let timetable = pattern!(concat!(
        r"(?i)\bscheduled (?:until|till|from|between|to (?:run (?:from|until|till|through)|",
        r"begin|start|open|close|resume|launch))\b"
    ));
    let event = pattern!(concat!(
        r"(?i)\bscheduled to (?:last|end|finish|conclude|wrap up|return|come back|",
        r"arrive|depart|land|air|premiere)\b"
    ));
    byline.is_match(words)
        || event.is_match(words)
        || !pattern!(r"(?i)\byour\b").is_match(words) && timetable.is_match(words)
}
