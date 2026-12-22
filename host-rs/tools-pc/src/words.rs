//! A command line as bash reads it: its words and operators, without running anything.

/// The command holds something that is not read for certain here.
#[derive(Debug, PartialEq, Eq)]
pub struct Unreadable;

/// One word as the shell sees it: its text with quotes taken off, and what it holds.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Word {
    pub text: String,
    /// The shell changes it, so it could be any other: a `$` or a backtick outside single quotes, or
    /// a brace expansion outside all quotes.
    pub expanded: bool,
    /// `*`, `?` or `[…]` outside quotes: the shell may match file names.
    pub globbed: bool,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Token {
    Word(Word),
    Operator(&'static str),
}

/// The longest first, so that `&&` is one operator and not two.
const OPERATORS: [&str; 24] = [
    "<<<", "<<-", "&>>", ";;&", "&&", "||", ";;", ";&", "|&", ">>", "<<", ">&", "<&", "&>", ">|",
    "<>", ";", "&", "|", "(", ")", "<", ">", "\n",
];
const REDIRECTS: [&str; 9] = [">>", ">&", "<&", "&>", "&>>", ">|", "<>", "<", ">"];
/// Those that `2` may stand before, as in `2>`.
const NUMBERED: [&str; 7] = ["<", ">", ">>", "<>", ">|", ">&", "<&"];
/// Stands for a quoted or expanded part of a word where braces are looked for.
const QUOTED: char = '\0';

/// A word while it is read.
#[derive(Default)]
struct Reading {
    word: Word,
    /// The word with everything quoted or expanded turned into [`QUOTED`].
    bare: String,
    begun: bool,
    bracket: bool,
}

impl Reading {
    fn quoted(&mut self, text: &str) {
        self.word.text.push_str(text);
        self.bare.push(QUOTED);
        self.begun = true;
    }

    fn end(&mut self, tokens: &mut Vec<Token>) {
        let mut read = std::mem::take(self);
        if read.begun {
            read.word.expanded |= is_braced(&read.bare);
            tokens.push(Token::Word(read.word));
        }
    }

    fn is_number(&self) -> bool {
        let text = &self.word.text;
        self.begun && !text.is_empty() && text.bytes().all(|byte| byte.is_ascii_digit())
    }
}

/// Splits a command into words and operators as bash does. A backslash before a newline joins two
/// lines, `#` starts a comment only at the start of a word, and a newline ends a command as `;` does.
/// A quote or `$( )` left open, a here-document and a process substitution are not read.
pub fn tokens(command: &str) -> Result<Vec<Token>, Unreadable> {
    let mut tokens = Vec::new();
    let mut read = Reading::default();
    let mut at = 0;
    while let Some(char) = command[at..].chars().next() {
        let rest = &command[at..];
        match char {
            '\\' => {
                let next = rest[1..].chars().next().ok_or(Unreadable)?;
                if next != '\n' {
                    read.quoted(next.encode_utf8(&mut [0; 4]));
                }
                at += 1 + next.len_utf8();
            }
            '\'' => {
                let end = rest[1..].find('\'').ok_or(Unreadable)?;
                read.quoted(&rest[1..=end]);
                at += end + 2;
            }
            '"' => {
                let (length, expanded) = double_quoted(&rest[1..], &mut read.word.text)?;
                read.quoted("");
                read.word.expanded |= expanded;
                at += 1 + length;
            }
            '$' | '`' => {
                let length = expansion(rest)?;
                read.quoted(&rest[..length]);
                read.word.expanded = true;
                at += length;
            }
            ' ' | '\t' => {
                read.end(&mut tokens);
                at += 1;
            }
            '#' if !read.begun => at += rest.find('\n').unwrap_or(rest.len()),
            _ => match OPERATORS
                .iter()
                .find(|operator| rest.starts_with(**operator))
            {
                Some(&"\n") => {
                    read.end(&mut tokens);
                    tokens.push(Token::Operator(";"));
                    at += 1;
                }
                Some(&("<<" | "<<-")) => return Err(Unreadable),
                Some(&("<" | ">")) if rest[1..].starts_with('(') => return Err(Unreadable),
                Some(operator) => {
                    if NUMBERED.contains(operator) && read.is_number() {
                        read = Reading::default(); // a descriptor, and no word of the command
                    }
                    read.end(&mut tokens);
                    tokens.push(Token::Operator(operator));
                    at += operator.len();
                }
                None => {
                    if matches!(char, '*' | '?') || (char == ']' && read.bracket) {
                        read.word.globbed = true;
                    }
                    read.bracket |= char == '['; // alone, as the command, it matches nothing
                    read.word.text.push(char);
                    read.bare.push(char);
                    read.begun = true;
                    at += char.len_utf8();
                }
            },
        }
    }
    read.end(&mut tokens);
    Ok(tokens)
}

/// Whether a word holds a brace expansion: a `,` or `..` between its first `{` and last `}`. Bash
/// reads `{a},}` as one, and `{}`, `{a}` or a `{` never closed as none.
fn is_braced(bare: &str) -> bool {
    match (bare.find('{'), bare.rfind('}')) {
        (Some(first), Some(last)) if first < last => {
            let inside = &bare[first + 1..last];
            inside.contains(',') || inside.contains("..")
        }
        _ => false,
    }
}

/// Reads what follows an opening double quote into `text`: how long it is with its closing quote,
/// and whether the shell changes it.
fn double_quoted(rest: &str, text: &mut String) -> Result<(usize, bool), Unreadable> {
    let (mut at, mut expanded) = (0, false);
    while let Some(char) = rest[at..].chars().next() {
        let next = rest[at + char.len_utf8()..].chars().next();
        match (char, next) {
            ('"', _) => return Ok((at + 1, expanded)),
            ('\\', Some('\n')) => at += 2,
            ('\\', Some(plain @ ('$' | '`' | '"' | '\\'))) => {
                text.push(plain);
                at += 2;
            }
            ('$' | '`', _) => {
                let length = expansion(&rest[at..])?;
                text.push_str(&rest[at..at + length]);
                (at, expanded) = (at + length, true);
            }
            _ => {
                text.push(char);
                at += char.len_utf8();
            }
        }
    }
    Err(Unreadable)
}

/// How long the `$…` or backtick expansion is that `rest` begins with.
fn expansion(rest: &str) -> Result<usize, Unreadable> {
    let end = match rest.as_bytes() {
        [b'`', ..] => rest[1..].find('`').map(|end| end + 1),
        [_, b'(', ..] => closing(&rest[1..], '(', ')').map(|end| end + 1),
        [_, b'{', ..] => closing(&rest[1..], '{', '}').map(|end| end + 1),
        [_, b'\'', ..] => rest[2..].find('\'').map(|end| end + 2),
        _ => Some(0),
    };
    end.map(|end| end + 1).ok_or(Unreadable)
}

/// Where the bracket that `text` begins with closes.
fn closing(text: &str, opener: char, closer: char) -> Option<usize> {
    let mut depth = 0_usize;
    for (at, char) in text.char_indices() {
        if char == opener {
            depth += 1;
        } else if char == closer {
            depth -= 1;
            if depth == 0 {
                return Some(at);
            }
        }
    }
    None
}

/// The commands inside `$( )`, `<( )`, `>( )` and backticks. None when one is never closed.
pub fn substitutions(command: &str) -> Option<Vec<&str>> {
    let mut found = Vec::new();
    let mut at = 0;
    while let Some(byte) = command.as_bytes().get(at) {
        let rest = command.get(at + 1..).unwrap_or_default();
        match byte {
            b'`' => {
                let end = rest.find('`')?;
                found.push(&rest[..end]);
                at += end + 2;
            }
            b'$' | b'<' | b'>' if rest.starts_with('(') => {
                let end = closing(rest, '(', ')')?;
                found.push(&rest[1..end]);
                at += end + 2;
            }
            _ => at += 1,
        }
    }
    Some(found)
}

/// Each simple command's words: split at operators, without what a redirection leads to. A keyword
/// counts only where a command starts: `rm do -rf ~` is one command.
pub fn simple_commands(tokens: Vec<Token>, keywords: &[String]) -> Vec<Vec<Word>> {
    let mut commands = vec![Vec::new()];
    let mut target = false;
    for token in tokens {
        match (token, commands.last_mut()) {
            (Token::Operator(operator), _) => {
                target = REDIRECTS.contains(&operator);
                if !target {
                    commands.push(Vec::new());
                }
            }
            (Token::Word(_), _) if target => target = false,
            (Token::Word(word), Some(words)) => {
                if !words.is_empty() || word.expanded || !keywords.contains(&word.text) {
                    words.push(word);
                }
            }
            (Token::Word(_), None) => {}
        }
    }
    commands.retain(|words| !words.is_empty());
    commands
}
