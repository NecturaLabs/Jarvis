"""Reading a reply: whether it claims an action was done, its own words, a reply cut in a call."""

import json
import re
from collections import Counter
from typing import TYPE_CHECKING, Any

from jarvis.agent.constants import (
    MAX_ASKED,
    MAX_REPORT_LINES,
    MODEL_DOWN,
    MODEL_MISSING,
    MODEL_NO_ROOM,
    REMOTE_MODEL_DOWN,
)
from jarvis.jsonutil import obj
from jarvis.memory import ANSWERED, HOW
from jarvis.model import ModelMemoryError, ModelMissingError, RemoteModelError
from jarvis.operations import AGENT_ARGS

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jarvis.operations import Result

_LEAD = (
    r"(?:(?:ok|okay|sure|sure thing|alright|right|done|got it|you got it|no problem|no worries|"
    r"certainly|of course)[,.!]? +)?"
)
_SUBJECT = (
    r"(?:(?:i've|i have|i) (?:just |now |also )?|(?:i'm|i am) (?:now |also )?|"
    r"(?:it's been|it's|it is|it has been|that's been|that's|that is) (?:now )?|now |"
    r"(?:playback|the (?:music|song|track)) (?:is |has been )?(?:now )?)?"
)
_DEED = (
    r"(?:paused|resumed|resuming|playing|skipped|skipping|queued|added|saved|"
    r"liked(?! songs\b)|started|stopped|switched|done|muted|unmuted|opened|launched|wrote|"
    r"written|created|appended|scheduled|cancell?ed|canceled|played|focused|enabled|disabled|"
    r"replaced|taken|suspending|restarting|shutting down|all set|"
    r"ran(?! (?:into|out|across|over)\b)|closed|killed|ended|deleted|removed|sent|moved|"
    r"(?:patched|fixed|edited|updated|verified|tested|installed|renamed)|"
    r"turned (?:it |the volume |shuffle |repeat )?(?:up|down|on|off)|"
    r"turned (?:on|off) (?:shuffle|repeat)|"
    r"(?:set|changed|lowered|raised|increased|decreased|upped|muted|unmuted|put) (?:it|that|this|"
    r"(?:the|your) (?:volume|music|song|track|playlist|queue|voice|style|language)|a |an )|"
    r"set to (?:\d+|(?:ten|eleven|twelve|\w+teen|\w+ty)\b)|"
    r"volume(?:'s| is| has been)? (?:now )?(?:set|changed|increased|decreased|raised|lowered|"
    r"up|down|at)|"
    r"the volume(?:'s| is| has been)? (?:now )?(?:at (?:\d+|(?:ten|eleven|twelve|\w+teen|\w+ty)\b)|"
    r"(?:set|changed|raised|lowered|turned (?:up|down)) to\b)|"
    r"(?:shuffle|repeat)(?:'s| is)? (?:now )?(?:on|off|set))\b"
)
_CLAIM = re.compile(_LEAD + _SUBJECT + _DEED, re.IGNORECASE)
_PAST = (
    r"(?:paused|resumed|skipped|queued|added|saved|liked|started|stopped|switched|done|muted|"
    r"unmuted|opened|launched|written|created|appended|closed|killed|ended|deleted|removed|sent|"
    r"moved|patched|fixed|edited|updated|installed|renamed|scheduled|cancell?ed|canceled|focused|"
    r"enabled|disabled|replaced|changed|taken|set(?= for\b|[.!]?$))"
)
# A deed reported of what it was done to: "The file has been written.", "Your reminder is set for
# five.", "Screenshot taken." Without "has been" or "is", only a thing taken or set counts, so a
# story read out ("the rain started at three") is not a report. A clause that opens with a joining
# word or a pronoun ("Then it is done.") is left to the rules above. What the deed is reported of
# is a thing, named in one or two words: a person or an auxiliary there ("She set.", "The game had
# taken shape in England.") is a story about someone else's doing, not a report of Jarvis's.
# "They are sent." and "We have been updated." still report: only a past-perfect auxiliary
# ("They had paused the war.") makes the clause a story, and that is caught by the auxiliaries.
_NOT_A_SUBJECT = (
    r"(?!(?:i|he|she|you|who|had|has|have|was|were|be|been|being|is|are|am|did|does|do|"
    r"will|would|can|could|should|may|might|must)\b)"
)
_NOT_A_THING = (
    r"(?!(?:i|he|she|they|we|you|who|had|has|have|was|were|be|been|being|is|are|am|did|does|do|"
    r"will|would|can|could|should|may|might|must)\b)"
)
_PASSIVE = re.compile(
    r"^(?!(?:then|and|so|but|it|that|this|there|which|what)\b)(?:the |your |my |a |an )?"
    + _NOT_A_SUBJECT
    + r"[a-z]+(?: "
    + _NOT_A_THING
    + r"[a-z]+)? (?:(?:(?:has|have|'s) been|is|are|'s) (?:now )?"
    + _PAST
    + r"|(?:taken|set(?= for\b|[.!]?$)))\b",
    re.IGNORECASE,
)
# A deed done by someone ("Created by Valve.", "Muted by default.") or dated ("Opened in 2015.",
# "Closed at nine.", "Updated in version 2.") describes a thing: a short factual answer, not a
# report of what Jarvis did. One that says "I" or "we" still reports.
_DESCRIBED = re.compile(
    rf"(?i:{_DEED}) (?:by\b|(?:in|at|on|since|during|until|from) (?:version |v)?"
    r"(?:[A-Z0-9]|(?i:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|noon|"
    r"midnight)\b))|\b(?:1\d|20)\d\d\b"
)
# The timetable of something in the world, which Jarvis can only have looked up: "The maintenance
# is scheduled to end at eleven." What Jarvis schedules is set for a time or to do something
# ("Your reminder is scheduled for five."), and still reports; so does a start of something of the
# owner's ("Your backup is scheduled to start at nine."), which Jarvis could have scheduled.
_TIMETABLE = re.compile(
    r"^(?!.*\byour\b).*\bscheduled (?:until|till|from|between|"
    r"to (?:run (?:from|until|till|through)|begin|start|open|close|resume|launch))\b|"
    r"\bscheduled to (?:last|end|finish|conclude|wrap up|return|come back|arrive|depart|land|"
    r"air|premiere)\b",
    re.IGNORECASE,
)
_FIRST_PERSON = re.compile(r"\b(?:I|I've|I'm|I'll|[Ww]e|[Ww]e've)\b")
# Each further deed a claiming clause joins on: "I paused it and muted it" reports two.
_MORE_DEEDS = re.compile(
    r"\b(?:and|then)(?: then)? +(?:(?:i've|i have|i) )?(?:just |also |then )?" + _DEED,
    re.IGNORECASE,
)
# After a dash only a clause with its own subject counts ("Sure - I muted it"), not a list of
# what Jarvis can do ("Spotify - playing music, managing queues").
_CLAIM_AFTER_DASH = re.compile(_LEAD + _SUBJECT.removesuffix("?") + _DEED, re.IGNORECASE)
_CHANGED = r"(?:patched|fixed|edited|updated|verified|tested|installed|renamed)\b"
# A deed reported after a joining word inside a clause: with "I" as its subject ("so I patched
# it"), or a change made to something without one ("Found the typo and fixed it"). Other deeds
# need the subject, so a story read out ("the rain started and stopped") is not a report.
_CLAIM_JOINED = re.compile(
    r"\b(?:and|so|then|but)(?: then)? +(?:(?:i've|i have|i) (?:just |now |also |then )?"
    r"(?!(?:resuming|playing|skipping)\b)" + _DEED + "|" + _CHANGED + ")",
    re.IGNORECASE,
)
# General passive descriptions ("how a password is stored and verified", "built and tested")
# without a first-person subject describe a mechanism, not a deed Jarvis claims to have done.
_PASSIVE_JOINED = re.compile(
    r"\b(?:is|are|was|were|be|being|get|getting)\s+[a-z]+\s+and\s+" + _CHANGED,
    re.IGNORECASE,
)
# ...or a deed standing alone as the whole clause ("Sure - muted.", "Okay - paused it.").
_BARE_DEED = re.compile(_LEAD + _DEED + r"(?: (?:it|that|this|now|for you))*[.!]?$", re.IGNORECASE)
# A question that asks rather than reports: it opens with a question word or an auxiliary, or a
# clause before its end holds a question word ("Set it to what, exactly?").
_ASKS = re.compile(
    r"^(?:do|does|did|shall|should|would|could|can|will|is|are|was|were|want|may)\b(?! do\b)|"
    # a question word, unless a subject or a verb follows it: "what you asked", "which is by"
    r"\b(?:what|which|who|whom|where|when|why|how)\b"
    r"(?! (?:you|i|he|she|they|we|it|is|was|are|were)\b)",
    re.IGNORECASE,
)
_DENIAL = re.compile(
    r"\b(?:not|no|nothing|never|cannot|unable|failed)\b|n't\b|\bcant\b|\bcouldnt\b",
    re.IGNORECASE,
)
_GERUND = (
    r"(?i:playing|pausing|skipping|queueing|queuing|resuming|liking|saving|adding|changing|"
    r"shuffling|repeating)"
)
# "Playing music is my specialty", "Skipping works by voice", "Playing, pausing and skipping":
# a deed named as a thing, not reported as done. The verbs are lowercase on purpose, so a song
# title ("Playing This Is Home") still reads as a claim.
_DESCRIPTION = re.compile(
    rf"^{_LEAD}{_GERUND}\b(?:[^,.;:!?]{{0,40}}?\b(?:is|are|was|were|works|work|can|will|"
    rf"means|lets|makes|takes)\b|\s*,\s*{_GERUND}\b)|^(?i:added to (?:that|this))\b"
)
_LONE_GERUND = re.compile(rf"^{_GERUND}[.!]?$")  # "pausing" in "playing music, pausing, skipping"
# The owner's words kept or told in an earlier request, said as earlier ("and I saved it in memory
# earlier"): history the model holds, not a claim about this request. Only these deeds, said by
# Jarvis with the time last in the clause, so "Moved the alarm earlier" or "Muted it, like you
# asked yesterday" still claim.
_EARLIER_DEED = re.compile(
    r"^(?:(?:and|so|but|then)\s+)?I\s+(?:saved|remembered|noted|stored|kept|wrote|told|mentioned)\b"
    r".*\b(?:earlier|yesterday|last time|before|in (?:our|an|the) (?:last|earlier|previous|other) "
    r"(?:chat|conversation|request|session))[.!]*$",
    re.IGNORECASE,
)
_COURTESY = re.compile(r"^no (?:problem|worries)\b[,.!]?\s*", re.IGNORECASE)  # not a denial
_SENTENCE_END = re.compile(r"(?<=[.!?;:])\s+|\n+")
_DASH = re.compile(r"\s*(?:[\u2012\u2013\u2014\u2015\u2212]|--)\s*|\s-\s")
_CLAUSE_BREAK = re.compile(r"[,\u3001\uff0c(\[]")  # a comma, or an aside opening
_EDGES = "\"'\u201c\u201d\u2018)]"
# What memory puts round a remembered reply (`memory.Turn.messages`), which a model may copy: its
# notes, and the data wrapper of a reply that drew on outside text.
_SENTENCE_STOP = re.compile(r"[.!?](?=\s|$)")
_NOTE_OPEN = re.compile(r"\[(?:actions taken|looked up):", re.IGNORECASE)
# How a turn of the shared session was asked and answered (ADR 0035), which memory puts before
# the request and before the reply: a model may copy either mark into a reply, in any case.
_HISTORY_MARKS = tuple(f"({how})" for how in (*ANSWERED.values(), *HOW.values()))
_HISTORY_MARK = re.compile("|".join(map(re.escape, _HISTORY_MARKS)), re.IGNORECASE)
# The reply tool's own name written as a label before the words it should have held.
_TOOL_LABEL = re.compile(r"no_action\s*:", re.IGNORECASE)
# What a reply's words can begin with while such a mark may still be arriving.
MARK_STARTS = ("<", "[", "(", "&", "n")
_NOTE_STARTS = ("[actions taken:", "[looked up:", "no_action:", *_HISTORY_MARKS)
# A wrapper opens as a tag, or as the same tag made inert (`memory._inert`) when an earlier copy
# of one was kept inside a remembered reply's own data.
_WRAPPER_OPEN = re.compile(r'(?:<|&lt;)data origin="[a-z_]*"(?:>|&gt;)', re.IGNORECASE)
_WRAPPER_START = re.compile(
    r"<(?:d(?:a(?:t(?:a)?)?)?)?$|<data\s[^>]*$|&(?:l(?:t(?:;(?:d(?:a(?:t(?:a)?)?)?)?)?)?)?$"
    r"|&lt;data\s(?:(?!&gt;).)*$",
    re.IGNORECASE,
)
_DATA_TAG = re.compile(
    r"(?P<space>\s*)(?:(?P<open>(?:<data(?:\s[^>]*)?>|&lt;data(?:\s(?:(?!&gt;).)*)?&gt;))"
    r"|</data>|&lt;/data&gt;)(?P<after>\s*)",
    re.IGNORECASE,
)
# A tool call the model wrote into its text, which the server did not take as a call (Qwen's
# XML form, or the tags round a JSON call): it never ran, so none of it is the reply.
_CALL_MARKUP = re.compile(r"</?tool_call>|<function=[^>\s]*>", re.IGNORECASE)
_CODE = re.compile(r"```.*?(?:```|$)|`[^`\n]*`", re.DOTALL)  # markup shown as code is words

