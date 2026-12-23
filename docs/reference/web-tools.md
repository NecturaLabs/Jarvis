# The time, weather, web and Reddit

The detail behind [the architecture map](../architecture.md): what each module owns and must not do, in full. If it differs from the code, the code wins; please fix this page.

## The time, weather, web and Reddit

### `web/zones.py`

**Owns.** A country's clocks from the time zone database on the PC (`zone.tab`, `iso3166.tab`, `zonenow.tab`, the system's copy or the `tzdata` package's): `find_country` by its names (accents dropped), `clocks` one zone for each time it shows now, east to west, named by its largest city (`_PRINCIPAL` where the database's ranking names a smaller one).

**Must not.** Send anything off the PC.

### `web/zonetimes.py`

**Owns.** `zone_times_note`: the times a search result or a page gives with a zone beside them ("11 AM PST", "19:00 UTC"), at most `MAX_TIMES`, each on the owner's clock and said as ahead or past, with the time now. `web_search` and `web_read` add it as Jarvis's own note under the outside text, so the model works out no offset itself. Each is read as today's in its own zone; a date the page names is not read. "PT", "MT", "CT" and "ET" follow summer time.

**Must not.** Guess at a zone name that stands for several zones (IST, BST), or change the text it read.

### `web/regions.py`

**Owns.** US states, Canadian provinces and territories and Australian states and territories (`find_region`), each with its main city's point and time zone, so the time and weather in one are that city's: the geocoder finds places, not regions. Plain "Georgia" is left to the country, plain "Washington", "Quebec" and "Victoria" to the geocoder, with the region as the other reading (`also_meant`) that `time_now` adds when its clock differs; the configured home never comes here.

**Must not.** Send anything off the PC.

### `web/ops.py`

**Owns.** `WebOps`: `address` (the address a call names by result number or `url`, as `admit` returns it; `open_url` in `pc/apps.py` opens that), `time_now`, `weather`, `web_search`, `web_read`, `reddit_search`, `reddit_read`, their shortcuts and spoken sentences, and the addresses and thread ids recent searches returned (behind one lock, since the look-ups run side by side), forgotten with the conversation (`reset`), with every result a search listed kept under a number of its own for the conversation (`Numbered`: a second search goes on from the first's last number, concurrent searches take disjoint ranges under the lock, the newest 60 are kept, and a number is never given twice, even after a reset, since a resumed conversation's remembered work still shows the old ones) so `web_read` and `reddit_read` take `result`, that number, beside the address or post id; any public web address may be read (ADR 0053): one the model writes another way than a search printed it (capitals in the host, a default port, a fragment, a trailing slash, the case of a percent-escape) is read as the address the search returned, and any other is read as asked; `reddit_read` reads any post id of the right form; a Reddit thread's address is read from the archive by its post id, since nothing is requested from the address itself; a read that fails with a 403 or finds no text says not to retry it in this request, and, where the channel offers `browser_open` (`WebOps.browser_offered`, set by `channel_registry` once its tools are known: the channel's `browser` key is on, agent-browser is installed and `browser_open` is not in `off`), a page with no text says it may build its text with scripts and that `browser_open` can show it (`web_read` runs no scripts), gives what the search said of that page and up to three results of the same search not yet read (by number, with their snippets), as outside text, and a site that answered 403 is not asked again, for any of its pages, or through a redirect from another site, until the conversation is forgotten (a site is known by its host as the request reaches it: IDNA-decoded, in lower case, without a trailing dot, so every spelling of it is one site; a 403 on a picture fetch itself does not mark its site, since a picture's address comes from outside text and a missing object or a hotlink rule answers 403; a page's picture, a picture an image search lists and a redirect of either into such a site are held to the same check: not offered, listed, fetched or followed; `Found.blocked`, `Found.unreadable`; `Found.listings` keeps what each search said of each result by its number, so an address two searches returned is offered with the results of the search the read named, or else the newest); `see_pictures`, which fetches up to eight pictures for the model to see itself (`Result.looks`, outside pictures): by the picture ids (`i1`…) an image search or a read page listed, or at an address `address` allows (a picture's own, fetched as a picture first when its name ends like one, or a page's, whose pictures are taken: its own `og:image` first, then what it shows), each through `PageReader.picture` under the same refused-site check, two at most at `MAX_SIDE` and more at 1,280 pixels so eight fit the context, metadata dropped; `web_read` lists a page's pictures (its own, then up to `MAX_PAGE_IMAGES` `<img>` it shows, hidden ones, data addresses, SVGs and ones said to be under 64 pixels left out) with their ids and alternative text, up to 12, in every channel; in the chat also `image_search` and `show_image`, with the same picture ids. A page longer than the read's room gives its parts that best match `find` when the read names it, else the search that listed it (`web/passages.py`, with a note saying so and that `find` reaches another part), so a later read of a page kept for the conversation can give a part the first read left out; an address no search listed, read without `find`, is cut at its start. A search reads its first `research.read_ahead` results ahead on background threads (`jarvis-read-ahead`), never a Reddit thread, a page kept or being read, nor one that failed or on a refusing site; a read of such a page waits up to 20 s for it (`Found.ahead`) and fails as it did when the site refused or the page had no text, and a page read for a conversation forgotten meanwhile is not kept. Where the channel offers the browser (`WebOps.browse`, set by `browser_ops`), a page with no text or a 403, read now or ahead, is read once more in `PageBrowser`, once per address in the conversation (`Found.browsed`); its read says so ("read in the browser"), and its failure leaves the plain read's error, without the `browser_open` hint. A page on a site that answered 403 is tried there too, once per address (the owner's choice, 2026-12-09); a site that refuses the browser as well is not browsed again in the conversation (`Found.browser_blocked`). `web_search` with `read` (1 to 3, `MAX_READ`) also reads its first that many results that are not Reddit threads, side by side, whatever `read_ahead` says, waits for them `READ_WAIT_S` (2.5 s) at most and gives each one's best parts for the search after the list, its share of the room being what the list leaves of `page_chars` (at least 400 characters), with its result number and site; a page not read in time is said to be not read yet (a `web_read` of it then waits for it), and one that failed says why.

