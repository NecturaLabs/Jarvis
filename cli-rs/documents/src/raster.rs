//! Only fixed Poppler filters see input PDFs. Each filter has a fresh offline
//! namespace. No source objects or raw streams enter the output PDF.
use crate::{
    MAX_BYTES, Over, Result, active,
    matches::{self, Counts, Field, Sought},
    require,
};
use flate2::{Compression, write::ZlibEncoder};
use jarvis_contracts::TEXTS;
use lopdf::{Document, Stream, dictionary};
use rustix::fs::{Access, MemfdFlags, access, memfd_create};
use std::{
    collections::HashMap,
    fs::File,
    io::{Read, Seek, Write},
    ops::Range,
    path::Path,
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

const LIMIT: usize = 32 * 1024 * 1024;
/// Of the pictures of all pages: nine pixels of three bytes for each point, and what stands before them.
const PICTURES: usize = MAX_AREA as usize * 27 + 1024 * 1024;
const MAX_PAGES: usize = 10;
const MAX_POINTS: f64 = 1440.;
const MAX_AREA: f64 = 5_000_000.;

pub(super) fn available() -> bool {
    [
        "bwrap",
        "prlimit",
        "pdffonts",
        "pdfimages",
        "pdftotext",
        "pdftoppm",
    ]
    .iter()
    .all(|name| {
        let path = Path::new("/usr/bin").join(name);
        path.is_file() && access(&path, Access::EXEC_OK).is_ok()
    })
}

enum Mode {
    Fonts,
    Images,
    Layout,
    /// This many pages, one picture after the other. Each start of the program looks for the fonts anew.
    Render(usize),
    Text,
    /// The lines as they were written, all of them or only those that are not slanted.
    Written {
        slanted: bool,
    },
}

fn filter(data: &[u8], mode: Mode, over: Over<'_>) -> Result<Vec<u8>> {
    let mut result = vec![];
    read(data, mode, over)?.read_to_end(&mut result)?;
    Ok(result)
}

/// Have one of the programs read the file, and return what it says, which is within its limit.
fn read(data: &[u8], mode: Mode, over: Over<'_>) -> Result<File> {
    active(over)?;
    let (limit, pages) = match mode {
        Mode::Render(n) => (PICTURES, n as u64),
        _ => (LIMIT, 1),
    };
    let mut input = File::from(memfd_create("input", MemfdFlags::CLOEXEC)?);
    input.write_all(data)?;
    input.rewind()?;
    let mut output = File::from(memfd_create("output", MemfdFlags::CLOEXEC)?);
    let mut cmd = Command::new("/usr/bin/bwrap");
    cmd.args([
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        "/usr",
        "/usr",
        "--ro-bind",
        "/etc/fonts",
        "/etc/fonts",
        "--ro-bind-try",
        "/var/cache/fontconfig",
        "/var/cache/fontconfig",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--chdir",
        "/tmp",
        "/usr/bin/prlimit",
        "--as=805306368",
        &format!("--cpu={}", 12 * pages),
        &format!("--fsize={limit}"),
        "--",
    ]);
    match mode {
        Mode::Fonts => cmd.args(["/usr/bin/pdffonts", "-"]),
        Mode::Written { slanted: true } => {
            cmd.args(["/usr/bin/pdftotext", "-cropbox", "-raw", "-", "-"])
        }
        Mode::Written { slanted: false } => cmd.args([
            "/usr/bin/pdftotext",
            "-cropbox",
            "-raw",
            "-nodiag",
            "-",
            "-",
        ]),
        Mode::Images => cmd.args(["/usr/bin/pdfimages", "-list", "-"]),
        Mode::Layout => cmd.args(["/usr/bin/pdftotext", "-cropbox", "-tsv", "-", "-"]),
        Mode::Text => cmd.args(["/usr/bin/pdftotext", "-", "-"]),
        Mode::Render(n) => {
            require((1..=MAX_PAGES).contains(&n))?;
            let n = n.to_string();
            cmd.args(["/usr/bin/pdftoppm", "-cropbox", "-l", &n, "-r", "216", "-"])
        }
    };
    let mut child = cmd
        .env_clear()
        .env("HOME", "/tmp")
        .env("LANG", "C")
        .env("PATH", "/usr/bin")
        .stdin(input)
        .stdout(output.try_clone()?)
        .stderr(Stdio::null())
        .spawn()?;
    let deadline = Instant::now() + Duration::from_secs(18 * pages);
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                require(status.success())?;
                break;
            }
            Ok(None) if Instant::now() < deadline && !over() => {
                thread::sleep(Duration::from_millis(10))
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return Err("PDF filter stopped".into());
            }
        }
    }
    active(over)?;
    require(output.metadata()?.len() < limit as u64)?;
    output.rewind()?;
    Ok(output)
}

