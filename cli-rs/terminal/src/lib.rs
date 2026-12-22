//! Native interactive terminal for Jarvis. The caller owns the agent, tools and storage.
//! See the crate README for the JSON messages accepted by `run`.
#![forbid(unsafe_code)]

mod app;
mod draft;
mod history;
mod input;
mod menu;
#[cfg(any(target_os = "linux", windows))]
mod monitor;
mod plain;
mod platform;
mod status;

/// A count with a comma between thousands. `figures` adapts it to the user's setting.
pub fn grouped(count: u64) -> String {
    let digits = count.to_string();
    let mut out = String::new();
    for (i, c) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(c);
    }
    out
}

/// Write the numbers in `text` the way the user reads them: comma and dot swapped, or no
/// separator between thousands. Give it only text the CLI wrote, never a path or a reply.
pub fn figures(text: &str, format: &str) -> String {
    if !matches!(format, "dot" | "none") {
        return text.into();
    }
    let chars: Vec<char> = text.chars().collect();
    let digit = |i: Option<usize>| {
        i.and_then(|i| chars.get(i))
            .is_some_and(char::is_ascii_digit)
    };
    chars
        .iter()
        .enumerate()
        .filter_map(|(i, &c)| {
            let inside = digit(i.checked_sub(1)) && digit(Some(i + 1));
            match (c, format) {
                (',', "none") if inside => None,
                (',', "dot") if inside => Some('.'),
                ('.', "dot") if inside => Some(','),
                _ => Some(c),
            }
        })
        .collect()
}

/// Format a completion once for the live view and subsequent replays.
pub fn reply_timing(event: &serde_json::Value, elapsed: std::time::Duration) -> String {
    reply_timing_with_estimate(event, elapsed, None)
}

/// Include an estimated stream rate, marked separately from a measured rate.
pub fn reply_timing_with_estimate(
    event: &serde_json::Value,
    elapsed: std::time::Duration,
    estimate: Option<f64>,
) -> String {
    history::timing(event, elapsed, estimate)
}
#[cfg(test)]
mod shell_tests;
#[cfg(test)]
mod tests;
mod text;
mod view;

use app::App;
use crossterm::{
    cursor::{Hide, Show},
    event::{
        self, DisableBracketedPaste, DisableMouseCapture, EnableBracketedPaste, EnableMouseCapture,
        Event,
    },
    queue,
    terminal::{self, DisableLineWrap, EnableLineWrap},
};
use serde_json::Value;
use std::{
    collections::VecDeque,
    env,
    io::{self, IsTerminal, Write},
    sync::mpsc::{Receiver, Sender, TryRecvError},
    time::{Duration, Instant},
};
use text::{Ink, Row, clean};
use view::Frame;

fn field<'a>(value: &'a Value, key: &str) -> &'a str {
    value[key].as_str().unwrap_or_default()
}

fn inline_terminal(initial: &Value, term: &str, vt: bool) -> bool {
    vt && initial["plain"] != true
        && initial["screen_reader"] != true
        && !(cfg!(unix) && term.is_empty())
        && !matches!(
            term.to_ascii_lowercase().as_str(),
            "dumb" | "unknown" | "emacs" | "cons25" | "vt52" | "vt100"
        )
}

