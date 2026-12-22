//! Only fixed Poppler filters see input PDFs. Each filter has a fresh offline
//! namespace. No source objects or raw streams enter the output PDF.
use crate::{
    MAX_BYTES, Result, active,
    matches::{self, Counts},
    require,
};
use jarvis_contracts::TEXTS;
use lopdf::{Document, Stream, dictionary};
use rustix::fs::{Access, MemfdFlags, access, memfd_create};
use std::{
    fs::File,
    io::{Cursor, Read, Seek, Write},
    ops::Range,
    path::Path,
    process::{Command, Stdio},
    sync::atomic::{AtomicBool, Ordering},
    thread,
    time::{Duration, Instant},
};

const LIMIT: usize = 32 * 1024 * 1024;
const MAX_PAGES: usize = 10;
const MAX_POINTS: f64 = 1440.;
const MAX_AREA: f64 = 5_000_000.;

pub(super) fn available() -> bool {
    ["bwrap", "prlimit", "pdfimages", "pdftotext", "pdftoppm"]
        .iter()
        .all(|name| {
            let path = Path::new("/usr/bin").join(name);
            path.is_file() && access(&path, Access::EXEC_OK).is_ok()
        })
}

enum Mode {
    Images,
    Layout,
    Render(usize),
    Text,
}

fn filter(data: &[u8], mode: Mode, cancel: &AtomicBool) -> Result<Vec<u8>> {
    active(cancel)?;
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
        "--cpu=12",
        &format!("--fsize={LIMIT}"),
        "--",
    ]);
    match mode {
        Mode::Images => cmd.args(["/usr/bin/pdfimages", "-list", "-"]),
        Mode::Layout => cmd.args(["/usr/bin/pdftotext", "-cropbox", "-tsv", "-", "-"]),
        Mode::Text => cmd.args(["/usr/bin/pdftotext", "-", "-"]),
        Mode::Render(n) => {
            require((1..=MAX_PAGES).contains(&n))?;
            let n = n.to_string();
            cmd.args([
                "/usr/bin/pdftoppm",
                "-cropbox",
                "-singlefile",
                "-f",
                &n,
                "-l",
                &n,
                "-r",
                "216",
                "-png",
                "-",
            ])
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
    let deadline = Instant::now() + Duration::from_secs(18);
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                require(status.success())?;
                break;
            }
            Ok(None) if Instant::now() < deadline && !cancel.load(Ordering::Acquire) => {
                thread::sleep(Duration::from_millis(10))
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return Err("PDF filter stopped".into());
            }
        }
    }
    active(cancel)?;
    require(output.metadata()?.len() < LIMIT as u64)?;
    output.rewind()?;
    let mut result = vec![];
    output.take(LIMIT as u64).read_to_end(&mut result)?;
    require(result.len() < LIMIT)?;
    Ok(result)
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

#[derive(Default)]
struct Line {
    text: String,
    words: Vec<(Range<usize>, Rect)>,
}

impl Line {
    fn add(&mut self, text: &str, rect: Rect) -> Result<()> {
        if !self.text.is_empty() {
            self.text.push(' ');
        }
        let begin = self.text.len();
        self.text.push_str(text);
        require(self.text.len() <= 32768)?;
        self.words.push((begin..self.text.len(), rect));
        Ok(())
    }

    fn cover(&self, span: Range<usize>) -> Result<Rect> {
        let mut boxes = self
            .words
            .iter()
            .filter(|(word, _)| word.start < span.end && word.end > span.start)
            .map(|(_, r)| *r);
        let mut result = boxes.next().ok_or("empty mask")?;
        for r in boxes {
            result.left = result.left.min(r.left);
            result.top = result.top.min(r.top);
            result.right = result.right.max(r.right);
            result.bottom = result.bottom.max(r.bottom);
        }
        Ok(result)
    }
}

