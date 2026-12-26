//! What a site is made of: the files that its page needs, taken from a folder of a workspace.
//!
//! A hosted page has no origin of its own, so a browser would load no module or font beside it. What a page
//! needs is therefore put into the page itself. What no page names stays private.

mod markup;
mod script;

use std::{
    borrow::Cow,
    collections::{BTreeMap, BTreeSet},
    ops::Range,
    path::Path,
    sync::LazyLock,
};

use aws_lc_rs::digest;
use base64::{Engine as _, prelude::BASE64_STANDARD};
use fancy_regex::Regex;
use jarvis_contracts::Json;
use jarvis_outgoing::url::split as parts_of;
use jarvis_tools_pc::boundary::is_credential;
use percent_encoding::percent_decode_str;
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

use crate::{
    store::{hex, inside::Inside, sha256},
    workspace::download,
};
use markup::{Part, Parts, Tag};
use script::Words;

const SITE: Json = jarvis_contracts::LIMITS.at("site");
const TEXTS: Json = jarvis_contracts::TEXTS.at("sites");
const MOST_FILES: usize = SITE.at("assets").whole();
const LARGEST_FILE: usize = SITE.at("asset_bytes").whole();
const LARGEST: usize = SITE.at("build_bytes").whole();
/// How many files may each need the next.
const DEEPEST: usize = SITE.at("nested").whole();
/// The files a site may have, by the ends of their names, and the type that each has inside a page.
const KINDS: [(&str, &str); 23] = jarvis_contracts::CHOICES.at("site_file").pairs();
/// The page a site opens with.
pub const PAGE: &str = "index.html";
/// What a `link` may load.
const LOADED: [&str; 4] = ["stylesheet", "icon", "modulepreload", "preload"];
/// What one file inside another takes beside its bytes.
const AROUND: usize = 64;

/// The files of a site by their paths, as they are sent.
pub type Files = BTreeMap<String, Vec<u8>>;
/// Why a folder makes no site, in the words for its user.
pub type Unfit = Cow<'static, str>;

type Pattern = LazyLock<Option<Regex>>;
// White space is what Python takes for it, which counts four control characters more, and two letters
// more are an `i` there.
static OF_STYLE: Pattern = LazyLock::new(|| {
    Regex::new(
        r#"(?:(?i:url)\([\s\x1c-\x1f]*|@[iIİı](?i:mport)[\s\x1c-\x1f]+)['"]?([^'")\s\x1c-\x1f]+)"#,
    )
    .ok()
});
static OF_SCRIPT: Pattern = LazyLock::new(|| {
    Regex::new(r#"(?:from[\s\x1c-\x1f]*|import[\s\x1c-\x1f]*\(?[\s\x1c-\x1f]*)['"]([^'"]+)['"]"#)
        .ok()
});
/// What asks a server while the page is open.
static ASKS: Pattern = LazyLock::new(|| {
    Regex::new(r"(?:fetch|XMLHttpRequest|WebSocket|EventSource)[\s\x1c-\x1f]*(\()").ok()
});

pub const fn text(name: &str) -> &'static str {
    TEXTS.at(name).words()
}

fn unfit<T>(name: &str) -> Result<T, Unfit> {
    Err(text(name).into())
}

/// The end of a file's name, or all of its path when it has none.
fn ending(path: &str) -> String {
    let end = path.rsplit_once('.').map_or(path, |(_, end)| end);
    end.to_lowercase()
}

/// The type that a file has inside a page, `None` when no site may have it.
fn kind(ending: &str) -> Option<&'static str> {
    let mut kinds = KINDS.iter();
    kinds.find_map(|(end, kind)| (*end == ending).then_some(*kind))
}

fn is_page(ending: &str) -> bool {
    matches!(ending, "html" | "htm")
}

fn is_of_word(letter: char) -> bool {
    let group = letter.general_category_group();
    letter == '_'
        || matches!(
            group,
            GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number
        )
}