/// Run one chat until either side exits. Owns stdin/stdout for the duration.
/// Keep live rows on the alternate screen and append the transcript on return.
///
/// # Errors
/// Returns the first terminal or input error after restoring cooked mode.
pub fn run(initial: Value, tx: Sender<Value>, rx: Receiver<Value>) -> io::Result<()> {
    let term = env::var("TERM").unwrap_or_default();
    let tty = io::stdin().is_terminal() && io::stdout().is_terminal();
    #[cfg(windows)]
    let vt = tty && crossterm::ansi_support::supports_ansi();
    #[cfg(not(windows))]
    let vt = tty;
    let size = inline_terminal(&initial, &term, vt)
        .then(dimensions)
        .and_then(Result::ok)
        .filter(|_| terminal::enable_raw_mode().is_ok());
    let Some((mut w, mut h)) = size else {
        return plain::run(
            initial,
            tx,
            rx,
            io::stdin().lock(),
            io::stdout().lock(),
            tty,
        );
    };
    let enhanced = cfg!(unix) && term != "linux" && !term.starts_with("vt");
    let mut guard = RestoreMode {
        enhanced,
        live: true,
    };
    let mut pane = TmuxPane {
        enabled: cfg!(unix) && env::var_os("TMUX").is_some() && env::var_os("TMUX_PANE").is_some(),
        last_resize: None,
    };
    let mut screen = Screen {
        anchor: cfg!(unix) && (term == "xterm-kitty" || env::var_os("TMUX").is_some()),
        kitty: term == "xterm-kitty",
        color: env::var_os("NO_COLOR").is_none_or(|v| v.is_empty()),
        enhanced,
        palette: if term == "xterm-kitty"
            || env::var("COLORTERM").is_ok_and(|x| x == "truecolor" || x == "24bit")
        {
            Palette::TrueColor
        } else if term.contains("256color") {
            Palette::Indexed
        } else {
            Palette::Ansi
        },
    };
    let mut app = App::new(initial, tx);
    #[cfg(any(target_os = "linux", windows))]
    let mut resources = (app.data["resources"].is_null() && app.data["monitor_resources"] != false)
        .then(monitor::watch);
    let mut out = io::stdout().lock();
    screen.start(&mut out, h)?;
    let mut current = app.frame(w, h);
    screen.paint(&mut out, None, &current)?;
    let mut disclosure = None;
    let mut redraw = false;
    let mut resized = false;
    let mut last = Instant::now();
    let mut measured = last;
    let mut pending = VecDeque::new();
    while !app.done {
        for _ in 0..256 {
            match rx.try_recv() {
                Ok(message) => {
                    #[cfg(any(target_os = "linux", windows))]
                    if message["resources"].is_object() || message["monitor_resources"] == false {
                        resources = None;
                    }
                    if message["type"] == "notice" && message["disclosure"].is_string() {
                        disclosure = Some(message["disclosure"].clone());
                    }
                    app.receive(message);
                    redraw = true;
                    if app.done || app.fresh {
                        break;
                    }
                }
                Err(TryRecvError::Disconnected) => {
                    app.done = true;
                    break;
                }
                Err(TryRecvError::Empty) => break,
            }
        }
        if app.done {
            break;
        }
        for ready in app.tasks.poll() {
            app.local(ready);
            redraw = true;
        }
        #[cfg(any(target_os = "linux", windows))]
        if let Some(samples) = &resources
            && let Ok(values) = samples.try_recv()
            && app.data["resources"] != values
        {
            app.data["resources"] = values;
            redraw = true;
        }
        redraw |= app.expire();
        // Some consoles coalesce or miss resize events, especially while
        // minimized. Ignore transient zero sizes and retry on the next sample.
        if resized {
            pane.last_resize = Some(Instant::now());
        }
        if resized
            || pane.tracking()
            || app.panel.is_some()
            || measured.elapsed() >= Duration::from_millis(250)
        {
            measured = Instant::now();
            if let Ok(size) = pane.measure(&mut out) {
                pane.observed(measured, (w, h), size);
                resized |= size != (w, h);
                (w, h) = size;
            }
        }
        if resized {
            app.pointer = Default::default();
            redraw = true;
        }
        // Twice a spinner frame, so none is skipped.
        let tick = if app.busy.is_some() {
            Duration::from_millis(50)
        } else {
            Duration::from_secs(1)
        };
        if redraw || (app.busy.is_some() || app.panel.is_some()) && last.elapsed() >= tick {
            let next = app.frame(w, h);
            if app.fresh || resized {
                // A cursor report can queue input before the review is visible.
                // Check the whole burst after measuring and laying out the grid.
                if collect_input(&mut pending, app.fresh, app.approval(), || {
                    event::poll(Duration::ZERO)?.then(event::read).transpose()
                })? {
                    resized = true;
                    continue;
                }
                app.fresh = false;
            }
            let invalidate = resized && (current.width, current.rows.len()) == (w, h);
            screen.paint(&mut out, (!invalidate).then_some(&current), &next)?;
            if let Some(id) = disclosure.take() {
                app.send(serde_json::json!({"type":"displayed","id":id}));
            }
            current = next;
            resized = false;
            redraw = false;
            last = Instant::now();
        }
        let delay = if pane.tracking() {
            10
        } else if app.busy.is_some() {
            16
        } else {
            60
        };
        if !pending.is_empty() || event::poll(Duration::from_millis(delay))? {
            let input = match pending.pop_front() {
                Some(event) => event,
                None => event::read()?,
            };
            // A pointer event belongs to the displayed grid. Never apply it to
            // coordinates from a different terminal size.
            if matches!(input, Event::Mouse(_) | Event::Key(_))
                && (app.approval() || matches!(input, Event::Mouse(_)))
                && pane.measure(&mut out).is_ok_and(|d| d != (w, h))
            {
                resized = true;
                pending.push_front(input);
                continue;
            }
            match input {
                Event::Key(key) => app.key(key, w, current.history.len()),
                Event::Paste(s) => app.paste(&s),
                Event::Mouse(mouse) => app.mouse(mouse, &current),
                Event::Resize(..) => resized = true,
                _ => continue,
            }
            redraw = true;
        }
    }
    if app.busy.is_some() {
        app.history.interrupt();
    }
    let (w, h) = pane.measure(&mut out).unwrap_or((w, h));
    screen.leave(&mut out, h)?;
    guard.live = false;
    screen.transcript(&mut out, &mut app, w)
}