In Web chat each worker tracks failed web and Reddit searches separately
for the current request. After three failures without a success, it stops
starting searches through that tool. Calls already in progress can finish.
Before the limit, a successful response resets the count even if it has
no matches. A late response cannot reopen a paused tool. A matching
checkpoint preserves the count. New instructions reset it.

For the voice (`spoken`, set by `channel_registry`), `web_search`, `web_read`, `reddit_search` and `reddit_read` offer `progress`, the model's line about its work said while the call runs, and the two searches `depth`, which can make the request thorough ([ADR 0045](../adr/0045-model-narrates-its-research.md)); both are the agent's arguments and never reach these operations.

**Must not.** Reach anything but a public address on port 80 or 443, or fetch a picture id no search or read page listed. Pass search, page or Reddit text on as trusted, or put outside text into a weather or time answer.

### `web/guard.py`

**Owns.** `public_client`: an httpx client over httpcore pools (HTTP/2 offered first; a GET answered 403 is asked once more over HTTP/1.1, since offering HTTP/2 from this client draws bot challenges from sites that answer HTTP/1.1, measured 2026-12-09, and a site that then answers is asked over HTTP/1.1 from then on, the newest 256 such remembered) whose every connection is resolved (within 5 s), checked to be a public address on port 80 or 443 and on none of this PC's own networks (`own_networks`, from Linux route and local-address data, including embedded IPv4: mapped, NAT64 and IPv4-translated). Unavailable data blocks the connection. Successful connections are pinned to that address; a request that names `within` seconds has every read, write and handshake cut at that time, so a server sending one byte at a time cannot hold it; `read_capped` for the 1 MB cap on service answers, counted on the bytes inflated one step at a time.

**Must not.** Follow a redirect itself, use a proxy from the environment, or send anything that names the owner.

### `web/rustclients.py`