/// Where the first group of a pattern is each time that it fits, and does not begin in a string or a
/// comment. One that is `whole` begins a word.
fn found<'a>(
    pattern: &'a Pattern,
    text: &'a str,
    words: &'a dyn Fn(&str) -> Words,
    whole: bool,
) -> impl Iterator<Item = Range<usize>> + 'a {
    let (mut from, mut known) = (0, None);
    std::iter::from_fn(move || {
        loop {
            let fits = pattern.as_ref()?.captures_from_pos(text, from).ok()??;
            let (all, group) = (fits.get(0)?, fits.get(1)?);
            let is_word = whole && text[..all.start()].ends_with(is_of_word);
            // Most texts name nothing, and are not read for their words then.
            if !is_word && !known.get_or_insert_with(|| words(text)).has(all.start()) {
                from = all.end();
                return Some(group.range());
            }
            from = all.start() + 1; // behind its first sign, which is of ASCII
        }
    })
}

fn in_style(text: &str) -> impl Iterator<Item = Range<usize>> {
    found(&OF_STYLE, text, &Words::of_style, false)
}

fn in_script(text: &str) -> impl Iterator<Item = Range<usize>> {
    found(&OF_SCRIPT, text, &Words::of_script, true)
}

fn asks(script: &str) -> bool {
    found(&ASKS, script, &Words::of_script, true)
        .next()
        .is_some()
}

/// The addresses in a list of pictures, each with what is said of it. A comma ends an address only
/// before a gap: one that holds its picture has a comma in it.
fn of_set(mut set: &str) -> impl Iterator<Item = (&str, &str)> {
    std::iter::from_fn(move || {
        set = set.trim_start_matches(|sign: char| sign == ',' || sign.is_ascii_whitespace());
        let end = set
            .find(|sign: char| sign.is_ascii_whitespace())
            .unwrap_or(set.len());
        if end == 0 {
            return None;
        }
        let word = &set[..end];
        let address = word.trim_end_matches(',');
        if address.len() < word.len() {
            set = &set[end..];
            return Some((address, ""));
        }
        let rest = set[end..].find(',').map_or(set.len(), |at| end + at);
        let said = set[end..rest].trim_ascii_end();
        set = &set[rest..];
        Some((address, said))
    })
}

/// The name of the text that says why a file does not fit.
type Why = &'static str;

/// Tells `needs` of each file that a file names, or says why the file does not fit.
fn references(path: &str, data: &[u8], needs: &mut dyn FnMut(&str)) -> Result<(), Why> {
    let read = || str::from_utf8(data).map_err(|_| "unreadable");
    match ending(path).as_str() {
        "css" => {
            let style = read()?;
            in_style(style).for_each(|at| needs(&style[at]));
        }
        "js" | "mjs" => of_script(read()?, needs)?,
        end if is_page(end) => {
            for (_, part) in Parts::new(read()?) {
                match part {
                    Part::Style(style) => in_style(style).for_each(|at| needs(&style[at])),
                    Part::Script(script) => of_script(script, needs)?,
                    Part::Tag(tag) => of_tag(&tag, needs)?,
                }
            }
        }
        _ => {}
    }
    Ok(())
}

fn of_script(script: &str, needs: &mut dyn FnMut(&str)) -> Result<(), Why> {
    if asks(script) {
        return Err("asks_a_server");
    }
    in_script(script).for_each(|at| needs(&script[at]));
    Ok(())
}

/// Whether a `link` loads something that the page shows, by the words of its `rel`.
fn is_loaded(rel: &str) -> bool {
    let mut rel = rel.split_ascii_whitespace();
    rel.any(|rel| LOADED.iter().any(|it| rel.eq_ignore_ascii_case(it)))
}

/// Whether an address of a tag is that of a picture in a drawing.
fn is_drawn(tag: &str, name: &str) -> bool {
    tag == "image" && matches!(name, "href" | "xlink:href")
}