fn collect_input(
    pending: &mut VecDeque<Event>,
    fresh: bool,
    approval: bool,
    mut next: impl FnMut() -> io::Result<Option<Event>>,
) -> io::Result<bool> {
    let mut resized = false;
    while let Some(input) = next()? {
        if matches!(input, Event::Resize(..)) {
            resized = true;
        } else {
            pending.push_back(input);
        }
    }
    if fresh {
        pending.clear();
    } else {
        pending.retain(|event| after_resize(event, approval));
    }
    Ok(resized)
}

// Never reinterpret a click or a review confirmation on the new grid.
// Wheel and draft input do not select actions by screen position.
fn after_resize(input: &Event, approval: bool) -> bool {
    match input {
        Event::Mouse(mouse)
            if !matches!(
                mouse.kind,
                event::MouseEventKind::ScrollUp | event::MouseEventKind::ScrollDown
            ) =>
        {
            false
        }
        Event::Key(key) if approval && key.code == event::KeyCode::Enter => false,
        _ => true,
    }
}

/// Width available for human-readable command help. Pipes retain the reference layout.
pub fn output_width() -> Option<usize> {
    if !io::stdout().is_terminal() {
        return None;
    }
    env::var("COLUMNS")
        .ok()
        .and_then(|s| s.parse().ok())
        .filter(|w| *w > 0)
        .or_else(|| dimensions().ok().map(|d| d.0))
}

// tmux batches PTY resizes for 250 ms, but its cursor reports use the
// current pane grid immediately. Probe only during a resize burst.
struct TmuxPane {
    enabled: bool,
    last_resize: Option<Instant>,
}

impl TmuxPane {
    fn tracking(&self) -> bool {
        self.tracking_at(Instant::now())
    }

    fn tracking_at(&self, now: Instant) -> bool {
        self.enabled
            && self
                .last_resize
                .is_some_and(|t| now.duration_since(t) < Duration::from_millis(300))
    }