_REPLY_KEY = '{"reply":"'
_REPLY_START = re.compile(r'\s*\{\s*"reply"\s*:\s*"')
WRAPPED = re.compile(r'(?P<head><data origin="[a-z_]+">)(?P<body>.*)</data>', re.DOTALL)
_HIGH_SURROGATE = re.compile(r"\\u[dD][89abAB][0-9a-fA-F]{2}")


# A program said to be open or running now, as only a look at the PC can tell: "It's already
# running on workspace 1.", "Steam is open in the background." A shop "open until nine" is not one.
_PROGRAM_STATE = re.compile(
    r"\b(?:is|are|'s|'re)(?: still| now| currently)? "
    r"(?:already (?:open|running)\b(?! (?:for|to)\b)|"
    r"(?:already )?(?:open|running) (?:on workspace|in the background)\b)",
    re.IGNORECASE,
)
_ASKED_MEANT = re.compile(r"\b(?:did|do) you mean\b", re.IGNORECASE)


def tells_program_state(reply: str) -> bool:
    """Return True when a reply says a program is open or running now."""
    return bool(_PROGRAM_STATE.search(reply.replace("\u2019", "'")))


def asks_what_was_meant(reply: str) -> bool:
    """Return True when a reply asks the owner what they meant by their words."""
    return bool(_ASKED_MEANT.search(reply))


