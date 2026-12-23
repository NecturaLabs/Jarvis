# ADR: Keep reminders and scheduled requests in Jarvis's own jobs file, said by the voice service

**Status:** accepted; amended 2026-12-23: what a service left is told of by the next; the same rules in Rust
**Date:** 2026-11-23

## Context and problem statement

The owner asked for reminders and scheduled things ("cron jobs"): a reminder said at a time, once or
again and again, and a request carried out later ("pause the music at midnight"). Three questions had to be
settled:

- where the jobs live and what runs them when they fall due;
- how a time is written: a cron line, or typed fields;
- what a scheduled request is when it runs: whose words they are, and what may confirm its actions.

Jarvis replies by voice only, so only the voice service (`jarvis run`) can say a job. The chat window and
`jarvis ask` must still be able to set one.

## Considered options

Where the jobs live:

- A systemd user timer per job (`systemd-run --user --on-calendar`), each starting `jarvis ask`.
- One private jobs file in the state folder, read by the voice service between requests.

How a time is written:

- A cron line or systemd calendar expression the model writes.
- Typed fields: minutes from now, or a time of day with a day or date, and a repeat from a fixed set.

What a scheduled request is when it runs:

- The owner's own request, run through the agent with the full policy.
- A new kind of text that needs a yes for any action.
- No scheduled requests, only reminders.

## Decision outcome

Accepted on 2026-11-23: one jobs file, typed fields, and a scheduled request runs as the owner's own.

- **The jobs file.** `~/.local/state/jarvis/schedule.json` (mode 0600), changed under a lock file beside
  it, so the voice service, the chat window and `jarvis ask` see one list. A timer per job would make Jarvis
  write systemd units for words the model wrote, run a second Jarvis process that cannot speak through the
  voice service, and leave units behind when Jarvis is removed. The voice service looks at the file at most
  once a second and only when it changed, so it costs nothing while idle.
- **Typed fields.** `schedule_add` takes `in_seconds` (up to an hour, a one-off job only; added
  2026-11-25 for timers under a minute), `in_minutes` (up to a week), or `at` (HH:MM) with `day` (today,
  tomorrow or a weekday), and `repeat` (`none`, `daily`, `weekdays`, `weekends`, `weekly`, or `every`
  with `every_minutes`, 5 to 1440). The schema bounds every value; a cron line would need its own parser to
  be bounded, and a small local model writes typed fields more reliably. At most 50 jobs, 200 characters
  each.
- **A scheduled request is the owner's own.** When it falls due, its words go to the agent as the owner's
  request, with every rule in place: the policy, the cap on actions and the audit. A question it asks is
  asked aloud, and nobody answering is a no; a `strong` action still waits for the confirm key. A new kind
  of text that needs a yes for every action would make most scheduled requests fail when nobody is at the
  PC, which is when they are wanted. Setting one already goes through the policy: when outside text (a web
  page, a file, PC audio) is in the conversation, `schedule_add` needs a yes, and the question reads out the
  whole request, so a page cannot schedule one the owner did not hear. With consent bypassed that yes was
  skipped; since 2026-12-01 such a request is serious, so it is asked even then, and refused when heard in
  PC audio (ADR 0033).