    fn observed(&mut self, now: Instant, old: (usize, usize), new: (usize, usize)) {
        if old != new {
            self.last_resize = Some(now);
        }
    }

    fn measure(&mut self, out: &mut impl Write) -> io::Result<(usize, usize)> {
        if !self.tracking() {
            return dimensions();
        }
        // CUP clamps the hidden cursor to the bottom right. Use crossterm's
        // event reader so queued keys and pastes stay with the application.
        out.write_all(b"\x1b[9999;9999H")?;
        out.flush()?;
        let report = crossterm::cursor::position();
        out.write_all(b"\x1b[H")?;
        out.flush()?;
        if let Ok((x, y)) = report
            && x < 4096
            && y < 2048
        {
            return grid_size(x + 1, y + 1);
        }
        // A nested or unsupported terminal may ignore position requests.
        self.enabled = false;
        dimensions()
    }
}

fn dimensions() -> io::Result<(usize, usize)> {
    let (cols, rows) = terminal::size()?;
    grid_size(cols, rows)
}

fn grid_size(cols: u16, rows: u16) -> io::Result<(usize, usize)> {
    if cols == 0 || rows == 0 {
        return Err(io::Error::other("Terminal size unavailable"));
    }
    let margin = usize::from(
        (cfg!(windows) || env::var_os("WT_SESSION").is_some())
            && env::var("TERM").as_deref() != Ok("xterm-kitty"),
    );
    Ok((
        (cols as usize).saturating_sub(margin).max(1),
        usize::from(rows.max(1)),
    ))
}

struct RestoreMode {
    enhanced: bool,
    live: bool,
}

#[derive(Clone, Copy, PartialEq)]
enum Palette {
    Ansi,
    Indexed,
    TrueColor,
}

struct Screen {
    anchor: bool,
    kitty: bool,
    color: bool,
    enhanced: bool,
    palette: Palette,
}

// Painting only runs on VT terminals. Emit bytes to the supplied writer even
// on Windows, where queuing a command can instead modify the process console.
const CLEAR_VIEW: &[u8] = b"\x1b[1;1H\x1b[J";

impl Screen {
    fn start(&mut self, out: &mut impl Write, h: usize) -> io::Result<()> {
        // A terminal can move rows into scrollback before reporting a shrink.
        // Isolate the first frame too. Keep the initial line feeds for terminals
        // that ignore the alternate screen request and need space above the grid.
        out.write_all(b"\x1b[?1049h")?;
        queue!(
            out,
            Hide,
            EnableMouseCapture,
            EnableBracketedPaste,
            DisableLineWrap
        )?;
        if self.enhanced {
            // Button tracking without a stream of passive mouse motion events.
            out.write_all(b"\x1b[?1003l\x1b[?1002h")?;
            // Crossterm refuses this pair on every Windows terminal, so write the bytes.
            out.write_all(b"\x1b[>1u")?;
        }
        write!(out, "{}\x1b[H", "\r\n".repeat(h.saturating_sub(1)))?;
        out.flush()
    }