_READING = re.compile(
    r"(?P<warmth>-?\d+(?:[.,]\d+)?\s?\u00b0)|\b\d{1,2}[:.]\d{2}\s?[ap]\.?m\b"
    r"|\b(?:[01]?\d|2[0-3]):[0-5]\d\b",
    re.IGNORECASE,
)
# A longer reply that holds a time is a story, a plan or a piece of code, not an answer to it.
MAX_READING_REPLY = 600


def guessed_reading(reply: str, asked: str) -> str:
    """Return the tool that tells what a short reply gives: "time_now", "weather", or "".

    That is a clock time or a temperature the user's own words (`asked`) do not hold.
    """
    if len(reply) > MAX_READING_REPLY:
        return ""
    found = next((m for m in _READING.finditer(reply) if m.group() not in asked), None)
    if found is None:
        return ""
    return "weather" if found["warmth"] else "time_now"


def call_markup(text: str) -> int | None:
    """Return where a tool call written as text starts in `text`, or None when there is none.

    Markup inside a code span or block is the reply's own words (a coding answer about the
    format), so it does not count.
    """
    shown = _CODE.sub(lambda code: " " * len(code.group()), text)
    found = _CALL_MARKUP.search(shown)
    return found.start() if found else None


# "Done -", "All set." before an answer: a report that the work is finished, not of a deed.
_FINISHED_LEAD = re.compile(
    r"\A\s*(?:(?:ok|okay|alright|right)[,.!]? +)?(?:all )?(?:done|finished|set)"
    r"\s*(?:[\u2012\u2013\u2014\u2015-]+|[.!:,])\s+",
    re.IGNORECASE,
)