#[derive(Clone, Copy, Debug, PartialEq)]
struct Rect {
    left: f64,
    top: f64,
    right: f64,
    bottom: f64,
}

struct Page {
    width: f64,
    height: f64,
    masks: Vec<Rect>,
}

impl Rect {
    fn height(self) -> f64 {
        self.bottom - self.top
    }

    fn join(self, other: Self) -> Self {
        Self {
            left: self.left.min(other.left),
            top: self.top.min(other.top),
            right: self.right.max(other.right),
            bottom: self.bottom.max(other.bottom),
        }
    }
}

#[derive(Default)]
struct Line {
    text: String,
    words: Vec<(Range<usize>, Rect)>,
}

impl Line {
    fn add(&mut self, text: &str, rect: Rect) -> Result<()> {
        // Letters set wide apart come one by one.
        let one = |word: &str| word.chars().count() == 1;
        let spread = self.words.last().is_some_and(|(span, last)| {
            one(text) && one(&self.text[span.clone()]) && rect.left - last.right < last.height()
        });
        if !self.text.is_empty() && !spread {
            self.text.push(' ');
        }
        let begin = self.text.len();
        self.text.push_str(text);
        require(self.text.len() <= 32768)?;
        self.words.push((begin..self.text.len(), rect));
        Ok(())
    }

    fn cover(&self, span: Range<usize>) -> Result<Rect> {
        self.words
            .iter()
            .filter(|(word, _)| word.start < span.end && word.end > span.start)
            .map(|(_, r)| *r)
            .reduce(Rect::join)
            .ok_or_else(|| "empty mask".into())
    }

    fn rect(&self) -> Option<Rect> {
        self.words.iter().map(|(_, r)| *r).reduce(Rect::join)
    }
}

/// The field that a label on the page tells each line of: the next one in its row, or, where that
/// holds no such value, the ones below it.
fn labels(lines: &[Line]) -> Result<Vec<Option<Field>>> {
    let mut found = vec![None; lines.len()];
    let own: Vec<_> = lines.iter().map(|l| matches::label(&l.text)).collect();
    let rects: Vec<_> = lines.iter().map(Line::rect).collect();
    let count = own.iter().flatten().count();
    require(count.saturating_mul(lines.len()) <= 10_000_000)?;
    for (i, field) in own.iter().enumerate() {
        let (Some(field), Some(r)) = (*field, rects[i]) else {
            continue;
        };
        let others = || {
            let line = |j: usize| rects[j].filter(|_| own[j].is_none()).map(|rect| (j, rect));
            (0..lines.len()).filter_map(line)
        };
        let valued = |j: usize| !field.beside_label(&lines[j].text).1.is_empty();
        let row = || others().filter(|(_, o)| (o.top - r.top).abs() <= 4. && o.left >= r.right);
        let next = row().min_by(|(_, a), (_, b)| a.left.total_cmp(&b.left));
        for (j, _) in row().filter(|(_, o)| o.left <= r.right + 200.).chain(next) {
            found[j].get_or_insert(field);
        }
        let given = next.is_some_and(|(j, _)| valued(j));
        let mut below: Vec<_> = (0..lines.len())
            .filter_map(|j| rects[j].map(|rect| (j, rect)))
            .filter(|(j, o)| *j != i && o.top >= r.bottom - 1.)
            .filter(|(_, o)| {
                let middle = |r: Rect| (r.left + r.right) / 2.;
                (o.left - r.left).abs() <= 8.
                    || (o.right - r.right).abs() <= 8.
                    || (middle(*o) - middle(r)).abs() <= 8.
            })
            .collect();
        below.sort_by(|(_, a), (_, b)| a.top.total_cmp(&b.top));
        let mut bottom = r.bottom;
        for (n, (j, o)) in below.into_iter().enumerate() {
            let near = o.top <= r.bottom + 24. && (o.left - r.left).abs() <= 8.;
            if own[j].is_some() || o.top > bottom + 48. {
                break;
            }
            if near || (!given && (n == 0 || field.beside_label(&lines[j].text).0)) {
                found[j].get_or_insert(field);
            }
            bottom = o.bottom;
        }
    }
    Ok(found)
}