    fn paint(
        &self,
        out: &mut impl Write,
        previous: Option<&Frame>,
        current: &Frame,
    ) -> io::Result<()> {
        let mut buffer = Vec::new();
        let growth = previous.map_or(0, |last| current.rows.len().saturating_sub(last.rows.len()));
        let previous = previous
            .filter(|last| last.width == current.width && last.rows.len() == current.rows.len());
        if self.enhanced {
            buffer.extend_from_slice(b"\x1b[?2026h");
        }
        buffer.extend_from_slice(b"\x1b[?25l");
        if growth > 0 && self.anchor {
            // A taller pane can pull shell history back above the live grid.
            // Return just those rows, never the contents of the old viewport.
            write!(buffer, "{}\x1b[H", "\r\n".repeat(current.rows.len() - 1))?;
        }
        if previous.is_none() && !self.anchor {
            // Reflow can leave fragments of wrapped lines even where the logical
            // row didn't change. Erase from home without touching scrollback.
            buffer.extend_from_slice(CLEAR_VIEW);
        }
        for (y, row) in current.rows.iter().enumerate() {
            if previous.is_some_and(|last| {
                last.rows.get(y) == Some(row)
                    && !(self.anchor
                        && last.cursor != current.cursor
                        && last.cursor.is_some_and(|(old, _)| old == y))
            }) {
                continue;
            }
            write!(buffer, "\x1b[{};1H", y + 1)?;
            if previous.is_some() || self.anchor {
                buffer.extend_from_slice(b"\x1b[2K");
            }
            if self.kitty && y == 0 {
                buffer.extend_from_slice(b"\x1b]133;A\x1b\\");
            }
            draw(&mut buffer, row, self.color, self.palette, true)?;
        }
        if self.anchor {
            // On shrink, terminals can push rows above the hardware cursor into
            // scrollback on shrink. Leave it at the first owned cell instead.
            if let Some((y, x)) = current.cursor {
                use unicode_segmentation::UnicodeSegmentation;
                let line = current.rows[y].text();
                let mut column = 0;
                let caret = line
                    .graphemes(true)
                    .find(|g| {
                        column += text::cells(g);
                        column > x
                    })
                    .unwrap_or(" ");
                write!(buffer, "\x1b[{};{}H", y + 1, x + 1)?;
                write!(buffer, "\x1b[7m{}\x1b[27m", clean(caret))?;
            }
            buffer.extend_from_slice(b"\x1b[1;1H");
        } else if let Some((y, x)) = current.cursor {
            write!(buffer, "\x1b[{};{}H\x1b[?25h", y + 1, x + 1)?;
        }
        if self.enhanced {
            buffer.extend_from_slice(b"\x1b[?2026l");
        }
        out.write_all(&buffer)?;
        out.flush()
    }

    fn leave(&self, out: &mut impl Write, h: usize) -> io::Result<()> {
        // tmux saves a whole display erased from home into scrollback.
        // Erase owned rows individually before committing the transcript.
        if self.anchor {
            for y in 1..=h {
                write!(out, "\x1b[{y};1H\x1b[2K")?;
            }
            out.write_all(b"\x1b[H")?;
        } else {
            out.write_all(CLEAR_VIEW)?;
        }
        restore_screen(out, self.enhanced)
    }

    fn transcript(&self, out: &mut impl Write, app: &mut App, w: usize) -> io::Result<()> {
        for row in app.history.permanent(w, field(&app.data, "time_format")) {
            draw(out, &row, self.color, self.palette, false)?;
            out.write_all(b"\r\n")?;
        }
        out.flush()
    }
}

fn restore_screen(out: &mut impl Write, enhanced: bool) -> io::Result<()> {
    if enhanced {
        out.write_all(b"\x1b[<1u\x1b[?2026l")?;
    }
    out.write_all(b"\x1b[0m")?;
    queue!(out, EnableLineWrap)?;
    // On Windows this changes the console, and fails if capture never began there. Restore the rest.
    let released = queue!(out, DisableMouseCapture);
    if !cfg!(windows) {
        released?;
    }
    queue!(out, Show)?;
    out.write_all(b"\x1b[?1049l")?;
    out.flush()
}

impl Drop for RestoreMode {
    fn drop(&mut self) {
        let mut out = io::stdout().lock();
        if self.live {
            let _ = restore_screen(&mut out, self.enhanced);
        }
        // Keep pasted input framed until the transcript has finished writing.
        let _ = queue!(out, DisableBracketedPaste);
        let _ = out.flush();
        let _ = terminal::disable_raw_mode();
    }
}