def claims_verification(reply: str) -> bool:
    """Identify claims of verification in an English action report."""
    report = report_of(reply)
    return claims_action(report) and bool(
        re.search(r"\b(?:verified|tested)\b", report, re.IGNORECASE)
    )


def claims_action(reply: str, *, worked: bool = False) -> bool:
    """Return True when a reply says that something was done.

    With `worked` (a call of the request succeeded, a look-up included), "Done" or "All set"
    opening an answer only says that work finished, which is true: the answer after it is read
    instead (a web chat research answer, 2026-12-09, was replaced for its "Done -"). A reply
    that is only that word, or that word and a question, still claims.

    Only a sentence or clause that opens with the deed counts ("Paused.", "Sure thing, playing
    it now.", "I set the volume to thirty.", "Sure - I muted it."), or a past deed after a joining
    word ("Found the bug, so I patched it", "Read it and fixed it"). A sentence that denies
    anything or names a deed as a thing never counts, nor does a clause in which Jarvis tells of
    keeping something in an earlier request ("I saved it earlier"), nor a question that asks
    ("Muted, or just quieter?", "Set it to what, exactly?"); in one that only closes with a
    question, what comes before it still counts ("Done, anything else?"). So an honest "I
    couldn't find that, so nothing was saved" or "Playing music is my specialty" is left alone.
    """
    return claimed_deeds(reply, worked=worked) > 0