fn of_tag(tag: &Tag<'_>, needs: &mut dyn FnMut(&str)) -> Result<(), Why> {
    const READ: [&str; 9] = [
        "action",
        "src",
        "poster",
        "href",
        "rel",
        "style",
        "srcset",
        "xlink:href",
        "data",
    ];
    // Of a name that comes twice the last one counts.
    let mut values = [const { None }; READ.len()];
    for attribute in tag.attributes() {
        let (name, value) = attribute.map_err(|_| "unreadable")?;
        if let Some(at) = READ.iter().position(|read| *read == name) {
            values[at] = value;
        }
    }
    let [action, src, poster, href, rel, style, set, linked, object] =
        values.map(|value| value.filter(|value| !value.is_empty()));
    let is_barred = match tag.name.as_str() {
        "base" => true,
        "form" => action.is_some(),
        "object" => object.is_some(),
        _ => false,
    };
    if is_barred {
        return Err("barred_tag");
    }
    for drawn in [&href, &linked].into_iter().flatten() {
        if is_drawn(&tag.name, "href") {
            needs(drawn);
        }
    }
    for source in [src, poster].into_iter().flatten() {
        needs(&source);
    }
    if let Some(href) = href {
        let is_needed = match tag.name.as_str() {
            "link" => rel.is_some_and(|rel| is_loaded(&rel)),
            "a" => {
                parts_of(&href).ok_or("unreadable")?.scheme.is_none()
                    && !["#", "//", "?"].iter().any(|start| href.starts_with(start))
            }
            _ => false,
        };
        if is_needed {
            needs(&href);
        }
    }
    if let Some(style) = style {
        in_style(&style).for_each(|at| needs(&style[at]));
    }
    if let Some(set) = set {
        of_set(&set).for_each(|(address, _)| needs(address));
    }
    Ok(())
}

/// The file that an address in the file `from` leads to, or `None` for one that holds its content or is a
/// place on the page.
fn resolve(from: &str, address: &str) -> Result<Option<String>, Unfit> {
    let Some(parts) = parts_of(address) else {
        return unfit("unavailable");
    };
    if parts.scheme.as_deref() == Some("data") || address.starts_with('#') {
        return Ok(None);
    }
    let path = percent_decode_str(&parts.path).decode_utf8_lossy();
    let has_host = parts.netloc.is_some_and(|host| !host.is_empty());
    if parts.scheme.is_some() || has_host || path.starts_with('/') || path.contains('\\') {
        return unfit("absolute");
    }
    let folder = from.rsplit_once('/').map_or("", |(folder, _)| folder);
    let mut names: Vec<&str> = Vec::new();
    for name in folder.split('/').chain(path.split('/')) {
        match name {
            "" | "." => {}
            ".." if names.pop().is_none() => return unfit("outside"),
            ".." => {}
            name => names.push(name),
        }
    }
    if names.iter().any(|name| name.starts_with('.')) {
        return unfit("outside");
    }
    if names.is_empty() || path.ends_with('/') {
        names.push(PAGE);
    }
    Ok(Some(names.join("/")))
}

/// Takes the files that the page of `folder` needs from the workspace `root`, each page with what it needs
/// inside it. It ends early once `is_stopped`.
pub fn collect(root: &Inside, folder: &str, is_stopped: &dyn Fn() -> bool) -> Result<Files, Unfit> {
    let mut files = Files::new();
    let mut wanted = BTreeSet::from([PAGE.to_owned()]);
    let mut left = LARGEST;
    while let Some(path) = wanted.pop_first() {
        if is_stopped() {
            return unfit("cancelled");
        }
        if kind(&ending(&path)).is_none() {
            return unfit("unsupported");
        }
        let whole = format!("{folder}/{path}");
        let with_path = |name| text(name).replace("{path}", &path);
        if is_credential(Path::new(&whole)) {
            return Err(with_path("credential").into());
        }
        let mut leads = Ok(());
        let data = download::unchanged(root, &whole, left.min(LARGEST_FILE)).ok();
        let data = match data.map(String::from_utf8) {
            Some(Ok(page)) if is_page(&ending(&path)) => {
                Some(jarvis_reports::without_source(page).into_bytes())
            }
            Some(Ok(text)) => Some(text.into_bytes()),
            Some(Err(bytes)) => Some(bytes.into_bytes()),
            None => None,
        };
        let Some(data) = data else {
            return Err(with_path("unreadable").into());
        };
        {
            let needs = &mut |address: &str| {
                if leads.is_err() {
                    return;
                }
                match resolve(&path, address) {
                    // One more than there may be is enough to know: a file can name millions.
                    Ok(Some(next)) if wanted.len() <= MOST_FILES => {
                        if next != path && !files.contains_key(&next) {
                            wanted.insert(next);
                        }
                    }
                    Ok(_) => {}
                    Err(why) => leads = Err(why),
                }
            };
            references(&path, &data, needs).map_err(with_path)?;
        }
        leads?;
        // Whatever its name says, no program and no archive that hides one reaches visitors.
        let is_text = std::str::from_utf8(&data).is_ok_and(|text| !text.contains('\0'));
        if !is_text && let Err(why) = jarvis_kinds::glance(&path, &data) {
            return Err(why.words(&path).into());
        }
        // A report is written anew, so it may be longer than its file.
        left = match left.checked_sub(data.len()) {
            Some(left) => left,
            None => return unfit("large"),
        };
        files.insert(path, data);
        if files.len() + wanted.len() > MOST_FILES {
            return unfit("unsupported");
        }
    }
    with_pages(files, is_stopped)
}

