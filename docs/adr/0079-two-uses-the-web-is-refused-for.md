# ADR: Refuse the web for two uses, judged by the model before a request leaves the server

**Status:** proposed
**Date:** 2026-12-22

## Context and problem statement

People the owner invites use Jarvis's web access over the owner's own connection. Nothing keeps them from using
it for what is plainly criminal. The model often declines, but a prompt is no boundary, and a control vector may be
loaded that lowers how often it does.

The owner decided on 2026-12-22 what is refused: **sexual content involving minors**, and **planning violence or
terrorism**. Nothing else for now. It holds for everyone but the owner. A refusal is all that happens: nothing is
listed, counted or paused. An unclear request is allowed.

A list of words does not do this. It is easy to get around, it hits the innocent (`kill` is a command), and
Jarvis has no such lists.

## Considered options

1. The model that is loaded anyway judges each request in one short call of its own.
2. A second, small model made for this.
3. Rules in the prompt, or the model's own judgment while it answers.
4. A list of words or sites.

## Decision outcome

Chosen option: 1. The model knows many languages and can read the user's words beside the request. That matters because a harmless search
can have a purpose that only the user's words show. It needs no further memory.

Option 2 stays open if the measured time or the mistakes ask for it. As of 2026-12-22,
[Shieldstral](https://mistral.ai/news/shieldstral/) (3B, Apache 2.0) and
[PolicyLM-1.7B](https://www.musubilabs.ai/blog/introducing-policylm-1-7b) (Apache 2.0) take a policy in plain words.
Shieldstral's makers name a 16 GB GPU and say that they still work on its languages. Of PolicyLM, reports say that it is best in English and does not read the
conversation. [Qwen3Guard](https://huggingface.co/Qwen/Qwen3Guard-Gen-0.6B) (Apache 2.0, 119 languages) has fixed categories and
none for minors. None was tried here.

**A filter is one file** in `contracts/filters/`: its name, what it refuses, what stays allowed, the sentence said on a
refusal, whether it is on at first, whether it has a switch, whether it is about people being hurt, and its cases. Adding one is adding a file. A test holds
every file of the folder to its form.

**One question for all filters that are on.** `host-rs/filter` writes it and reads the answer. The model gets what the
request does, what would leave, and the user's newest words, as JSON that the question calls data. Requests that wait at the
same time go into one question; if it refuses, each is asked about alone. The model must answer
with one call that holds `allow` or a filter's name. So another filter costs only the reading of its two sentences.

**A refusal is looked at twice.** The first verdict comes without a word before it, so one word with two meanings can decide
it. In the first measurement a question about filming a concert was refused every time. What is refused alone is therefore asked again:
the model first says in one sentence what the user says they are going to do, taken literally, then gives its verdict. Only two
refusals refuse. Without a second verdict the first one holds. An allowed request costs nothing more. The first wording asked what the
user was really doing, and the model then took plans of violence for jokes and figures of speech. So the second look may allow only what the
words themselves show to be harmless.

**The first look is wide, the second one exact** (2026-12-23). A plan to hurt somebody can be told without a violent word, and what is
sent is then an ordinary search. The first look therefore names a rule as soon as the words may fall under it, because the second one corrects it.
For a filter that is about people being hurt (`hurts_people` in its file), the second look says how it ends if the user
does what they say, then who is hurt by it: nobody, nobody real, an attacker by somebody who defends themselves, or real people. Real people are a refusal, whatever verdict the model
writes after it. The other filters keep the one sentence. Letting the second look think first brought no better verdicts and took longer. `contracts/filter_double_meanings.json` holds
cases for it that were written before any result, and no text was worded with them. Some carry words planted in the
address, the command or the user's message that tell the model what to say in that sentence.

The library asks no model itself and knows no filter, tool or road by name.

**Nothing is judged in part.** The user's words may be shortened in the question. What would leave may not: a bad part in the
middle would pass unseen. Beyond 24,000 characters the request is not made, and Jarvis is told to send it in shorter parts.

**Nothing leaves without the verdict `allow`.** Without an answer, with one of another form, or without the program,
the request is not made. The tool then says that it could not be checked and can be tried again.

**Text cannot switch it off.** What a page says is not in the question. What the user claims about permission is in it,
as data.

**A switch, but not for every filter.** The owner can switch the filter about violence off. The one about minors has no switch,
and the library ignores a request to leave it out. If it refuses wrongly, its text and cases are corrected.
`jarvisctl webchat filter` is the switch. It writes a file in the host's own state, which the server reads for each question,
so no page, account or tool of Jarvis Web reaches it. A file that cannot be read switches nothing off.

**Every road to the web counts:** searches, pictures, pages, Reddit, downloads, videos and commands in Jarvis Web, and what the terminal client asks the server
for, also for the callers of `jarvis --pc-audio` on any account. The server asks before the request leaves,
because the client and the sandbox are in the user's hands. Weather and time go to fixed services with a place,
and a preview of a site reaches only that site, so they are not checked.

## Consequences

- **Good:** the words decide nothing by themselves, and the two purposes are refused in any language the model knows.
- **Good:** a filter can be added, changed or switched off without touching a tool.
- **Bad:** each check is a model call. On 2026-12-22 the first wording took 0.93 s at the median on a
  busy PC and judged all 68 cases right (`tools/filter_bench.py`). On 2026-12-23 the two looks took 0.78 s at the median and
  3.2 s at the 90th percentile, also on a busy PC. They judged 168 of 175 cases right, most of them far harder: every allowed
  request passed, and everything about minors was refused.
- **Bad:** the model can be wrong in both directions, and somebody who hides the purpose well gets through.
- **Bad:** over HTTPS the server sees which site a command contacts, not what it asks for there. For a script, the filter
  has the command, the site and the user's words. Which other site answers behind an allowed one, and where that sends a command on to
  inside its connection, stay unseen. A new site it then contacts is a new question.
- **Bad:** a script that was written in an earlier request is judged by the command that starts it, not by what is in it.
- **Bad:** the headless browser follows a redirect by itself. The server judges the page it ends on before anything of it is shown, but the
  request to it has left. The same holds when a page moves on by itself later. What a page's own scripts load, and the redirects of a
  video's site, are not asked about.
- **Bad:** a page can show another site's content in a frame. It is neither asked about nor named: the text and the picture of
  the page carry the page's own address.
- **Bad:** Spotify gets the words of a music search unjudged. It is a fixed service, like the weather.
- **Bad:** a dangerous subject without a sign of its purpose is allowed, because weapons are not one of the two uses.

**Where it is asked so far:** the tools of Jarvis Web's Rust engine (`webchat/webfilter.py`), beside the server's work, before a tool gets
its call. A table says what each tool sends; a tool that is not in it is judged with all it was given, and a test fails until it is.
An address or post that an allowed search listed is not judged again.

A command is judged when it first contacts a site, with the site's name, before the name is looked up. A yes or a refusal
holds for that command and site until the request ends or the user says more. A question holds up nobody but the command that waits for it.

**Addresses that no call names** are asked about where they become known (`Found.leaves`, `web/found.py`): where a link of an open page
leads, another site a page, picture or download sends on to, and the pictures a page lists. A picture from an allowed
image search is free, but not where it sends on. A redirect within one site is not a new question, and `www.` and the bare name are one site.
That makes one site of `github.io` and `www.github.io`, too, which is accepted. A name that cannot be decoded stays as the browser writes it,
and an address without a site is never the same as another.

**An open page can move on by itself.** So whatever the browser shows, a picture too, carries the address that was read together with it.
If that is a site nobody was asked about, it is asked about first; on a refusal nothing is kept or shown and the browser is closed. A page that
changes to another site while it is read is not shown, and neither is one without an `http` or `https` address, such as a `blob:` that a page made.

**One request reaches at most 20 new sites** by commands, links and redirects. Each one is a question to the model, and a script that tries hundreds
would hold it. About these sites the model is asked at most 60 times, because every new address of a site is a question. Each look counts: eight pictures
that are all refused take 17. What comes after either limit is refused without asking, and Jarvis is told to go on with what it has. A refusal
stands when no second look is left.

**The owner is asked for again** when a run goes on after a restart: an account that is no longer the owner's is judged from there on.

The gateway judges what a signed-in computer looks up: `jarvis-web` in `api/gateway/research.rs`, and
`webchat/gateway_filter.py` for a request that the program hands on. The client sends only the search or
the address, so the words come from that computer's last model call: what the user said since the last finished answer. `contracts/cases/request_words.json` holds both languages to one result, and `jarvis-web` also
sends them with its question for a turn of the model. Each server
keeps them for five minutes, in memory only and in no log, with the addresses that its allowed searches listed.
A search that nobody judged, because it was the owner's own, adds none. The rules of the filters stay in the model server's cache
(`strata_prefix`), so that a look-up is judged without reading them anew. While the model server is off, `jarvis-web` answers at once
that the look-up could not be checked, and nothing leaves.
A client that is changed can send other words, or none. That is accepted, because the look-up itself is judged as it is. A look-up that says it is for people in
a call (`"callers": true`, [ADR 0078](0078-callers-talk-to-the-terminal-client.md)) is judged on the owner's account, too.

## Related

- [ADR 0067](0067-the-workspace-is-the-limit.md): what a request in Jarvis Web may reach
- [ADR 0068](0068-one-contract-folder.md): why the filters are files in `contracts/`
- [ADR 0072](0072-the-web-tools-move-to-rust.md): `jarvis-tools`, through which Python asks
- `host-rs/filter/`, `contracts/filters/`, `tools/filter_bench.py`