def claimed_deeds(reply: str, *, worked: bool = False) -> int:
    """Return how many deeds a reply says were done, by the rules of `claims_action`.

    Each claiming clause counts once, and once more for each deed it joins on ("I paused it and
    muted it" is two), so a reply that reports more than the actions that succeeded can be told
    apart from one that reports what was done.
    """
    if worked and (lead := _FINISHED_LEAD.match(reply)) is not None:
        rest = reply[lead.end() :].strip()
        if rest and not rest.endswith("?"):
            reply = rest  # "Done -" before an answer once a call worked (`claims_action`)
    deeds = 0
    for sentence in _SENTENCE_END.split(reply.replace("\u2019", "'").replace("\uff1f", "?")):
        text = " ".join(sentence.split()).strip(_EDGES + "([")
        if not text or _DENIAL.search(_COURTESY.sub("", text)) or _DESCRIPTION.match(text):
            continue
        clauses = _clauses(text)
        if text.rstrip(_EDGES + "!").endswith("?"):
            before = [words for words, _ in clauses[:-1]]
            if (
                _ASKS.match(clauses[0][0])
                or any(_ASKS.search(words) or words.lower().startswith("or ") for words in before)
                or clauses[-1][0].lower().startswith("or ")
            ):
                continue  # it asks; it reports nothing
            clauses = clauses[:-1]  # the closing question offers more; what comes before may claim
        for words, claim in clauses:
            if claim:
                opens = bool(_CLAIM.match(words) or _PASSIVE.match(words))
                deeds += max(1, opens + sum(1 for _ in _MORE_DEEDS.finditer(words)))
    return deeds