/// What tells two builds apart.
pub fn fingerprint(files: &Files) -> String {
    let mut all = digest::Context::new(&digest::SHA256);
    for (path, data) in files {
        all.update(path.as_bytes());
        all.update(b"\0");
        all.update(&sha256(data));
    }
    hex(all.finish().as_ref())
}

/// Puts what each page needs into it.
fn with_pages(mut files: Files, is_stopped: &dyn Fn() -> bool) -> Result<Files, Unfit> {
    let mut bundle = Bundle {
        files: &files,
        left: LARGEST,
        is_stopped,
    };
    let is_whole = |(path, _): &(&String, &Vec<u8>)| is_page(&ending(path));
    let others = files.iter().filter(|file| !is_whole(file));
    let mut size: usize = others.map(|(_, data)| data.len()).sum();
    let mut pages = Vec::new();
    for (path, data) in files.iter().filter(is_whole) {
        let page = bundle.page(path, data)?;
        size += page.len();
        if size > LARGEST {
            return unfit("large");
        }
        pages.push((path.clone(), page.into_bytes()));
    }
    files.extend(pages);
    if size > LARGEST {
        return unfit("large");
    }
    Ok(files)
}

struct Bundle<'a> {
    files: &'a Files,
    /// The bytes that may still be put into pages.
    left: usize,
    is_stopped: &'a dyn Fn() -> bool,
}

/// The text of a file that was read as text before.
fn words(data: &[u8]) -> Result<&str, Unfit> {
    str::from_utf8(data).or_else(|_| unfit("unavailable"))
}

impl<'a> Bundle<'a> {
    fn page(&mut self, path: &'a str, data: &'a [u8]) -> Result<String, Unfit> {
        let source = words(data)?;
        let mut way = vec![path];
        let mut out = String::with_capacity(source.len());
        let mut copied = 0;
        for (at, part) in Parts::new(source) {
            let old = match &part {
                Part::Tag(tag) if changes(tag) => tag.text,
                Part::Tag(_) => continue,
                Part::Style(text) | Part::Script(text) => *text,
            };
            out.push_str(&source[copied..at]);
            copied = at + old.len();
            match part {
                Part::Tag(tag) => self.tag(&mut way, &tag, &mut out)?,
                Part::Style(style) => self.rewrite(&mut way, style, in_style(style), &mut out)?,
                Part::Script(text) => self.rewrite(&mut way, text, in_script(text), &mut out)?,
            }
            if out.len() > LARGEST {
                return unfit("large");
            }
        }
        out.push_str(&source[copied..]);
        Ok(out)
    }