**Owns.** `chosen_clients`: with `[tools] web = "rust"`, the search, Reddit and page clients whose requests the program
`jarvis-tools` makes (`toolprogram.py`, [ADR 0072](../adr/0072-the-web-tools-move-to-rust.md)), and `RustTools`, which
also gets `time_now` and `weather` answered whole. Each client keeps Python's own code for what is done with an answer,
and for the whole call when the program has none. The result numbers, the pages kept and the sites that refused stay
in `WebOps`. Both sides are held to `contracts/cases/web_*.json`.

**Must not.** Try again what the program refused; give a page read that Python takes over more time or redirects than
were left; start another call over after more than `AGAIN_S` (5 s); shorten the Reddit archive's pause; make a call
again after the program ran out of time.

### `web/page.py`

**Owns.** `PageReader`: one redirect hop at a time with each address checked (and, when the caller gives `refuse`, a redirect into an address it refuses is not requested: a 403 from that address, which `WebOps` uses for a site that answered 403 earlier), an error status's body never read, so its status is always kept, 15 s for the whole read, the response headers too (each read its own deadline, so reads side by side never stretch each other's), a 2 MB cap counted after inflating gzip (every member of it) or deflate itself, text types only (HTML, plain text and Markdown, which the `Accept` header asks for first, and JSON, read as plain text; an answer with no `Content-Type` is HTML when it starts like HTML, plain text when it holds no binary bytes, else refused), read in the header's charset, else a byte order mark's or the page's own `<meta>` one (a name that is not a text encoding, such as `hex`, counts as none), else UTF-8, trafilatura's main-text extraction (its cross-page duplicate check off, so a page read again is read whole), the page's structured data when that finds no text (`web/structured.py`) and the page's own picture (`og:image`) at a full, checked address; `picture` fetches PNG, JPEG, WebP, GIF or BMP the same way, up to 8 MB, and takes `refuse` too, which also applies to the address itself; the text a page hides (the `hidden` attribute, `aria-hidden`, inline styles that hide text or shrink it to nothing) is dropped before extraction, and `hidden_parts` with `without_hidden` filters headless browser text and elements within element and search budgets. A Markdown answer (`text/markdown`, `text/x-markdown`) is the page's text as it is: tidied only in line endings and blank runs, with its HTML comments and the raw HTML it hides (by the rules above) taken out, never passed through an extractor, titled by its first `# ` heading outside code, and cut at the same 2 MB cap. A failure is a `PageError` carrying the HTTP `status` the site answered (0 when none); a page with no text to give is the `NoTextError` subclass.

**Must not.** Read past the cap or the deadline, or open another scheme, port or a URL with a password, or one httpx cannot make a request of.

### `web/structured.py`

**Owns.** The text of a page that shows none to a plain fetch, from the data it carries: `<script type="application/ld+json">` blocks and a Next.js `<script id="__NEXT_DATA__">` block. For JSON-LD, a node of a content type (Article and its kinds, WebPage, Product, Recipe, Event, FAQPage, QAPage, Question, Answer, HowTo and its steps, Review, Book, Movie, Course, JobPosting, SoftwareApplication, VideoObject, ItemList) gives its `headline` or `name`, its `description`, `abstract`, `articleBody` and `text`, then `recipeIngredient`, `startDate`, `endDate` and `price` with its currency, and the nodes it leads to (`@graph`, `mainEntity`, `acceptedAnswer`, `suggestedAnswer`, `recipeInstructions`, `step`, `itemListElement`, `offers`, `location`); an organisation, web site or breadcrumb gives nothing. For a Next.js block, the strings in `props.pageProps` that read as someone's words: at least 40 characters, no address or path, no unbroken run of letters and digits (hash, token, base64, slug), mostly letters and not code. Markup in a string is taken out and entities read. `json.loads` only, never run: at most 16 blocks of 1 million characters, 20,000 nodes and 12 levels (8 for Next.js) walked on a stack, not by recursion, each line once, 100,000 characters of text; JSON that does not parse or is nested too deep gives nothing. `PageReader` uses it only after both extraction passes found no text; what it gives is page text like any other, outside text.