fn mark(page: &mut Page, lines: &[Line], counts: &mut Counts) -> Result<()> {
    require(lines.iter().any(|l| !l.words.is_empty()))?;
    for (&key, count) in counts {
        let anchors = lines
            .iter()
            .filter(|l| matches::label(&l.text) == Some(key))
            .filter_map(|l| l.words.first().map(|(_, rect)| *rect))
            .collect::<Vec<_>>();
        require(anchors.len().saturating_mul(lines.len()) <= 10_000_000)?;
        for l in lines {
            let Some((_, first)) = l.words.first() else {
                continue;
            };
            let (x, y) = (first.left, first.top);
            let labeled = anchors.iter().any(|r| {
                ((x - r.left).abs() <= 8. && (r.bottom..=r.bottom + 24.).contains(&y))
                    || ((y - r.top).abs() <= 4. && (r.right..=r.right + 200.).contains(&x))
            });
            for span in key.find(&l.text, labeled) {
                page.masks.push(l.cover(span)?);
                require(page.masks.len() <= 32768)?;
                *count += 1;
            }
        }
    }
    Ok(())
}

fn plan(tsv: &[u8], counts: &mut Counts) -> Result<Vec<Page>> {
    let mut pages: Vec<Page> = vec![];
    let mut lines: Vec<Line> = vec![];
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
        match cols[0] {
            "1" => {
                if let Some(page) = pages.last_mut() {
                    mark(page, &lines, counts)?;
                }
                lines.clear();
                area += w * h;
                require(
                    w > 0.
                        && w <= MAX_POINTS
                        && h > 0.
                        && h <= MAX_POINTS
                        && area <= MAX_AREA
                        && pages.len() < MAX_PAGES,
                )?;
                pages.push(Page {
                    width: w,
                    height: h,
                    masks: vec![],
                });
            }
            "4" => {
                require(!pages.is_empty() && lines.len() < 65536)?;
                lines.push(Line::default());
            }
            _ => {
                let p = pages.last().ok_or("missing page")?;
                require(
                    !cols[11].is_empty()
                        && x >= 0.
                        && y >= 0.
                        && w > 0.
                        && h > 0.
                        && x + w <= p.width + 1.
                        && y + h <= p.height + 1.,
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
        }
    }
    mark(pages.last_mut().ok_or("empty document")?, &lines, counts)?;
    require(!counts.is_empty() && counts.values().all(|n| *n > 0))?;
    Ok(pages)
}

fn image(page: &Page, bytes: &[u8]) -> Result<Stream> {
    let mut reader = png::Decoder::new(Cursor::new(bytes)).read_info()?;
    let w = (page.width * 3.).ceil() as usize;
    let h = (page.height * 3.).ceil() as usize;
    let info = reader.info();
    require(
        info.width as usize == w
            && info.height as usize == h
            && info.color_type == png::ColorType::Rgb
            && info.bit_depth == png::BitDepth::Eight
            && info.animation_control.is_none()
            && reader.output_buffer_size() == Some(w * h * 3),
    )?;
    let mut pixels = vec![0; w * h * 3];
    let frame = reader.next_frame(&mut pixels)?;
    require(frame.buffer_size() == pixels.len())?;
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
    let mut stream = Stream::new(
        dictionary! {
            "Type"=>"XObject","Subtype"=>"Image","Width"=>w as i64,"Height"=>h as i64,
            "ColorSpace"=>"DeviceRGB","BitsPerComponent"=>8
        },
        pixels,
    );
    stream.compress()?;
    Ok(stream)
}

pub(super) fn redact(
    data: &[u8],
    counts: &mut Counts,
    cancel: &AtomicBool,
) -> Result<(Vec<u8>, usize, &'static str)> {
    require(data.starts_with(b"%PDF-"))?;
    let images = filter(data, Mode::Images, cancel)?;
    require(std::str::from_utf8(&images)?.lines().count() == 2)?;
    let pages = plan(&filter(data, Mode::Layout, cancel)?, counts)?;
    let mut doc = Document::with_version("1.7");
    let tree = doc.new_object_id();
    let mut kids = vec![];
    let mut remaining = MAX_BYTES;
    for (index, page) in pages.iter().enumerate() {
        let png = filter(data, Mode::Render(index + 1), cancel)?;
        let img = image(page, &png)?;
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
            && filter(&out, Mode::Text, cancel)?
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
        let mut png = vec![];
        {
            let mut enc = png::Encoder::new(&mut png, 4, 3);
            enc.set_color(png::ColorType::Rgb);
            enc.write_header()
                .unwrap()
                .write_image_data(&[0; 36])
                .unwrap();
        }
        assert!(
            image(
                &Page {
                    width: 1.,
                    height: 1.,
                    masks: vec![]
                },
                &png
            )
            .is_err()
        );
    }
}
