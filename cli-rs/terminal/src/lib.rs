//! Native inline terminal for Jarvis. The caller owns the agent, tools and storage.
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

/// Format a completion once for the live view and subsequent replays.
pub fn reply_timing(event: &serde_json::Value, elapsed: std::time::Duration) -> String {
    history::timing(event, elapsed, None)
}
#[cfg(test)]
mod tests;
mod text;
mod view;

use app::App;
use crossterm::{
    cursor::{Hide, Show},
    event::{
        self, DisableBracketedPaste, DisableMouseCapture, EnableBracketedPaste, EnableMouseCapture,
        Event, KeyboardEnhancementFlags, PopKeyboardEnhancementFlags, PushKeyboardEnhancementFlags,
    },
    queue,
    terminal::{self, DisableLineWrap, EnableLineWrap},
};
use serde_json::Value;
use std::{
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
/// Never opens an alternate screen or clears the terminal scrollback.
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
    let _guard = RestoreMode { enhanced };
    let mut screen = Screen {
        anchor: cfg!(unix) && (term == "xterm-kitty" || env::var_os("TMUX").is_some()),
        kitty: term == "xterm-kitty",
        color: env::var_os("NO_COLOR").is_none_or(|v| v.is_empty()),
        enhanced,
        truecolor: term == "xterm-kitty"
            || env::var("COLORTERM").is_ok_and(|x| x == "truecolor" || x == "24bit"),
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
        if app.fresh {
            // Discard the remainder of the submission burst before an action can
            // be selected. Never interpret a bracketed paste as a menu response.
            while event::poll(Duration::ZERO)? {
                if matches!(event::read()?, Event::Resize(..)) {
                    resized = true;
                }
            }
            app.fresh = false;
        }
        // Some consoles coalesce or miss resize events, especially while
        // minimized. Ignore transient zero sizes and retry on the next sample.
        if resized || measured.elapsed() >= Duration::from_millis(250) {
            measured = Instant::now();
            if let Ok(size) = dimensions() {
                resized |= size != (w, h);
                (w, h) = size;
            }
        }
        if resized {
            app.pointer = Default::default();
            redraw = true;
        }
        let tick = if app.busy.is_some() {
            Duration::from_millis(100)
        } else {
            Duration::from_secs(1)
        };
        if redraw || (app.busy.is_some() || app.panel.is_some()) && last.elapsed() >= tick {
            let next = app.frame(w, h);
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
        let delay = if app.busy.is_some() { 16 } else { 60 };
        if event::poll(Duration::from_millis(delay))? {
            match event::read()? {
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
    let (w, h) = dimensions().unwrap_or((w, h));
    screen.finish(&mut out, &mut app, w, h)
}

fn dimensions() -> io::Result<(usize, usize)> {
    let (cols, rows) = terminal::size()?;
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
}

struct Screen {
    anchor: bool,
    kitty: bool,
    color: bool,
    enhanced: bool,
    truecolor: bool,
}

// Painting only runs on VT terminals. Emit bytes to the supplied writer even
// on Windows, where queuing a command can instead modify the process console.
const CLEAR_VIEW: &[u8] = b"\x1b[1;1H\x1b[J";

impl Screen {
    fn start(&mut self, out: &mut impl Write, h: usize) -> io::Result<()> {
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
            queue!(
                out,
                PushKeyboardEnhancementFlags(KeyboardEnhancementFlags::DISAMBIGUATE_ESCAPE_CODES)
            )?;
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
        let grew = previous
            .is_some_and(|last| last.width < current.width || last.rows.len() < current.rows.len());
        let previous = previous
            .filter(|last| last.width == current.width && last.rows.len() == current.rows.len());
        if self.enhanced {
            buffer.extend_from_slice(b"\x1b[?2026h");
        }
        buffer.extend_from_slice(b"\x1b[?25l");
        if grew && self.anchor {
            // A growing terminal may have restored old shell lines above the
            // anchor. Scroll exactly those rows back into history before repaint.
            write!(
                buffer,
                "{}\x1b[H",
                "\r\n".repeat(current.rows.len().saturating_sub(1))
            )?;
        }
        if previous.is_none() {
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
            if previous.is_some() {
                buffer.extend_from_slice(b"\x1b[2K");
            }
            if self.kitty && y == 0 {
                buffer.extend_from_slice(b"\x1b]133;A\x1b\\");
            }
            draw(&mut buffer, row, self.color, self.truecolor, true)?;
        }
        if self.anchor {
            // Kitty and tmux can push rows above the hardware cursor into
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

    fn finish(&self, out: &mut impl Write, app: &mut App, w: usize, _h: usize) -> io::Result<()> {
        out.write_all(CLEAR_VIEW)?;
        out.write_all(b"\x1b[?7h")?;
        for row in app.history.permanent(w, field(&app.data, "time_format")) {
            draw(out, row, self.color, self.truecolor, false)?;
            out.write_all(b"\r\n")?;
        }
        out.flush()
    }
}

impl Drop for RestoreMode {
    fn drop(&mut self) {
        let mut out = io::stdout().lock();
        if self.enhanced {
            let _ = queue!(out, PopKeyboardEnhancementFlags);
            let _ = out.write_all(b"\x1b[?2026l");
        }
        let _ = out.write_all(b"\x1b[0m");
        let _ = queue!(
            out,
            EnableLineWrap,
            DisableBracketedPaste,
            DisableMouseCapture,
            Show
        );
        let _ = out.flush();
        let _ = terminal::disable_raw_mode();
    }
}

fn draw(
    out: &mut impl Write,
    row: &Row,
    color: bool,
    truecolor: bool,
    live: bool,
) -> io::Result<()> {
    let band = if !color || !row.question {
        ""
    } else if truecolor {
        "\x1b[48;2;30;30;46m"
    } else {
        "\x1b[48;5;234m"
    };
    if live && row.question && color {
        write!(out, "{band}\x1b[2K")?;
    }
    for (index, span) in row.spans.iter().enumerate() {
        let reverse = !color && live && span.ink == Ink::Selected;
        if reverse {
            out.write_all(b"\x1b[7m")?;
        }
        if color {
            let style = match span.ink {
                Ink::Plain => "0",
                Ink::Muted => "2",
                Ink::Bold => "1",
                Ink::Cyan => "36",
                Ink::Active => "1;36",
                Ink::Pink => "1;35",
                Ink::Rule => "2;35",
                Ink::Good => "32",
                Ink::Warn => "33",
                Ink::Error => "1;31",
                Ink::Code => "33",
                Ink::Link => "4;36",
                Ink::Selected if truecolor => "38;2;238;234;255;48;2;56;51;84",
                Ink::Selected => "97;48;5;60",
            };
            write!(out, "\x1b[0m{band}\x1b[{style}m")?;
            if span.ink == Ink::Plain && !band.is_empty() {
                write!(out, "{band}")?;
            }
        }
        let text = if !live && index + 1 == row.spans.len() {
            span.text.trim_end()
        } else {
            &span.text
        };
        // Even future renderers cannot write a control from an untrusted string.
        let safe = clean(text);
        for part in safe.split(['\n', '\t']) {
            out.write_all(part.as_bytes())?;
        }
        if reverse {
            out.write_all(b"\x1b[27m")?;
        }
    }
    if color {
        out.write_all(b"\x1b[0m")?;
    }
    Ok(())
}