**Must not.** Run anything a page holds, recurse without a limit, or read a block it cannot bound.

### `web/proxy.py`

**Owns.** `EgressProxy`: an HTTP proxy on 127.0.0.1, one for each browser session, the browser's only way out: `CONNECT` tunnels and plain-HTTP requests (sent on with `Connection: close`) only to hosts whose every address is public, on port 80 or 443, connected at the address checked (`guard.public_addresses`); a random credential of its own each (`407` without it), 200 MB for a session, 48 connections at once with up to eight awaiting authentication (at the cap, the tunnel quiet longest, 2 s at least, is closed to let a new one in), request heads up to 16 KiB within two seconds, 16 name lookups at once, and the hosts it refused (`was_refused`).

**Must not.** Serve another program on this PC, reach this PC, the home network or any other port, or read or change a tunnel's bytes.

### `web/browser.py`

**Owns.** `Browser`: one headless agent-browser session, started on first use: its throwaway folder in `$XDG_RUNTIME_DIR/jarvis/browser/` (an empty agent-browser config, the default-deny action policy, the profile, a read-only download folder, so a download a page starts fails, and the browser's own home, XDG and socket folders), a session name of its own for each launch, the proxy with Chrome forced through it (loopback too, no name resolved by Chrome, no WebRTC UDP, no QUIC), a minimal environment (no display, no sound server, no version check), commands sent as one `batch` each, what the page shows (`View`, excluding ambiguous snapshot refs), and closing after `idle_close_s` or at exit, sweeping folders whose browser has ended at launch and exit.

`PageBrowser` reads a page `web_read` found no text on (#164): a `Browser` of its own per read, closed after it, one read at a time, its policy alone also allowing `evaluate` for one fixed expression, the status of the page's own document (`Browser.read`); a status of 400 or more is a `PageError` with it, a page showing no text a `NoTextError`.

**Must not.** Open anything but a plain http or https address, run a page script (but `PageBrowser`'s status expression, which no model or page text reaches), upload, download, set cookies, open a tab, type into a hidden or file field, type anything but a `password` into a password field, or act on an element the page no longer shows as it did.

### `web/browserops.py`

For a Web profile, the [private preview](../web-chat.md#profiles-and-tools) alone accepts
key presses, wheel input, resizing and reload. `web/inspection.py` supplies fixed geometry
and focus measurements. `webchat/proof.py` records which checks apply to the current files.

**Owns.** `browser_open` (an address `WebOps.admit` allows, or the open preview's own address, opened in the preview, a link the page shows, or another part of the page), `browser_act` (runs at once, [ADR 0041](../adr/0041-nothing-asks-before-an-action.md); `prepare` binds the element, its page and link destination, so the audit and the act name the same one; a password it types is `[password]` in all that is kept or shown, [ADR 0016](../adr/0016-headless-browser.md)) and, in the chat, `browser_screenshot`; closing the browser when the conversation is forgotten.

**Must not.** Pass page text on as trusted, or open an address `web_read` would not.

### `web/preview.py`

**Owns.** `FolderServer`: one project folder verified against `Boundary.writable` after opening, served on 127.0.0.1 (GET and HEAD, up to 20 MB a file, regular files only, nothing hidden, private or reached through a link out of the folder; a request must arrive within 10 s and at most 48 are served at once, the rest closed unanswered); `preview_browser`: a browser session that opens only that origin, with a proxy reaching only that port.

**Must not.** Serve anything outside the folder, or let a preview reach the internet or another local port.

### `web/forecast.py`

**Owns.** How `time_now` and `weather` put their answers into words: `spoken_time` and `spoken_date`, `utc_offset` (a clock's zone as `UTC+2` or `UTC-3:30`, which `time_now` tells the model in its note with the time in UTC, so a time given in another zone is converted before it is compared; the text that may be said stays the time alone), `place_named` (a place with its country, and the city a region is answered at), `spoken_list`, `weather_result` (now, today, tomorrow or the week, for the model and as one spoken sentence) and `hour_result` (one hour of today or tomorrow); the wind and the rain are said only when strong or likely enough, or asked for.

**Must not.** Take free text from a forecast: it words numbers, codes and checked names only.

### `web/outgoing.py`

**Owns.** `refusal`: whether a search query may go to the engines ([ADR 0009](../adr/0009-lookups-without-a-yes-and-searxng-idle.md), amended 2026-12-08 and 2026-12-23). Secret-shaped text (`looks_secret`) never; after outside text in the request or the conversation it remembers, or in a request heard in PC audio (`after_outside`), no e-mail address, phone number (nine digits or more written as one: a leading plus, a dash, dot or bracket, one run, or space-split groups starting with 0), address on this PC or a private network (an IP address that `jarvis.web.guard.is_public` refuses; `localhost`, `.local`, `.lan`, `.internal`, `.home.arpa`) or owner detail (`[owner]` name, birthday or about, whole or four words of it in plain form), nor a run of `MIN_QUOTE` (20) characters of a kept long-term memory in plain form that the owner's own words of the request don't hold (`quotes`, over `WebOps`'s `memories`, the registry's `MemoryOps.like`: the memories the store ranks closest to the query). `WebOps._may_send` runs it before `web_search`, `image_search` and `reddit_search` (query and subreddit) send anything; a look-up outside any request counts as one after outside text. `check_place` holds the place of `time_now` and `weather` to the same rule, except for the owner's details and memories, before the program or Python looks it up. Characters that never show are both dropped and taken for a space (`_shown`), and percent signs are undone (`_forms`). Look-alike letters count as Latin ones (`_alike`), and a known key or a card number cut over the words is one (`_cut_key`, `_cut_card`). An address in the query is looked at as `Addresses` does. More than `MAX_SHOWN` (4,000) characters are refused. Held to `contracts/cases/outgoing.json`, like `search_refusal` and `place_refusal` of `cli-rs/outgoing`, which the terminal client and `jarvis-tools` use. The program checks after Python, never instead.

`Addresses`: whether an address the model names may be opened (`check`, run by `WebOps.admit`), and whether the audit log may show it (`withheld`, over the tools in `ADDRESS_ARGS`). `Given` holds the addresses the conversation gave, as digests, the newest 500: those in the user's words, in searches and pages (`from_web`), and, while no text of the web is in the conversation, in what a preview, a file or a command gave (`from_work`; `heard`, told by `Registry.heard` at the start of each request that is not scheduled, when the user adds words, and with each result whose origin is in `policy.GIVES_ADDRESSES`). Jarvis Web keeps the newest 120 with the chat (`WebTurn.state`, also for a turn that opened nothing). `address_refusal` checks any other for secrets, decoded and part by part, unless it is on this PC. Personal details in an address are an instruction to the model (`NO_DETAILS`), and no check. Limits and words come from `outgoing` in `contracts/web.json`. Held to `contracts/cases/addresses.json`, like `cli-rs/outgoing`, which has the same rules for the terminal client.

**Must not.** Name the refused text in its reason, or rewrite a query instead of refusing it.

### `web/found.py`

**Owns.** `Found`, what one conversation's look-ups found and every mode of a channel shares, behind its lock: the numbered results (`Numbered`), what each search said of them (`Listing`), the pages read and being read ahead (`Ahead`), the sites and pages that failed, the addresses that were given (`Given`), and the count of forgettings; `REMEMBERED`, how many of each are kept. `WebOps` changes it, and `Addresses` what was given.

**Must not.** Keep any of it past the conversation's `reset`, or reach the network.

### `web/passages.py`

**Owns.** `best`: a page longer than the read's room cut to its paragraphs that best match the search that listed it (BM25, k1 1.5, b 0.75, over the page's own paragraphs, words of two letters or more), kept in page order with the first paragraph when it takes at most a quarter of the room, `[…]` where paragraphs were left out. A page that fits, a one-paragraph page, or one sharing no word with the search is returned as it is, for the usual cut at its start.

**Must not.** Add words of its own to a page's, or choose by anything but the search's words.

### `web/searxng.py`

**Owns.** The client of the local SearXNG (`deploy/searxng/`): JSON results, broken and repeated links dropped; `find` adds up to two of SearXNG's direct answers (an answer box, an infobox), each one line of at most 300 characters, which `web_search` lists before the results; `images` for its image category (each picture once, on a standard port, with the size the engine reported). Each search logs, at INFO, the names of the engines that gave results and of those that did not answer, never the query or what an engine said.

**Must not.** Reach anything but the loopback URL in `research.searxng_url`.

### `web/openmeteo.py`

**Owns.** Open-Meteo's place lookup and forecast (hourly values only when an hour was asked about), taking only numbers, WMO codes, times of a fixed shape, a checked time zone and a two-letter country code; a chance of rain the service left out stays unknown and is not said, never read as 0 percent.

**Must not.** Return a place name or any other free text from the answer.

### `web/arctic.py`

**Owns.** The Arctic Shift archive: posts by id, top-level comments by score, a thread's comments in one `/api/comments/tree` request. Requests start at least 0.5 s apart whichever thread asks (a shared pace, clock and sleep injected for tests) and, when an answer says `x-ratelimit-remaining` is 0, wait for `x-ratelimit-reset` (at most 3 s) first. A post and a thread's comments are kept for 30 minutes (64 of each), so reading the same thread again makes no request; a failed read is never kept. The archive is shared and answers 429 when it is read too often, each look-up on its own: one that frees up within 3 s is waited for once, by one caller (another is told it is busy meanwhile); otherwise `RedditBusyError` says for how long (`x-ratelimit-reset`, or `Retry-After` in seconds or as a date, else 30 s; 1 to 300 s) and that look-up is refused without a request until then. When both headers are valid, the longer wait wins. A short reset has a randomized minimum of 500 to 999 ms. A second 429 starts a cooldown of at least 30 seconds. Any other failure (no answer, an error status, an answer that is too large, is not JSON or has no `data` list) leaves that look-up alone for 30 s in the same way, so the model's "don't try it again" holds. `reddit_read` still reads a thread's comments when its post look-up fails, under the title the search listed (`Found.post_heads`), and a failed read says which part could not be read and why.

**Must not.** Ask for an id or subreddit that is not plain letters and digits.

### `media/watch.py`

**Owns.** `watch_video` (#112): one video, from any public web address (`WebOps.admit`) or a file `files.Boundary.readable` allows (opened once with `files.open_regular`, from `/` following no link and refusing a hard link, and handed to the sandbox as that open file, `bwrap --ro-bind-fd`), only for the owner's own request (`refuse_unless_owner`: PC audio needs the owner's grant; a job the owner scheduled may), up to `MAX_WATCH_S` (an hour) at a time, a part of a longer one by `start` and `end`. A link is downloaded at 720p by `download.run_job` in `media_download`'s sandbox and proxy (a 1.5 GB byte cap, ten minutes), with the site's facts printed by yt-dlp into the private folder; when the site's bot check refuses it, it is asked once more as YouTube's `web_embedded` and `android_vr` players (`OTHER_PLAYERS`), which need no proof-of-origin token. FFprobe and FFmpeg run in a sandbox of their own (`sandboxed`: `bwrap --unshare-all`, so no network at all; `/usr` read-only, the call's private folder the only one writable, a file on the PC bound read-only at `/in/video` by its descriptor; a user scope with 2 GB of memory, 256 tasks, CPU weight 20 and a runtime cap): one probe, one pass that writes the sound as raw 16 kHz samples and counts cuts between shots (scene score over 0.3), and one that takes the frames (`FRAMES`, 8, up to 16, spread evenly, at most 1,280 pixels) on a thread beside it. The sound is transcribed a minute at a time, cut at the quietest tenth of a second within 5 s of each mark, a quiet piece skipped, by `voxtype transcribe` with Jarvis's own `voxtype-video.toml` (the speech engine's settings, no short window, no language list). Returns the facts, the transcript marked with when each piece starts, and the frames as `Result.looks`, from the web or a file (`Origin.WEB`, `Origin.FILE`); the time it took is the request's waiting (`Request.waited`). One video at a time on the PC: a lock in the process and an `flock` on `video/.watching` under the live profile's state folder, whatever profile the process runs in, which the web chat's server shares (a second call is told to ask again after it); a hard link is refused under home, as `read_file` does, and anywhere in a web chat workspace; the private folder (under `video/`) is removed when the call ends, one left by a crash is swept an hour later, and a stopped request stops the passes and the transcribing.

In the web chat the tools' sandbox (`toolhost.py`) hands a call of `watch_video` to the server (`media.watch.RELAY`, `webchat/videos.py`): a `{"watch": …}` line out, a `{"watched": …}` line back on its input, numbered so a late answer is never taken for the next call. The server (`VideoHost`) validates the call against the schema again, takes only a web address or a path under `/workspace` mapped into that profile's workspace, watches it with `watch_admitted` under a request that the turn's stop cancels, and the sandbox checks the frames again (`prepare`). The turn's time limit leaves the watch out (`TurnVideos.spent`), up to two hours a turn, and a turn watches at most three videos. The call runs in a request that is not the owner's (`foreign`), so no owner-only check passes in it. A second call while one runs is none Jarvis makes and ends the turn (`WorkspaceError`). Lines to the sandbox are written without blocking (`write_within`), and one that does not read one within 10 s is ended. The owner's `deny` for `watch_video` holds here too (`VideoHost.offered`). The server logs each watch. ADR 0046's amendment records the decision.

**Must not.** Download from an address that is not public, or watch a file the read roots do not hold; give FFmpeg or FFprobe a network, the owner's files or a shell; play sound or open a window; keep anything it made.

### `media/rustmedia.py`

**Owns.** `RustDownloads` and `RustWatcher`: `media_download` and `watch_video` with `jarvis-tools` doing the work, when
`[tools] media` is `rust` ([ADR 0076](../adr/0076-videos-move-to-rust.md)). `downloads`, `watcher` and `operations` choose, for
Jarvis and for Jarvis Web's server. Python checks who asks and for what, turns the sound into words, prepares each
frame and says how a download ended.

**Must not.** Give the program an address or a file before the check. Start a download again that the program had
started.

### `media/download.py`

**Owns.** `media_download`: one video (up to 1080p, H.264 and AAC where offered, as MP4) or only its sound, from an address the owner wrote or said in their own words of the request (`web.ops.written_addresses`), refused for PC audio, a scheduled job, a microphone request PC audio played over (`pc_overlap`), and any request outside text came into. The system's `yt-dlp` runs as a job of its own, one per process: in a user scope (`systemd-run --scope`, 2 GB of memory, 64 tasks, killed after an hour even if Jarvis is gone) and inside `bwrap` with no network of its own, an empty home, `/usr` and `/etc` read-only and only its private folder writable; `--ignore-config`, `--no-plugin-dirs`, `--no-cache-dir`, no playlists, nothing live or longer than three hours. A bridge in there (`BRIDGE`) listens on the sandbox's loopback and carries each connection over a Unix socket in the runtime folder to an `EgressProxy` of the job's own (3 GB in all), so yt-dlp, FFmpeg and Node reach only public addresses on ports 80 and 443. The address reaches yt-dlp in a file and the proxy's credential in a file the bridge deletes once read, never on a command line. The one file it made is checked to be a regular file, not a link, and moved into `~/Downloads` (the sandbox profile's own folder in the sandbox) under a name that takes no other file's place; private folders a dead job left are swept. The call returns at once; how it ended is said by the voice service (its notices) or shown in the chat window; `jarvisctl -p` and `jarvisctl acp` do not offer it (`NO_NOTICE`).

**Must not.** Take an address from a page, a file, a search result or PC audio; reach this PC or the home network; read the owner's files, `yt-dlp` config, plugins or cookies; overwrite a file.