/// Whether a line is written in a font's own numbers: a search finds nothing in it, and a reader does.
fn coded(line: &str) -> bool {
    let count = line.chars().filter(|c| c.is_control()).count();
    count > 1 && count * 2 >= line.chars().filter(|c| !c.is_whitespace()).count()
}

/// Refuse a font whose glyphs have numbers only: what they say is not known.
fn named(fonts: &[u8]) -> Result<()> {
    for row in String::from_utf8_lossy(fonts).lines().skip(2) {
        // The name and the kind before these may hold spaces: encoding, emb, sub, uni, object.
        let mut columns = row.split_whitespace().rev().skip(2);
        let (map, encoding) = (columns.next(), columns.nth(2));
        let numbered = encoding.ok_or("fonts")?.starts_with("Identity");
        require(!numbered || map == Some("yes"))?;
    }
    Ok(())
}

/// Refuse slanted text that may hold one of the fields: its words come in pieces, so they are not covered.
fn straight(all: &[u8], level: &[u8], counts: &Counts) -> Result<()> {
    let (all, level) = (std::str::from_utf8(all)?, std::str::from_utf8(level)?);
    let mut known: HashMap<&str, usize> = HashMap::new();
    for line in level.lines() {
        *known.entry(line.trim()).or_default() += 1;
    }
    let mut slanted = vec![];
    for line in all.lines().map(str::trim) {
        match known.get_mut(line) {
            Some(n) if *n > 0 => *n -= 1,
            _ => slanted.push(line),
        }
    }
    let text = slanted.join(" ");
    let bare: String = text.split_whitespace().collect();
    let digits = bare.chars().filter(|c| c.is_numeric()).count();
    let holds = |field: &Field| match field {
        Field::Email => bare.contains(['@', '\u{ff20}', '\u{fe6b}']),
        Field::Phone => [&text, &bare]
            .iter()
            .any(|t| !field.beside_label(t).1.is_empty()),
        Field::DateOfBirth | Field::RecordNumber => digits >= matches::TELLING,
    };
    require(!counts.keys().any(holds))
}

fn mark(page: &mut Page, lines: &[Line], sought: &mut Sought, labeled: bool) -> Result<()> {
    require(lines.iter().any(|l| !l.words.is_empty()))?;
    let labels = if labeled {
        labels(lines)?
    } else {
        vec![None; lines.len()]
    };
    let mut spans = vec![];
    for (line, label) in lines.iter().zip(&labels) {
        require(!coded(&line.text))?;
        let found = sought.spans(&line.text, *label);
        for span in &found {
            let rect = line.cover(span.clone())?;
            if !page.masks.contains(&rect) {
                page.masks.push(rect);
            }
        }
        require(page.masks.len() <= 32768)?;
        spans.push(found);
    }
    for (i, pair) in lines.windows(2).enumerate().filter(|_| labeled) {
        let (Some(a), Some(b)) = (pair[0].rect(), pair[1].rect()) else {
            continue;
        };
        let follows = b.top > a.top
            && b.top - a.bottom < 1.5 * a.height()
            && b.left < a.right
            && a.left < b.right;
        if !follows {
            continue;
        }
        let label = labels[i].filter(|f| *f == Field::DateOfBirth);
        for [first, second] in sought.across([&pair[0].text, &pair[1].text], &spans[i + 1], label) {
            for (line, span) in pair.iter().zip([first, second]) {
                if !span.is_empty() {
                    page.masks.push(line.cover(span)?);
                }
            }
        }
    }
    require(page.masks.len() <= 32768)
}