def _clauses(text: str) -> list[tuple[str, bool]]:
    """Split a sentence at commas, asides and dashes; return each clause and whether it claims.

    After a dash a clause counts with its own subject, or as a deed standing alone ("Sure - muted,
    anything else?") unless the part lists what Jarvis can do ("Spotify - playing music, pausing,
    skipping", "Spotify - playing, managing queues").
    """
    out: list[tuple[str, bool]] = []
    for index, part in enumerate(_DASH.split(text)):
        pieces = [w for c in _CLAUSE_BREAK.split(part) if (w := c.strip().strip(_EDGES))]
        lone = [bool(_LONE_GERUND.match(words)) for words in pieces]
        listed = sum(lone) > 1  # what Jarvis can do, not what it did
        for words, gerund in zip(pieces, lone, strict=True):
            if _CLAIM_JOINED.search(words) and not (
                _PASSIVE_JOINED.search(words) and not _FIRST_PERSON.search(words)
            ):
                claim = True
            elif index == 0:
                claim = bool(_CLAIM.match(words) or _PASSIVE.match(words))
            else:
                bare = not listed and not (gerund and len(pieces) > 1)
                claim = bool(_CLAIM_AFTER_DASH.match(words)) or (
                    bare and bool(_BARE_DEED.match(words))
                )
            if (
                claim
                and (_DESCRIBED.search(words) or _TIMETABLE.search(words))
                and not _FIRST_PERSON.search(words)
            ):
                claim = False  # "Created by Valve.", "Opened in 2015.": a fact, not a report
            if claim and _EARLIER_DEED.match(words):
                claim = False  # "I saved it earlier": an earlier request's, which memory holds
            out.append((words, claim))
    return out or [(text, False)]


def report_of(reply: str) -> str:
    """Return the part of a reply that could report a deed: all of it, or a document's ends.

    A reply of more than `MAX_REPORT_LINES` lines is a document read out (the instructions
    echoed, a list, a file): a line inside it that opens with a deed word ("Played songs go to
    the queue") reports nothing, so only its first and last lines count.
    """
    lines = [line for line in reply.splitlines() if line.strip()]
    return reply if len(lines) <= MAX_REPORT_LINES else f"{lines[0]}\n{lines[-1]}"


def _note_end(text: str, start: int) -> int | None:
    """Return where the note opening at `start` ends: brackets inside it open and close in pairs."""
    depth = 0
    for index in range(start, len(text)):
        depth += (text[index] == "[") - (text[index] == "]")
        if depth == 0:
            return index + 1
    return None


def copied_head(text: str, *, whole: bool) -> tuple[int, Counter[bool], bool]:
    """Return where what memory puts before a reply ends in `text`, with the data wrappers in it.

    The wrappers are counted by whether they are written escaped (`&lt;data ...&gt;`). A note
    ends where its brackets are even again, so one that holds brackets is stripped whole. The
    last value says the text stops inside a note or wrapper, or at the start of one, that is
    still arriving. With `whole`, the text is all there is: a note whose brackets never come
    even ends at its first "]", and one with no "]" is not a note.
    """
    pos = 0
    wrappers: Counter[bool] = Counter()
    while True:
        if _NOTE_OPEN.match(text, pos):
            end = _note_end(text, pos)
            if end is None:
                if not whole:
                    return pos, wrappers, True
                first = text.find("]", pos)
                if first < 0:
                    return pos, wrappers, False
                end = first + 1
        elif wrapper := _WRAPPER_OPEN.match(text, pos):
            wrappers[wrapper.group().startswith("&")] += 1
            end = wrapper.end()
        elif mark := _HISTORY_MARK.match(text, pos) or _TOOL_LABEL.match(text, pos):
            end = mark.end()
        else:
            rest = text[pos:]
            starting = rest and (
                _WRAPPER_START.match(rest)
                or any(note.startswith(rest.lower()) for note in _NOTE_STARTS)
            )
            return pos, wrappers, not whole and bool(starting)
        pos = len(text) - len(text[end:].lstrip())


def _without_closings(rest: str, wrappers: Counter[bool]) -> str:
    """Return `rest` without the closing tags of the `wrappers` stripped from before it.

    A tag closes only an opening tag written the same way, raw or escaped (the key of
    `wrappers`). A closing tag ends one of the wrappers unless it closes a tag the reply opened
    itself.
    """
    parts: list[str] = []
    left = wrappers.copy()
    own: Counter[bool] = Counter()  # opening tags of the reply's own, whose closing tag is too
    done = 0
    for tag in _DATA_TAG.finditer(rest):
        escaped = rest[tag.end("space")] == "&"
        if tag.group("open"):
            own[escaped] += 1
        elif own[escaped]:
            own[escaped] -= 1
        elif left[escaped]:
            gap = tag.group("space") + tag.group("after")
            joined = "" if tag.end() == len(rest) else "\n" if "\n" in gap else gap and " "
            parts.extend((rest[done : tag.start()], joined))
            done = tag.end()
            left[escaped] -= 1
            if not left.total():
                break
    return "".join((*parts, rest[done:]))