    /// Writes a tag anew, with files in place of their addresses.
    fn tag(
        &mut self,
        way: &mut Vec<&'a str>,
        tag: &Tag<'_>,
        out: &mut String,
    ) -> Result<(), Unfit> {
        out.push('<');
        out.push_str(&tag.name);
        for attribute in tag.attributes() {
            let (name, value) = attribute.or_else(|_| unfit("unavailable"))?;
            out.push(' ');
            out.push_str(&name);
            let Some(value) = value else {
                continue;
            };
            let mut new = String::new();
            match loads(&tag.name, &name, &value) {
                Loads::File => self.put(way, &value, &mut new)?,
                Loads::Style => self.rewrite(way, &value, in_style(&value), &mut new)?,
                Loads::Pictures => {
                    for (at, (address, rest)) in of_set(&value).enumerate() {
                        new.push_str(if at == 0 { "" } else { ", " });
                        self.put(way, address, &mut new)?;
                        new.push_str(rest);
                    }
                }
                Loads::Nothing => new.push_str(&value),
            }
            out.push_str("=\"");
            escape(&new, out);
            out.push('"');
        }
        out.push('>');
        Ok(())
    }

    fn rewrite(
        &mut self,
        way: &mut Vec<&'a str>,
        source: &str,
        addresses: impl Iterator<Item = Range<usize>>,
        out: &mut String,
    ) -> Result<(), Unfit> {
        let mut copied = 0;
        for at in addresses {
            out.push_str(&source[copied..at.start]);
            copied = at.end;
            self.put(way, &source[at], out)?;
        }
        out.push_str(&source[copied..]);
        Ok(())
    }

    /// Writes the file that an address leads to. The last of `way` is the file with that address, the
    /// others are those it is put into.
    fn put(
        &mut self,
        way: &mut Vec<&'a str>,
        address: &str,
        out: &mut String,
    ) -> Result<(), Unfit> {
        let from = way.last().copied().unwrap_or_default();
        let Some(path) = resolve(from, address)? else {
            out.push_str(address);
            return Ok(());
        };
        let ending = ending(&path);
        let is_asset = !is_page(&ending) && ending != "pdf";
        let file = self.files.get_key_value(&path).filter(|_| is_asset);
        let (Some((path, data)), Some(kind)) = (file, kind(&ending)) else {
            return unfit("not_an_asset");
        };
        if way.contains(&path.as_str()) || way.len() > DEEPEST {
            return unfit("cyclic");
        }
        if (self.is_stopped)() {
            return unfit("cancelled");
        }
        let mut whole = String::new();
        let data = if matches!(ending.as_str(), "css" | "js" | "mjs") {
            let source = words(data)?;
            way.push(path);
            if ending == "css" {
                self.rewrite(way, source, in_style(source), &mut whole)?;
            } else {
                self.rewrite(way, source, in_script(source), &mut whole)?;
            }
            way.pop();
            whole.as_bytes()
        } else {
            data
        };
        let Some(left) = self.left.checked_sub(4 * data.len().div_ceil(3) + AROUND) else {
            return unfit("large_embedded");
        };
        self.left = left;
        out.push_str("data:");
        out.push_str(kind);
        out.push_str(";base64,");
        BASE64_STANDARD.encode_string(data, out);
        Ok(())
    }
}

/// What a value of an attribute has the browser load.
#[derive(PartialEq)]
enum Loads {
    Nothing,
    File,
    Style,
    Pictures,
}

fn loads(tag: &str, name: &str, value: &str) -> Loads {
    match name {
        "src" | "poster" if !value.is_empty() => Loads::File,
        "href" if tag == "link" && !value.is_empty() => Loads::File,
        name if is_drawn(tag, name) && !value.is_empty() => Loads::File,
        "style" => Loads::Style,
        "srcset" => Loads::Pictures,
        _ => Loads::Nothing,
    }
}

/// Whether a tag is written anew.
fn changes(tag: &Tag<'_>) -> bool {
    let attributes = || tag.attributes().flatten();
    if tag.name == "link" {
        let rel = attributes().filter(|(name, _)| name == "rel").last();
        let rel = rel.and_then(|(_, value)| value);
        if !rel.is_some_and(|rel| is_loaded(&rel)) {
            return false;
        }
    }
    attributes().any(|(name, value)| {
        value.is_some_and(|value| loads(&tag.name, &name, &value) != Loads::Nothing)
    })
}

