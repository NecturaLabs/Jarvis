# ADR: Build every report and plan from our template, and make every other page a Site

**Status:** proposed
**Date:** 2026-12-22

**Amends:** [ADR 0061](0061-testers-run-jarvis-on-their-own-computer.md)

## Context and problem statement

An artifact was a file of any kind that the model wrote whole. For a report it read our template, about 32 KB with
its style and script, and wrote all of it back with its own words in it. That took long, and nothing kept the page
to the template: the model could change its style and script, or write a page that had nothing to do with it. A
shared artifact is public to everybody with its link.

The owner decided on 2026-12-22 that an artifact uses one of our templates for what it was made for, that Jarvis
only fills in the data, and that any other page is a Site.

## Considered options

1. The model gives facts and Markdown, and our code writes the page.
2. The model gives a small set of HTML elements, and our code cleans it.
3. The model goes on writing the page, and our code checks that script and style are the template's.

## Decision outcome

Chosen option: 1. Models write Markdown well, and no HTML of the model's ever has to be judged safe: whatever looks
like HTML in it is shown as text. Option 2 needs a list of what is allowed and code that enforces it. Option 3
keeps the long writing.

- **`host-rs/reports` writes the page.** It takes the kind, title, status, facts, sections and sources. Script,
  style and frame are its own files. Links lead to web addresses, letters or a section of the page, and a picture
  becomes a link, because loading it would tell its server who reads the page.
- **What the design shows has a form in Markdown.** A quote that opens the page is its main point, a `figures`
  block a row of numbers, a `chart` block a drawing with a table of its values, and `[1]` leads to the first
  source. In a plan, a heading with a list of tasks is a phase, and the tasks say how far it has come. A chart that
  is not understood whole is shown as text.
- **A page carries what it was made from** as JSON in a comment, so that a change names only the sections it is
  about. Since the page may be public, whatever Markdown would leave out, such as an address that nothing links to,
  is shown at the end of its section. A page that somebody edited by hand is not changed, because their edit would
  be lost. The model must have been shown what a report holds before it changes it.
- **Without the program there is no page.** Python does not have this a second time. The model is told that there is none and
  that Markdown can still be saved, and the user sees the failed step.
- **HTML stays readable, and nobody can add any.** Pages from before keep working. The file tool refuses to write
  HTML under `artifacts/`, and the page's own dialog makes Markdown and code.

## Consequences

- **Good:** a shared report can hold no script but ours, whatever the model read before it wrote.
- **Good:** the model writes the words and not the page.
- **Good:** a better design reaches every new report at once.
- **Bad:** a report cannot look different from the template. Such a page is a Site.
- **Bad:** code is coloured by one simple reading for all languages, less exactly than the model did it.
- How much time and how many tokens it saves is not measured yet.

### The terminal client

The client sends what a page is made from, and the server builds it: `report` stands in place of `content` when a file
is created or changed, and beside it when one is read. So the client holds no template, and each of any age gets the
design of today. It treats what a page was made from as text from outside, like any file it reads.

- **A client from before** sends the page itself. The server refuses it and names `jarvis update`, in words that also
  keep the model from saving the page elsewhere.
- **A server from before** misses the content of a report and saves nothing. The client says that the server is too old.
- **A new name makes no page.** The server refuses to rename another file under `artifacts/` to `.html`, because its
  content could be anything. An HTML artifact may get another name. No route moves a file to another folder.

## Related

- [ADR 0061](0061-testers-run-jarvis-on-their-own-computer.md): artifacts and sharing them
- [ADR 0068](0068-one-contract-folder.md): the limits and icons are in `contracts/`
- [ADR 0072](0072-the-web-tools-move-to-rust.md): `jarvis-tools`
- `host-rs/reports/`