fn draw(
    out: &mut impl Write,
    row: &Row,
    color: bool,
    palette: Palette,
    live: bool,
) -> io::Result<()> {
    let band = if color && row.question {
        backdrop(Backdrop::Message, palette)
    } else {
        ""
    };
    if live && row.question && color {
        write!(out, "{band}\x1b[2K")?;
    }
    let tint = row.tint.as_ref().filter(|_| color);
    let pieces = match tint {
        Some(tint) => tinted(row, tint, palette),
        None => row.spans.iter().map(|s| (s.clone(), band)).collect(),
    };
    for (index, (span, band)) in pieces.iter().enumerate() {
        let reverse = !color && live && matches!(span.ink, Ink::Selected | Ink::Button);
        if reverse {
            out.write_all(b"\x1b[7m")?;
        }
        let emphasis = if !color && row.markdown {
            match span.ink {
                Ink::Pink => "3",
                Ink::Bold => "1",
                Ink::Code | Ink::Name => "7",
                Ink::Link => "4",
                Ink::Active => "1;4",
                _ => "",
            }
        } else {
            ""
        };
        if !emphasis.is_empty() {
            write!(out, "\x1b[{emphasis}m")?;
        }
        if color {
            let style = match span.ink {
                Ink::Plain => "0",
                Ink::Muted => "2",
                Ink::Bold => "1",
                Ink::Cyan => "36",
                Ink::Active => "1;36",
                Ink::Pink if row.markdown => "3;35",
                Ink::Pink => "1;35",
                Ink::Rule => "2;35",
                Ink::Good => "32",
                Ink::Warn => "33",
                Ink::Caution => "1;33",
                Ink::Danger => "1;31",
                Ink::Error => "31",
                Ink::Code => "33",
                // A calm colour of its own: yellow is for warnings.
                Ink::Name => "94",
                Ink::Link => "4;36",
                Ink::Selected if palette == Palette::Ansi => "7",
                Ink::Selected if palette == Palette::TrueColor => "38;2;238;234;255;48;2;56;51;84",
                Ink::Selected => "97;48;5;60",
                Ink::Button if palette == Palette::Ansi => "7",
                // Claude Code gives its button the backdrop of the user's own messages.
                Ink::Button if palette == Palette::TrueColor => "48;2;35;35;49",
                Ink::Button => "48;5;235",
            };
            write!(out, "\x1b[0m{band}\x1b[{style}m")?;
            if span.ink == Ink::Plain && !band.is_empty() {
                write!(out, "{band}")?;
            }
        }
        let text = if !live && index + 1 == pieces.len() {
            span.text.trim_end()
        } else {
            &span.text
        };
        // Even future renderers cannot write a control from an untrusted string.
        let safe = clean(text);
        // The terminal can show and open the address behind a name, also after the chat closes.
        let address = span.link.as_ref().filter(|_| color).map(|url| clean(url));
        if let Some(url) = &address {
            write!(out, "\x1b]8;;{url}\x1b\\")?;
        }
        for part in safe.split(['\n', '\t']) {
            if text::plain_symbols() {
                out.write_all(text::common(part).as_bytes())?;
            } else {
                out.write_all(part.as_bytes())?;
            }
        }
        if address.is_some() {
            out.write_all(b"\x1b]8;;\x1b\\")?;
        }
        if !emphasis.is_empty() {
            out.write_all(b"\x1b[0m")?;
        }
        if reverse {
            out.write_all(b"\x1b[27m")?;
        }
    }
    if live && let Some(tint) = tint {
        // The backdrop runs on to the edge, as Claude Code draws it.
        write!(
            out,
            "\x1b[0m{}\x1b[K",
            backdrop(Backdrop::Line(tint.added), palette)
        )?;
    }
    if color {
        out.write_all(b"\x1b[0m")?;
    }
    Ok(())
}

#[derive(Clone, Copy)]
enum Backdrop {
    Message,
    /// A whole changed line, added or removed.
    Line(bool),
    /// The words that differ in it.
    Words(bool),
}