- **A job keeps where its request came from** (amended 2026-11-25, #43). The
  yes when a job is added is not always asked (`boundaries.bypass_consent`), and
  a yes then is not a yes to every action the job takes later. So each job records whether its request was
  heard in PC audio (`foreign`) and the origins of the outside text that request had seen (`outside`: web,
  file, memory and so on). When it falls due, a request from PC audio runs as PC audio, and one added beside
  outside text runs with that text counted as in the conversation: its side effects need a yes, and after
  file text so does sending words off the PC, as they would have when it was added. File text the
  conversation only remembered counts too: the request records it apart (`memory-private`), so the job
  still treats it as private when it runs where that conversation is not (amended 2026-12-01). A job the owner alone
  asked for still runs as the owner's own, unasked. A jobs file from before keeps its jobs as the owner's.
  Program names and window titles remembered from a process listing count too. A job's words are the
  model's, so an address in them is never one the owner typed, and the words of a job added beside outside
  text reach a later request as data when it is listed or cancelled. The audit records each job's
  provenance when it falls due.
- **Late jobs.** A job whose time passed while the voice service was not running, the PC slept, Jarvis was
  paused, or the owner was dictating or in a meeting, is late. A one-off reminder is still said up to six
  hours late, and says how late it is. A scheduled request or a repeating reminder more than ten minutes
  late is not done but audited as missed, and a repeating job moves on to its next time: a request run hours
  late ("pause the music at midnight", at breakfast) does the wrong thing.
- **How a run went.** Beside the jobs, the file keeps each job's latest result and when: missed,
  started, completed, stopped, declined (the owner said no and nothing was done) or failed (the model did
  not answer, or time ran out before any action succeeded). "started" is written before the job runs, so
  a run Jarvis never finished stays "started", shown as not known, and is never retried: the job was
  already moved on or removed when it was taken. A result is kept while its job is listed and for a day
  after, at most 100; cancelling a job drops its result. That a job came due is kept until it is run or cancelled,
  as only that lets it run; the list tells of it for a day. `schedule_list` reads them, so the owner can ask
  whether a job happened.

### Consequences

- Nothing is said while the voice service is stopped. Setting a job from the chat window or `jarvis ask`
  says so when the service is not running.
- Nothing is said while the owner dictates or a meeting runs; due jobs wait for it to end, and the late
  rules apply to the wait. A job waiting so can still be cancelled, and is then not said or run.
- The words of each job are kept in the jobs file until it is said or cancelled (and for a day after it ran,
  with its result), and in the audit log with the `schedule_add` call that set it ([privacy](../privacy.md)).
- A reminder is said even at the lock screen and over other audio, like an alarm. A scheduled request then
  asks its questions aloud like any other.

## Amendment (2026-12-23): what a service left is told of by the next

A job whose time came is done once, or Jarvis says that it may not have been.

- **Held when the service ended.** The next service takes up what the last one had taken and not begun. The late rules
  apply to it as to any other. A stop or a pause begins no other job: what has not begun waits for the next service,
  or for the end of the pause.
- **Begun and never ended.** Jarvis says once, after the restart, that the reminder may have been missed or that the
  request may not have been done. It is not done again: nobody knows how far it came. A job that the end of the
  service cuts off is told of in the same way, and a request that a pause cuts off as soon as the pause is over. Until
  that is said, a repeating job is not given again. Before, only `schedule_list` told of it.
- **The jobs file cannot say.** A held job is not done then, as it may have been cancelled. Jarvis says that it may
  not have been done.
- **Told of is over.** A job that Jarvis said may not have been done is never done after that. It is noted as stopped,
  not as missed, since a time that was missed may come again. When the file could not be read or written just then,
  the store keeps the job and notes it with its next write, and looks once a second until that succeeds. Only a
  restart before that forgets it.
- **A reminder more than six hours late** is told of once, as one that may have been missed. A repeating one is not,
  as its next time comes.
- **A damaged file.** It is set aside, and the new one starts with a reminder that is due at once and says that the
  others are lost. So it is said once, whichever process found it, and what holds for a reminder holds for it. A file
  whose `jobs` is no list is damaged as a whole. When only an entry is damaged, the others stay, the file is copied
  before the entry goes, and the log names the copy.
- **Which job, and which time of it.** A job is known by all that the file says of it. Its number alone does not do,
  since a jobs file that was damaged or removed counts from 1 again.
- **A clock that was wrong.** One that was ahead may have set the next time of a repeating job too far off. So the
  store also looks for a time that came since its last look. How long ago that was, a clock says that nobody can set
  and that goes on while the PC sleeps (`CLOCK_BOOTTIME`): the wall clock of then may have been wrong in either way. A
  look that could not read or write the file does not count. A time that was done or told of does not come again. An
  `every` job is judged so only once it came, as its first time may rightly be far off. The file keeps the later time
  until the job comes, because the clock of the moment may be the wrong one. Taking a job is always written, also when
  its next time stays the same, as it does after a clock that was ahead by a day or less.
- **A clock that was just set.** A look at which the wall clock and that steady clock have moved apart by a second or more
  takes nothing and does not count. The clock may be wrong for that one look, and the time since the last look cannot be
  laid onto it. The next look, a second later, goes by the new time. A clock that stays wrong for longer is believed.
- **Several times that passed.** When more than one time of a repeating job passed since the last look, the latest one is
  judged and stands for the others.
- **A look that failed is made again.** After a look that could not read or write the file, the next one reads it again.

## Amendment (2026-12-23): the Rust program keeps the same rules

With `[tools] schedule = "rust"` the program `jarvis-tools` reads and changes the jobs file (`host-rs/schedule/`,
[ADR 0072](0072-the-web-tools-move-to-rust.md)). Rust is the default since 2026-12-23, and Python does each call that the program does not take.
So both must decide the same, and what one side decided the other never decides again.

- **One set of rules.** All of the amendment above holds for the program too: a job is compared as a whole (`Job::is_same`),
  a time before the one in the file is found by the crate's own `earliest`, the latest of several times that passed is
  judged, and a change of who may read the file counts as a change of it (`st_ctime`, in the stamp that the voice
  service compares).
- **The program remembers nothing.** What a store knows besides the file (whether it looked yet, what an earlier service
  left, what was told of and could not be noted, how far the clocks were apart, when each job was last looked at) stays
  in Python's `JobStore`. It goes along with each call and comes back in each answer (`memory`), also when the
  program did nothing. So the program can end at any time, either side can do the next call, and a program that is
  started again beside the voice service takes no running job for one that was left. Only the voice service itself
  makes a first look.
- **A lost answer.** When a look's answer does not arrive, jobs may have been given out without a word. The next look
  gives again all that came due and has not begun; `begin` lets each run once. It does not go by when the answer went
  missing, as the clock may have been set since. Python makes that look, since a program that fails inside may do so
  each time. When the program had set a damaged file aside, that look says so.
- **A file that another program holds** is waited for at most five seconds, and half a second as the voice service
  looks for jobs or begins one, as it hears nothing meanwhile. Then the call changes nothing and says so, and the voice
  service asks again after ten seconds. A job that could not begin is kept until then, and the late rules apply to
  the wait. This holds for Python too.
- **A program of its own.** One that does not answer in time is ended with all that it runs, so the reminders share
  none with downloads, pages or songs.
- **When to look** (`may_be_due`) stays in Python: it runs between two frames of sound, where a call to a program costs
  too much.
- **What counts as an entry.** Both sides leave out the same entries of a file that a hand changed: a number in
  quotes is no number.