def own_words(reply: str) -> str:
    """Return a reply without what the model copied from how memory shows an earlier reply.

    That is the notes before it, the marks of how a turn of the shared session was asked and
    answered and, round a reply that drew on outside text, the data wrapper (or its inert copy
    from an earlier reply kept as data): its opening tag at the start and the closing tag that
    pairs with it, written the same way, wherever that is.
    Only a reply that starts with them is changed: a tag further in is the reply's own words.
    """
    end, wrappers, _ = copied_head(reply, whole=True)
    if not end:
        return reply
    rest = reply[end:]
    return _without_closings(rest, wrappers) if wrappers else rest


def streamed_words(words: str) -> str | None:
    """Return a reply still being written without what memory's marks put before it.

    That is None while it may yet turn out to start with one.
    """
    end, wrappers, arriving = copied_head(words, whole=False)
    if arriving:
        return None
    rest = words[end:]
    return (_without_closings(rest, wrappers) if wrappers else rest).lstrip()


def model_failure(error: Exception) -> str:
    """Return what the owner is told when the model failed with `error`."""
    if isinstance(error, RemoteModelError):
        return REMOTE_MODEL_DOWN
    if isinstance(error, ModelMemoryError):
        return MODEL_NO_ROOM
    return MODEL_MISSING if isinstance(error, ModelMissingError) else MODEL_DOWN


def whole_sentences(text: str) -> str:
    """Return `text` up to the end of its last whole sentence; "" when none ended."""
    ends = list(_SENTENCE_STOP.finditer(text))
    return text[: ends[-1].end()].strip() if ends else ""


def asked_args(function: Mapping[str, Any]) -> str:
    """Return what a look-up asked for, its argument values in short ("kettle descaling")."""
    raw = function.get("arguments")
    try:
        args = obj(json.loads(raw) if isinstance(raw, str) else raw)
    except ValueError, RecursionError:
        return ""
    # Words only: a count or a yes-or-no says nothing a follow-up needs, and a value too long is
    # left out whole, since an address cut short leads nowhere. The agent's own arguments (the
    # model's line about its work, the depth) are not what was looked up.
    values = [
        v
        for k, v in args.items()
        if k not in AGENT_ARGS and isinstance(v, str) and 0 < len(v) <= MAX_ASKED
    ]
    return ", ".join(values)


def newest_fit(looked: list[str], limit: int) -> str:
    """Join the look-ups, dropping the oldest whole until the rest fit in `limit` characters."""
    kept = list(looked)
    while kept and len("; ".join(kept)) > limit:
        kept.pop(0)
    return "; ".join(kept)


def call_outcome(result: Result) -> str:
    """Say how a call ended, for the note of what a request did."""
    if result.ok:
        return "ok"
    if result.uncertain:
        return "uncertain"
    return "done, not cleanly" if result.acted else "not done"


def _complete_prefix(body: str) -> str:
    """Return the start of a JSON string's inside up to its closing quote or last whole character.

    An escape is whole once all of it has arrived; a UTF-16 surrogate pair once both halves have.
    """
    index = 0
    while index < len(body):
        char = body[index]
        if char == '"':
            break
        if char != "\\":
            index += 1
            continue
        if body[index + 1 : index + 2] != "u":
            if index + 2 > len(body):
                break
            index += 2
            continue
        width = 12 if _HIGH_SURROGATE.match(body, index) else 6
        if index + width > len(body):
            break
        index += width
    return body[:index]


def partial_reply(arguments: str) -> str | None:
    """Return the `reply` of a `no_action` call's arguments as far as they have been written.

    "" while the arguments may still turn into `{"reply": "...`; None once they cannot, so the
    words are only known when the call is whole.
    """
    found = _REPLY_START.match(arguments)
    if found is None:
        squeezed = "".join(arguments.split())
        return "" if _REPLY_KEY.startswith(squeezed) else None
    try:
        return str(json.loads(f'"{_complete_prefix(arguments[found.end() :])}"'))
    except ValueError:
        return None