fn plan(tsv: &[u8], counts: &mut Counts) -> Result<Vec<Page>> {
    let mut pages: Vec<(Page, Vec<Line>)> = vec![];
    let mut area = 0.;
    for row in std::str::from_utf8(tsv)?.lines() {
        let cols = row.splitn(12, '\t').collect::<Vec<_>>();
        if !matches!(cols[0], "1" | "4" | "5") {
            continue;
        }
        require(cols.len() == 12)?;
        let x = cols[6].parse::<f64>()?;
        let y = cols[7].parse::<f64>()?;
        let w = cols[8].parse::<f64>()?;
        let h = cols[9].parse::<f64>()?;
        require([x, y, w, h].iter().all(|n| n.is_finite()))?;
        if cols[0] == "1" {
            area += w * h;
            require(
                w > 0.
                    && w <= MAX_POINTS
                    && h > 0.
                    && h <= MAX_POINTS
                    && area <= MAX_AREA
                    && pages.len() < MAX_PAGES,
            )?;
            pages.push((
                Page {
                    width: w,
                    height: h,
                    masks: vec![],
                },
                vec![],
            ));
            continue;
        }
        let (page, lines) = pages.last_mut().ok_or("missing page")?;
        if cols[0] == "4" {
            require(lines.len() < 65536)?;
            lines.push(Line::default());
            continue;
        }
        require(
            !cols[11].is_empty()
                && x >= 0.
                && y >= 0.
                && w > 0.
                && h > 0.
                && x + w <= page.width + 1.
                && y + h <= page.height + 1.,
        )?;
        lines.last_mut().ok_or("missing line")?.add(
            cols[11],
            Rect {
                left: x,
                top: y,
                right: x + w,
                bottom: y + h,
            },
        )?;
    }
    require(!pages.is_empty())?;
    let mut sought = Sought::new(std::mem::take(counts));
    for labeled in [true, false] {
        // The second time finds what a label told where nothing names it.
        let before = sought.counts.clone();
        for (page, lines) in &mut pages {
            mark(page, lines, &mut sought, labeled)?;
        }
        if !labeled {
            sought.counts = before;
        }
    }
    *counts = sought.counts;
    require(!counts.is_empty() && counts.values().all(|n| *n > 0))?;
    Ok(pages.into_iter().map(|(page, _)| page).collect())
}

/// Take the next picture, which is of this page, and cover what is masked on it.
fn image(page: &Page, pictures: &mut impl Read) -> Result<Stream> {
    let w = (page.width * 3.).ceil() as usize;
    let h = (page.height * 3.).ceil() as usize;
    let size = format!("P6\n{w} {h}\n255\n");
    let mut head = vec![0; size.len()];
    pictures.read_exact(&mut head)?;
    require(head == size.as_bytes())?;
    let mut pixels = vec![0; w * h * 3];
    pictures.read_exact(&mut pixels)?;
    let mut budget = w * h * 8;
    for rect in &page.masks {
        let left = ((rect.left * 3.) as usize).saturating_sub(3);
        let top = ((rect.top * 3.) as usize).saturating_sub(5);
        let right = ((rect.right * 3.).ceil() as usize + 4).min(w);
        let bottom = ((rect.bottom * 3.).ceil() as usize + 6).min(h);
        require(left < right && top < bottom)?;
        budget = budget
            .checked_sub((right - left) * (bottom - top))
            .ok_or("mask area")?;
        for y in top..bottom {
            for p in pixels[(y * w + left) * 3..(y * w + right) * 3]
                .as_chunks_mut::<3>()
                .0
            {
                p.copy_from_slice(&[24, 46, 70]);
            }
        }
    }
    // The densest packing takes five times as long and saves a twentieth.
    let mut packed = ZlibEncoder::new(vec![], Compression::default());
    packed.write_all(&pixels)?;
    Ok(Stream::new(
        dictionary! {
            "Type"=>"XObject","Subtype"=>"Image","Width"=>w as i64,"Height"=>h as i64,
            "ColorSpace"=>"DeviceRGB","BitsPerComponent"=>8,"Filter"=>"FlateDecode"
        },
        packed.finish()?,
    ))
}