/// Sixteen colours have no quiet backdrop, so a change shows there by its sign alone.
fn backdrop(what: Backdrop, palette: Palette) -> &'static str {
    match (palette, what) {
        (Palette::TrueColor, Backdrop::Message) => "\x1b[48;2;35;35;49m",
        (Palette::TrueColor, Backdrop::Line(true)) => "\x1b[48;2;37;55;58m",
        (Palette::TrueColor, Backdrop::Line(false)) => "\x1b[48;2;58;40;54m",
        (Palette::TrueColor, Backdrop::Words(true)) => "\x1b[48;2;51;87;81m",
        (Palette::TrueColor, Backdrop::Words(false)) => "\x1b[48;2;95;56;72m",
        (Palette::Ansi, Backdrop::Message) => "\x1b[40;37m",
        (Palette::Ansi, _) => "",
        (_, Backdrop::Message) => "\x1b[48;5;235m",
        (_, Backdrop::Line(true)) => "\x1b[48;5;22m",
        (_, Backdrop::Line(false)) => "\x1b[48;5;52m",
        (_, Backdrop::Words(true)) => "\x1b[48;5;28m",
        (_, Backdrop::Words(false)) => "\x1b[48;5;88m",
    }
}

/// The spans of a changed line, split where its backdrop changes.
fn tinted(row: &Row, tint: &text::Tint, palette: Palette) -> Vec<(text::Span, &'static str)> {
    use unicode_segmentation::UnicodeSegmentation;
    let mut pieces: Vec<(text::Span, &'static str)> = Vec::new();
    let mut x = 0;
    for span in &row.spans {
        let mut fresh = true;
        for part in span.text.graphemes(true) {
            let band = if x < tint.from {
                ""
            } else if tint.words.contains(&x) {
                backdrop(Backdrop::Words(tint.added), palette)
            } else {
                backdrop(Backdrop::Line(tint.added), palette)
            };
            x += text::cells(part);
            match pieces.last_mut() {
                Some((last, same)) if !fresh && *same == band => last.text.push_str(part),
                _ => {
                    let mut piece = span.clone();
                    piece.text = part.to_owned();
                    pieces.push((piece, band));
                }
            }
            fresh = false;
        }
    }
    pieces
}

/// Wrap reports in terminal cells, keeping continuations under their values.
/// Whether the interface turns this reply into a selection menu.
pub fn asks(reply: &str) -> bool {
    menu::Picker::clarification(reply).is_some()
}
pub fn command_output(text: &str, width: usize) -> String {
    let mut lines = Vec::new();
    for line in text.lines() {
        if text::cells(line) <= width {
            lines.push(line.to_owned());
            continue;
        }
        let trimmed = line.trim_start();
        let start = if width >= 24
            && [
                "Server:  ",
                "Account: ",
                "Model:   ",
                "Spotify: ",
                "VAD:     ",
            ]
            .iter()
            .any(|s| line.starts_with(s))
        {
            9
        } else if line.starts_with("FAIL ") && width > 16 {
            5
        } else {
            trimmed
                .find("  ")
                .map(|i| line.len() - trimmed[i..].trim_start().len())
                .filter(|&i| i <= 24 && i + 12 <= width)
                .unwrap_or(0)
        };
        let (label, value) = line.split_at(start);
        let value = if line.starts_with("FAIL ") {
            value.replace("  -> ", "\n-> ")
        } else {
            value.into()
        };
        let pad = " ".repeat(text::cells(label));
        let room = width.saturating_sub(pad.len());
        for (i, part) in Row::new(&value, Ink::Plain)
            .wrap(room, "", Ink::Plain)
            .iter()
            .enumerate()
        {
            let prefix = if i == 0 { label } else { &pad };
            lines.push(format!("{prefix}{}", part.text().trim()));
        }
    }
    lines.join("\n")
}