fn escape(value: &str, out: &mut String) {
    let mut copied = 0;
    for (at, letter) in value.match_indices(['&', '<', '>', '"', '\'']) {
        out.push_str(&value[copied..at]);
        out.push_str(match letter {
            "&" => "&amp;",
            "<" => "&lt;",
            ">" => "&gt;",
            "\"" => "&quot;",
            _ => "&#x27;",
        });
        copied = at + 1;
    }
    out.push_str(&value[copied..]);
}

#[cfg(test)]
mod tests {
    use std::{cell::Cell, fs};

    use super::*;
    use crate::store::token;

    #[test]
    fn a_stop_ends_it_between_two_files() {
        let folder = std::env::temp_dir().join(format!("jarvis-web-{}", token().unwrap()));
        fs::create_dir_all(folder.join("web")).unwrap();
        fs::write(folder.join("web").join(PAGE), "<img src=a.png>").unwrap();
        fs::write(folder.join("web/a.png"), "a").unwrap();
        let root = Inside::root(&folder).unwrap();
        let looks = Cell::new(0);
        let built = |after| {
            looks.set(0);
            collect(&root, "web", &|| looks.replace(looks.get() + 1) == after)
        };
        let whole = built(100);
        let all = looks.get();
        for after in 0..all {
            assert_eq!(built(after).unwrap_err(), text("cancelled"));
        }
        fs::remove_dir_all(folder).unwrap();
        assert_eq!(all, 3);
        let page = &whole.unwrap()[PAGE];
        assert_eq!(**page, *b"<img src=\"data:image/png;base64,YQ==\">");
    }

    #[test]
    fn a_report_in_a_site_does_not_tell_what_it_was_made_from() {
        let report = serde_json::json!({
            "kind": "report", "title": "Tides",
            "sections": [{"name": "High water", "icon": "summary", "content": "At noon."}],
        });
        let made = jarvis_reports::create(serde_json::from_value(report).unwrap()).unwrap();
        let edited = made.replacen("At noon.", "At six.", 1);
        assert!(made.contains("jarvis-report"));
        let folder = std::env::temp_dir().join(format!("jarvis-web-{}", token().unwrap()));
        fs::create_dir_all(folder.join("web")).unwrap();
        fs::write(
            folder.join("web").join(PAGE),
            "<a href=tides.html><a href=mine.html>",
        )
        .unwrap();
        fs::write(folder.join("web/tides.html"), &made).unwrap();
        fs::write(folder.join("web/mine.html"), &edited).unwrap();
        let root = Inside::root(&folder).unwrap();
        let built = collect(&root, "web", &|| false).unwrap();
        fs::remove_dir_all(folder).unwrap();
        for (name, says) in [("tides.html", "At noon."), ("mine.html", "At six.")] {
            let page = String::from_utf8(built[name].clone()).unwrap();
            assert!(page.contains(says), "{name}");
            assert!(!page.contains("jarvis-report"), "{name}");
        }
    }

    /// A page may name millions of files. All of them are never held, nor any read of too many.
    #[test]
    fn a_page_that_names_too_many_files_is_refused_before_any_is_read() {
        let folder = std::env::temp_dir().join(format!("jarvis-web-{}", token().unwrap()));
        fs::create_dir_all(folder.join("web")).unwrap();
        let root = Inside::root(&folder).unwrap();
        let built = |others: usize| {
            let names = (0..others).map(|at| format!("<a href={at}.png>"));
            // What is there already is not one more.
            let page = names.collect::<String>() + "<a href=./><a href=0.png><a href=index.html>";
            fs::write(folder.join("web").join(PAGE), page).unwrap();
            collect(&root, "web", &|| false)
        };
        assert_eq!(built(MOST_FILES).unwrap_err(), text("unsupported"));
        for at in 0..MOST_FILES - 1 {
            fs::write(folder.join(format!("web/{at}.png")), "").unwrap();
        }
        let most = built(MOST_FILES - 1).unwrap();
        fs::remove_dir_all(folder).unwrap();
        assert_eq!(most.len(), MOST_FILES);
    }
}