pub(super) fn redact(
    data: &[u8],
    counts: &mut Counts,
    over: Over<'_>,
) -> Result<(Vec<u8>, usize, &'static str)> {
    require(data.starts_with(b"%PDF-"))?;
    let images = filter(data, Mode::Images, over)?;
    require(std::str::from_utf8(&images)?.lines().count() == 2)?;
    named(&filter(data, Mode::Fonts, over)?)?;
    let pages = plan(&filter(data, Mode::Layout, over)?, counts)?;
    let written = |slanted| filter(data, Mode::Written { slanted }, over);
    straight(&written(true)?, &written(false)?, counts)?;
    let mut doc = Document::with_version("1.7");
    let tree = doc.new_object_id();
    let mut kids = vec![];
    let mut remaining = MAX_BYTES;
    let mut pictures = read(data, Mode::Render(pages.len()), over)?;
    for page in &pages {
        active(over)?;
        let img = image(page, &mut pictures)?;
        remaining = remaining
            .checked_sub(img.content.len())
            .ok_or("image size")?;
        let id = doc.add_object(img);
        let (w, h) = (page.width, page.height);
        let ops = format!("q {w} 0 0 {h} 0 0 cm /Im Do Q");
        let content = doc.add_object(Stream::new(dictionary! {}, ops.into_bytes()));
        let p = doc.add_object(dictionary! {
            "Type"=>"Page","Parent"=>tree,"MediaBox"=>vec![0.into(),0.into(),w.into(),h.into()],
            "Resources"=>dictionary!{"XObject"=>dictionary!{"Im"=>id}},"Contents"=>content
        });
        kids.push(p.into());
    }
    require(pictures.read(&mut [0])? == 0)?;
    doc.set_object(
        tree,
        dictionary! {"Type"=>"Pages","Count"=>pages.len() as i64,"Kids"=>kids},
    );
    let root = doc.add_object(dictionary! {"Type"=>"Catalog","Pages"=>tree});
    doc.trailer.set("Root", root);
    let mut out = vec![];
    doc.save_to(&mut out)?;
    require(
        out.len() <= MAX_BYTES
            && filter(&out, Mode::Text, over)?
                .iter()
                .all(|b| b.is_ascii_whitespace()),
    )?;
    Ok((
        out,
        pages.len(),
        const { TEXTS.at("document").at("pdf").words() },
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::matches::Field::{DateOfBirth, Email, Phone, RecordNumber};
    use std::fmt::Write;

    fn layout(rows: &[(usize, usize, &str)]) -> String {
        let mut data = String::from("1\t1\t0\t0\t0\t0\t0\t0\t300\t400\t-1\t###PAGE###\n");
        for (i, &(left, y, line)) in rows.iter().enumerate() {
            writeln!(
                data,
                "4\t1\t{i}\t0\t0\t0\t{left}\t{y}\t100\t10\t-1\t###LINE###"
            )
            .unwrap();
            let mut x = left;
            for (n, word) in line.split_whitespace().enumerate() {
                let w = 5 * word.len();
                writeln!(data, "5\t1\t{i}\t0\t0\t{n}\t{x}\t{y}\t{w}\t10\t100\t{word}").unwrap();
                x += w + 3;
            }
        }
        data
    }

    #[test]
    fn word_boxes_and_label_anchors_preserve_unrelated_dates() {
        let tsv = layout(&[
            (10, 10, "DATE OF BIRTH"),
            (160, 10, "Record number"),
            (10, 28, "12 Mar 1986"),
            (160, 28, "AB-72612"),
            (10, 49, "Visit 03 Mar 2026 at 09:40"),
            (10, 80, "(212) 555-0137"),
            (10, 100, "+1 212 555 0119"),
            (10, 120, "Call: 212.555.0137 today."),
            (10, 140, "Write office@example.org for details."),
            (10, 160, "Temperature 36.8 Pulse 72"),
            (10, 180, "DOB: 12 Mar 1986"),
            (10, 200, "MRN: AB-72612"),
        ]);
        let mut counts =
            Counts::from([(DateOfBirth, 0), (RecordNumber, 0), (Email, 0), (Phone, 0)]);
        let pages = plan(tsv.as_bytes(), &mut counts).unwrap();
        assert_eq!(
            counts,
            Counts::from([(DateOfBirth, 2), (RecordNumber, 2), (Email, 1), (Phone, 3)])
        );
        assert_eq!(pages.len(), 1);
        assert_eq!(pages[0].masks.len(), 8);
        assert!(pages[0].masks.contains(&Rect {
            left: 38.,
            top: 120.,
            right: 98.,
            bottom: 130.
        }));
        assert!(!pages[0].masks.iter().any(|r| r.top == 49. || r.top == 160.));
    }

    /// The words that are covered, in the order they stand.
    fn covered(rows: &[(usize, usize, &str)], field: matches::Field) -> Vec<String> {
        let tsv = layout(rows);
        let pages = plan(tsv.as_bytes(), &mut Counts::from([(field, 0)])).unwrap();
        let words = tsv
            .lines()
            .filter(|row| row.starts_with('5'))
            .filter(|row| {
                let cols: Vec<&str> = row.split('\t').collect();
                let [x, y, w]: [f64; 3] = [6, 7, 8].map(|i| cols[i].parse().unwrap());
                let within =
                    |r: &Rect| r.left <= x && x + w <= r.right && r.top <= y && y < r.bottom;
                pages[0].masks.iter().any(within)
            });
        words
            .map(|row| row.rsplit('\t').next().unwrap().to_owned())
            .collect()
    }

    #[test]
    fn values_over_two_lines_spread_out_or_far_from_their_label_are_covered() {
        let phone = [
            (10, 10, "Call (212) 555-"),
            (10, 22, "0147 or +44 20"),
            (10, 34, "7946 0958 today"),
        ];
        assert_eq!(
            covered(&phone, Phone),
            ["(212)", "555-", "0147", "+44", "20", "7946", "0958"]
        );
        let mail = [
            (10, 10, "x@example.org or second-name@"),
            (10, 22, "example.com today."),
            (10, 34, "a b"),
        ];
        assert_eq!(
            covered(&mail, Email),
            ["x@example.org", "second-name@", "example.com"]
        );
        let spread = [(10, 10, "s e c @ e x a m p l e . o r g now")];
        assert_eq!(covered(&spread, Email).concat(), "sec@example.org");
        let table = [
            (10, 10, "MRN"),
            (100, 10, "Visit"),
            (10, 30, "AB-1001"),
            (100, 30, "Room 12"),
            (10, 60, "AB-1002"),
            (100, 60, "Room 13"),
            (10, 90, "AB-1003 sent"),
            (100, 90, "File AB-1001 closed"),
        ];
        assert_eq!(
            covered(&table, RecordNumber),
            ["AB-1001", "AB-1002", "AB-1001"]
        );
        let far = [
            (10, 10, "Date of birth"),
            (240, 10, "1/2/1950"),
            (10, 60, "3/4/2026"),
        ];
        assert_eq!(covered(&far, DateOfBirth), ["1/2/1950"]);
        let broken = [
            (10, 10, "Born on 12 Mar"),
            (10, 22, "1986 in Haifa"),
            (10, 70, "MRN:"),
            (10, 82, "AB-7"),
        ];
        assert_eq!(covered(&broken, DateOfBirth), ["12", "Mar", "1986"]);
    }

    #[test]
    fn text_that_no_search_can_read_is_refused() {
        let head = "name type encoding emb sub uni object ID\n---- ---- ---- --- --- --- ----\n";
        let row = |encoding: &str, map: &str| {
            format!("{head}AAAAAA+Some Sans  CID TrueType  {encoding}  yes yes {map}  6  0\n")
        };
        for (encoding, map, fine) in [
            ("Identity-H", "yes", true),
            ("Identity-H", "no", false),
            ("Identity-V", "no", false),
            ("WinAnsi", "no", true),
        ] {
            assert_eq!(
                named(row(encoding, map).as_bytes()).is_ok(),
                fine,
                "{encoding} {map}"
            );
        }
        assert!(named(head.as_bytes()).is_ok() && named(b"").is_ok());
        let codes = layout(&[(10, 10, "a@example.org"), (10, 30, "\u{8}\u{6}\u{3} \u{4}")]);
        assert!(plan(codes.as_bytes(), &mut Counts::from([(Email, 0)])).is_err());
        let mark = layout(&[(10, 10, "a@example.org"), (10, 30, "\u{2} first point")]);
        assert!(plan(mark.as_bytes(), &mut Counts::from([(Email, 0)])).is_ok());
    }

    #[test]
    fn slanted_text_that_may_hold_a_field_is_refused() {
        let page = "Write a@example.org\nor 2026\n";
        for (slanted, field, fine) in [
            ("", Email, true),
            ("DRAFT 2026", DateOfBirth, true),
            ("DRAFT a@example.org", Phone, true),
            ("a@example.org", Email, false),
            ("Write a@example.org", Email, false), // once more than the straight text has it
            ("2 1 2 5 5\n5 0 1 4 7", Phone, false),
            ("D O B 1 2 / 0 3 / 1 9 8 6", DateOfBirth, false),
            ("MRN 72612", RecordNumber, false),
        ] {
            let all = format!("{page}{slanted}\n\u{c}");
            let counts = Counts::from([(field, 1)]);
            let result = straight(all.as_bytes(), page.as_bytes(), &counts);
            assert_eq!(result.is_ok(), fine, "{slanted} {field:?}");
        }
    }

    #[test]
    fn malformed_geometry_missing_text_and_budget_overruns_fail() {
        let data = layout(&[(12, 20, "212-555-0181")]);
        for invalid in [
            String::new(),
            "1\t1".into(),
            layout(&[]),
            data.repeat(11),
            data.replace("300", "1441"),
            data.replace("300\t400", "1400\t1400").repeat(3),
            data.replace("300", "NaN"),
            layout(&[(299, 40, "212-555-0181")]),
            layout(&[(12, 40, "Visit 2026-12-16")]),
        ] {
            assert!(plan(invalid.as_bytes(), &mut Counts::from([(Phone, 0)])).is_err());
        }
    }

    #[test]
    fn mismatched_render_size_is_refused_before_masking() {
        let picture = |head: &str, size| [head.as_bytes(), &vec![0; size]].concat();
        let page = |width| Page {
            width,
            height: 1.,
            masks: vec![],
        };
        assert!(
            image(
                &page(4. / 3.),
                &mut picture("P6\n4 3\n255\n", 36).as_slice()
            )
            .is_ok()
        );
        for (width, head, size) in [
            (1., "P6\n4 3\n255\n", 36),
            (4. / 3., "P6\n4 3\n255\n", 35),
            (4. / 3., "P5\n4 3\n255\n", 36),
            (4. / 3., "", 0),
        ] {
            assert!(
                image(&page(width), &mut picture(head, size).as_slice()).is_err(),
                "{head}"
            );
        }
    }
}
