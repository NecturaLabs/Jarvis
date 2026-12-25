# ADR: Look at an uploaded file in a sandbox, and keep no programs

**Status:** accepted
**Date:** 2026-12-25

## Context and problem statement

People want to give Jarvis Web any file, in a message and in Files. The page took PDF, Word and Excel files as Base64 of up to 16 MiB,
and only while no request ran. The owner decided on 2026-12-25 that any file may come but programs, that scripts and source are fine, and
that nothing a user does in Jarvis Web may happen outside the workspace of that user.

A file name proves nothing. An archive can hide a program, and opening an archive that somebody made is itself a risk.

## Considered options

1. Go by the content, look into archives in a sandbox of their own, and leave the programs out.
2. A list of file endings. A program with another name passes.
3. A virus scanner. ClamAV recommends 3 GiB of memory, and it says nothing of new or self-made programs.

## Decision outcome

Chosen option: 1.

- `host-rs/kinds` tells programs by their first and last bytes: those of Windows, Linux and macOS, installers, app packages, disk images and
  shortcuts. A name counts only for the few kinds without a mark. Scripts, source, Java classes and WebAssembly pass.
- It looks into zip, tar and gzip, one archive inside another. A zip or tar loses the programs in it, and the user is told their names.
  Documents with macros, archives with a password, damaged ones and kinds that are not read here do not pass, with what to do instead.
- `jarvis-web look` does this in `bwrap`: without a network, a folder, or more than 1 GiB of memory and 20 seconds of the processor. The
  server passes bytes on and never opens an archive. If the look fails, the file is not kept.
- It decodes a picture for the model the same way and hands back its pixels as a new PNG or JPEG. That copy, made by the sandbox, waits with the
  chats of the account.
- A file for a message waits in `.uploads` on the account's own workspace disk for a day at most. When the message is taken in, the file
  moves to `attachments/`, and the message gets a line with its path. So the model, the queue, and the kept chat need nothing new.
- The look runs for what the page and the terminal client send. The terminal client gets no program from a workspace, since it would lie
  outside every sandbox there. A page's user may download one they built, and is told what it is. A hosted site holds none.
- Commands and their downloads are not looked at. They bring programs all day, and those run in the sandbox alone.

## Consequences

- **Good:** a program does not arrive as a picture, and a file from outside is opened in a sandbox only.
- **Good:** files can be sent while Jarvis works, since a new file replaces none.
- **Bad:** this does not judge what code is for. Source that does harm passes, and so does a program that is written as text.
- **Bad:** 7z, RAR and other archives have to be packed again as a zip.
- **Bad:** each file that is no plain text costs the start of one sandbox.

## Related

- [ADR 0071](0071-the-engine-is-a-process.md): the sandbox of the commands
- [ADR 0079](0079-two-uses-the-web-is-refused-for.md): what the web is refused for
- `host-rs/kinds`, `host-rs/web/src/workspace/looked.rs`, `waiting.rs`, `host-rs/web/src/api/upload.rs`
