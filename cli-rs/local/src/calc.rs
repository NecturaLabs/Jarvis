//! A bounded arithmetic grammar. Decimal tokens and arithmetic stay rational.
use crate::{Error, Result};
use num_bigint::BigInt;
use num_rational::BigRational as Number;
use num_traits::{One, Signed, ToPrimitive, Zero};
use regex::Regex;
use serde_json::{Value, json};
use std::{collections::HashSet, sync::LazyLock};

type Math<T> = std::result::Result<T, &'static str>;
const LARGE: &str = "The answer is too big to work out.";
const DOMAIN: &str = "The answer is not a real number.";
const ZERO: &str = "You can't divide by zero.";
const SYNTAX: &str = "Use a valid arithmetic expression without thousands separators.";
const MAX_BITS: u64 = 100_000;
const MAX_POWER: i32 = 10000;

static TOKEN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
    r"(?i)^(?:0x(?:_?[0-9a-f])+|0b(?:_?[01])+|0o(?:_?[0-7])+|(?:[0-9](?:_?[0-9])*(?:\.(?:[0-9](?:_?[0-9])*)?)?|\.[0-9](?:_?[0-9])*)(?:e[+-]?[0-9](?:_?[0-9])*)?)"
).unwrap()
});
/// A number as people write it, at the start of a text: in the forms the calculator reads, with an
/// exponent, below one (0,125 or .125: the digits after the mark are a fraction and no number of
/// their own) and as plain digits.
static BASED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:0[xX](?:_?[0-9a-fA-F])+|0[bB](?:_?[01])+|0[oO](?:_?[0-7])+)").unwrap()
});
static EXPONENT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:[0-9](?:_?[0-9])*(?:\.(?:[0-9](?:_?[0-9])*)?)?|\.[0-9](?:_?[0-9])*)[eE][+-]?[0-9](?:_?[0-9])*").unwrap()
});
static FRACTION: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^(?:0(?:_?0)*[.,]|\.)[0-9](?:_?[0-9])*").unwrap());
static DIGITS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[0-9](?:_?[0-9])*").unwrap());
static BELOW_ONE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^0(?:_?0)*[.,][0-9]").unwrap());
/// What stands between groups of digits.
const MARKS: [char; 6] = ['.', ',', '\'', ' ', '\u{a0}', '\u{202f}'];
/// The numbers kept of each kind of source.
const MOST_KNOWN: usize = 4000;
/// A longer run of digits and marks is read one number at a time.
const LONGEST: usize = 64;

fn integer(n: i32) -> Number {
    Number::from_integer(n.into())
}
fn size(n: &Number) -> u64 {
    n.numer().bits().max(n.denom().bits())
}
fn bounded(x: Number) -> Math<Number> {
    if size(&x) > MAX_BITS {
        Err(LARGE)
    } else {
        Ok(x)
    }
}
fn approx(x: f64) -> Math<Number> {
    if x.is_nan() {
        return Err(DOMAIN);
    }
    Number::from_float(x).ok_or(LARGE)
}
fn float(x: &Number) -> Math<f64> {
    x.to_f64().filter(|v| v.is_finite()).ok_or(LARGE)
}

fn literal(token: &str) -> Math<(Number, usize)> {
    let s = token.to_ascii_lowercase().replace('_', "");
    for (prefix, radix) in [("0x", 16), ("0b", 2), ("0o", 8)] {
        if let Some(raw) = s.strip_prefix(prefix) {
            let n = BigInt::parse_bytes(raw.as_bytes(), radix).ok_or(SYNTAX)?;
            let digits = n.to_string().trim_matches('0').len();
            return Ok((Number::from_integer(n), digits));
        }
    }
    let (mantissa, exp) = if let Some((base, power)) = s.split_once('e') {
        let exponent = power.parse::<i32>().map_err(|_| LARGE)?;
        if exponent.unsigned_abs() > MAX_POWER as u32
            || s.parse::<f64>().is_ok_and(|n| n.is_infinite())
        {
            return Err(LARGE);
        }
        (base, exponent)
    } else {
        (s.as_str(), 0)
    };
    let (whole, frac) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    if whole.starts_with('0')
        && whole.len() > 1
        && !(whole.trim_matches('0').is_empty() && mantissa.contains('.'))
    {
        return Err(SYNTAX);
    }
    let raw = format!("{whole}{frac}");
    let n = BigInt::parse_bytes(raw.as_bytes(), 10).ok_or(SYNTAX)?;
    let x = Number::from_integer(n) * integer(10).pow(exp - frac.len() as i32);
    Ok((x, raw.trim_matches('0').len()))
}

fn logarithm(x: &Number) -> Math<f64> {
    if x <= &Number::zero() {
        return Err(DOMAIN);
    }
    if *x > Number::new(1.into(), 2.into()) && *x < integer(2) {
        return Ok(float(&(x - Number::one()))?.ln_1p());
    }
    let log = |n: &BigInt| {
        let shift = n.bits().saturating_sub(52);
        (n >> shift).to_f64().unwrap().ln() + shift as f64 * std::f64::consts::LN_2
    };
    Ok(log(x.numer()) - log(x.denom()))
}

fn power(x: Number, y: &Number) -> Math<Number> {
    if x.is_zero() && y.is_negative() {
        return Err(ZERO);
    }
    if y.is_integer() {
        let p = y.to_integer().to_i32().ok_or(LARGE)?;
        if p.unsigned_abs() > MAX_POWER as u32 || u64::from(p.unsigned_abs()) * size(&x) > MAX_BITS
        {
            return Err(LARGE);
        }
        return Ok(x.pow(p));
    }
    if x.is_negative() {
        return Err(DOMAIN);
    }
    approx(float(&x)?.powf(float(y)?))
}

fn func(name: &str, args: Vec<Number>) -> Math<Number> {
    let range = match name {
        "min" | "max" => 1..=20,
        "round" | "log" => 1..=2,
        _ => 1..=1,
    };
    if !range.contains(&args.len()) {
        return Err("Check the number of function arguments.");
    }
    let x = &args[0];
    match name {
        "abs" => Ok(x.abs()),
        "min" => Ok(args.into_iter().min().unwrap()),
        "max" => Ok(args.into_iter().max().unwrap()),
        "floor" => Ok(x.floor()),
        "ceil" => Ok(x.ceil()),
        "round" => {
            let places = args.get(1).cloned().unwrap_or_else(Number::zero);
            if !places.is_integer() || places.is_negative() || places > integer(10) {
                return Err("Rounding takes 0 to 10 places.");
            }
            let scale = integer(10).pow(places.to_integer().to_i32().unwrap());
            Ok((x * &scale).round() / scale)
        }
        "factorial" => {
            if !x.is_integer() || x.is_negative() {
                return Err("A factorial needs a nonnegative whole number.");
            }
            let n = x
                .to_integer()
                .to_u32()
                .filter(|&n| n <= 1000)
                .ok_or(LARGE)?;
            Ok(Number::from_integer((1..=n).map(BigInt::from).product()))
        }
        "sqrt" => {
            if x.is_negative() {
                return Err(DOMAIN);
            }
            let root = Number::new(x.numer().sqrt(), x.denom().sqrt());
            if &root * &root == *x {
                Ok(root)
            } else {
                approx(float(x)?.sqrt())
            }
        }
        "log" | "log2" | "log10" => {
            let default = integer(if name == "log2" { 2 } else { 10 });
            let base = args.get(1).unwrap_or(&default);
            let divisor = logarithm(base)?;
            if divisor == 0.0 {
                return Err(DOMAIN);
            }
            let result = logarithm(x)? / divisor;
            if let Some(n) = result.round().to_i32()
                && power(base.clone(), &integer(n)).is_ok_and(|v| v == *x)
            {
                return Ok(integer(n));
            }
            approx(result)
        }
        "ln" => approx(logarithm(x)?),
        "exp" => approx(float(x)?.exp()),
        "radians" => approx(float(x)?.to_radians()),
        "degrees" => approx(float(x)?.to_degrees()),
        "sin" | "cos" | "tan" => {
            let v = float(x)?;
            let epsilon = ((v.abs().next_up() - v.abs()) * 4.0).min(1e-9);
            if name == "tan" && v.cos().abs() <= epsilon {
                return Err("Tangent is undefined.");
            }
            let y = match name {
                "sin" => v.sin(),
                "cos" => v.cos(),
                _ => v.tan(),
            };
            approx(if (y - y.round()).abs() <= epsilon {
                y.round()
            } else {
                y
            })
        }
        _ => Err("Unknown arithmetic function."),
    }
}

struct Parser<'a> {
    rest: &'a str,
    nodes: usize,
    depth: usize,
    operands: Vec<Number>,
}

impl Parser<'_> {
    fn consume(&mut self, s: &str) -> bool {
        if let Some(t) = self.rest.trim_start().strip_prefix(s) {
            self.rest = t;
            true
        } else {
            false
        }
    }

    fn atom(&mut self) -> Math<Number> {
        self.rest = self.rest.trim_start();
        if self.consume("-") {
            return Ok(-self.expr(5)?);
        }
        if self.consume("+") {
            return self.expr(5);
        }
        if let Some(token) = TOKEN.find(self.rest) {
            let (mut x, digits) = literal(token.as_str())?;
            if digits >= 3 {
                self.operands.push(x.clone());
            }
            self.rest = &self.rest[token.end()..];
            let adjacent = self.rest.starts_with('%');
            if let Some(next) = self.rest.trim_start().strip_prefix('%') {
                let operand = |s: &str| {
                    s.starts_with(|c: char| {
                        c.is_ascii_alphanumeric() || matches!(c, '(' | '.' | '_')
                    })
                };
                if adjacent && next.strip_prefix('-').is_some_and(operand) {
                    return Err("Ambiguous percent before minus. Use mod for a remainder.");
                }
                if !operand(next.trim_start())
                    && (adjacent || !next.trim_start().starts_with(['+', '-']))
                {
                    self.rest = next;
                    x /= integer(100);
                }
            }
            return Ok(x);
        }
        let end = self
            .rest
            .find(|c: char| !c.is_ascii_alphanumeric() && c != '_')
            .unwrap_or(self.rest.len());
        let name = &self.rest[..end];
        self.rest = &self.rest[end..];
        if !self.consume("(") {
            return match name {
                "pi" => approx(std::f64::consts::PI),
                "tau" => approx(std::f64::consts::TAU),
                "e" => approx(std::f64::consts::E),
                _ => Err(SYNTAX),
            };
        }
        self.depth += 1;
        if self.depth > 30 {
            return Err("Too many nested brackets.");
        }
        let mut args = vec![self.expr(0)?];
        while self.consume(",") {
            if name.is_empty() || args.len() == 20 {
                return Err(SYNTAX);
            }
            args.push(self.expr(0)?);
        }
        if !self.consume(")") {
            return Err(SYNTAX);
        }
        self.depth -= 1;
        if name.is_empty() {
            Ok(args.remove(0))
        } else {
            func(name, args)
        }
    }

    fn expr(&mut self, min: u8) -> Math<Number> {
        self.nodes += 1;
        if self.nodes > 100 {
            return Err("Expression too long.");
        }
        let mut x = bounded(self.atom()?)?;
        if self.consume("!") {
            x = func("factorial", vec![x])?;
        }
        loop {
            self.rest = self.rest.trim_start();
            let Some((op, prec)) = [
                ("**", 6),
                ("//", 3),
                ("mod", 3),
                ("*", 3),
                ("/", 3),
                ("%", 3),
                ("+", 1),
                ("-", 1),
            ]
            .into_iter()
            .find(|(op, _)| self.rest.starts_with(op)) else {
                break;
            };
            if prec < min {
                break;
            }
            self.rest = &self.rest[op.len()..];
            let rhs = self.expr(if op == "**" { 5 } else { prec + 1 })?;
            if matches!(op, "/" | "//" | "mod" | "%") && rhs.is_zero() {
                return Err(ZERO);
            }
            x = bounded(match op {
                "**" => power(x, &rhs)?,
                "*" => x * rhs,
                "+" => x + rhs,
                "-" => x - rhs,
                "/" => x / rhs,
                "//" => (x / rhs).floor(),
                _ => &x - (&x / &rhs).floor() * rhs,
            })?;
        }
        Ok(x)
    }
}

fn evaluate(expression: &str) -> Math<(String, Vec<Number>)> {
    let input = expression
        .replace(['×', '·'], "*")
        .replace('÷', "/")
        .replace(['−', '–'], "-")
        .replace('^', "**");
    if !input.is_ascii() || input.len() > 600 {
        return Err(SYNTAX);
    }
    let mut parser = Parser {
        rest: &input,
        depth: 0,
        nodes: 0,
        operands: vec![],
    };
    let value = parser.expr(0)?;
    if !parser.rest.trim().is_empty() {
        return Err(SYNTAX);
    }
    Ok((shown(value), parser.operands))
}

fn shown(x: Number) -> String {
    if x.is_integer() && x.numer().abs() < BigInt::from(10).pow(20) {
        return x.to_integer().to_string();
    }
    let mut exponent =
        x.numer().abs().to_string().len() as i32 - x.denom().to_string().len() as i32;
    let mut normalized = x.abs() / integer(10).pow(exponent);
    if normalized < Number::one() {
        normalized *= integer(10);
        exponent -= 1;
    }
    let scaled = normalized * integer(1_000_000_000);
    let mut sig = scaled.to_integer().to_u64().unwrap();
    let double = scaled.fract() * integer(2);
    if double > Number::one() || double == Number::one() && sig % 2 == 1 {
        sig += 1;
    }
    if sig == 10_000_000_000 {
        sig /= 10;
        exponent += 1;
    }
    let mut digits = sig.to_string();
    let scientific = !(-6..10).contains(&exponent);
    if scientific {
        digits.insert(1, '.');
    } else if exponent < 0 {
        digits = format!("0.{}{digits}", "0".repeat((-exponent - 1) as usize));
    } else {
        digits.insert((exponent + 1) as usize, '.');
    }
    let mut result = digits
        .trim_end_matches('0')
        .trim_end_matches('.')
        .to_owned();
    if scientific {
        result.push_str(&format!("e{exponent:+}"));
    }
    if x.is_negative() {
        result.insert(0, '-');
    }
    result
}

fn grouped(raw: &str) -> String {
    if raw.contains('e') {
        return raw.into();
    }
    let mut out = raw.to_owned();
    let mut index = raw.find('.').unwrap_or(raw.len());
    while index > 3 + usize::from(raw.starts_with('-')) {
        index -= 3;
        out.insert(index, ',');
    }
    out
}

/// Digits in groups, as one number or several. After a comma or a space, 0.125 begins a number of
/// its own. Only 000 can be a group of thousands there.
fn grouped_digits(text: &str) -> usize {
    let mut end = 0;
    let mut rest = text;
    while let Some(digits) = DIGITS.find(rest) {
        end = text.len() - rest.len() + digits.end();
        rest = &text[end..];
        let Some(mark) = rest.chars().next().filter(|c| MARKS.contains(c)) else {
            break;
        };
        rest = &rest[mark.len_utf8()..];
        let thousands = rest.starts_with("000.") || rest.starts_with("000,");
        if mark != '.' && !thousands && BELOW_ONE.is_match(rest) {
            break;
        }
    }
    end
}

/// Three significant digits or more need a source, and more than 40 never have one.
fn keep(number: &str, out: &mut Vec<Number>) {
    let number = number.trim_start_matches('0');
    if number.len() <= 2 * LONGEST
        && let Ok((value, 3..=40)) = literal(if number.is_empty() { "0" } else { number })
        && size(&value) <= 4000
    {
        out.push(value);
    }
}

/// Every number a reader could take from digits in groups: each part, and the whole.
fn readings(token: &str, out: &mut Vec<Number>) {
    let runs = |text: &str, out: &mut Vec<Number>| {
        text.split(|c: char| !c.is_ascii_digit())
            .filter(|run| run.trim_start_matches('0').len() <= 40)
            .for_each(|run| keep(run, out));
    };
    runs(token, out);
    let plain = token.replace('_', "");
    if plain != token {
        runs(&plain, out);
    }
    if token.chars().count() > LONGEST {
        return;
    }
    let parts: Vec<_> = plain.split(MARKS).collect();
    let marks: Vec<_> = plain.chars().filter(|c| MARKS.contains(c)).collect();
    let (Some(&last), [head @ .., tail]) = (marks.last(), &parts[..]) else {
        return;
    };
    let same = |marks: &[char]| marks.windows(2).all(|pair| pair[0] == pair[1]);
    let threes = |parts: &[&str]| parts.iter().all(|part| part.len() == 3);
    if same(&marks) && threes(&parts[1..]) {
        keep(&parts.concat(), out);
    }
    let before = &marks[..marks.len() - 1];
    if matches!(last, '.' | ',')
        && (head.len() == 1 || same(before) && before[0] != last && threes(&head[1..]))
    {
        keep(&format!("{}.{tail}", head.concat()), out);
    }
}

/// The numbers in a text, in every way they could be meant.
fn numbers_in(text: &str) -> Vec<Number> {
    let mut out = vec![];
    let mut at = 0;
    let mut after_digit = false;
    while let Some(next) = text[at..].find(|c: char| c.is_ascii_digit() || c == '.') {
        after_digit &= next == 0;
        at += next;
        let rest = &text[at..];
        let token = |pattern: &Regex| pattern.find(rest).map(|found| found.as_str());
        let read = if let Some(token) = token(&BASED).or_else(|| token(&EXPONENT)) {
            let power = token.to_ascii_lowercase().replace('_', "");
            let power = power.split_once('e').filter(|_| !BASED.is_match(token));
            let near = |power: &str| power.parse::<i32>().is_ok_and(|n| n.abs() <= 1000);
            if token.len() <= LONGEST && power.is_none_or(|(_, power)| near(power)) {
                keep_exact(token, &mut out);
            }
            token.len()
        } else if let Some(token) = token(&FRACTION).filter(|_| !after_digit) {
            if token.len() <= LONGEST {
                let digits = token.rsplit(['.', ',']).next().unwrap_or_default();
                keep(&format!(".{digits}"), &mut out);
            }
            token.len()
        } else {
            let end = grouped_digits(rest);
            readings(&rest[..end], &mut out);
            end
        };
        // A lone point is no number.
        at += read.max(1);
        after_digit = read > 0;
    }
    out
}
/// A number in a form of its own, whose zeros in front mean something.
fn keep_exact(token: &str, out: &mut Vec<Number>) {
    let based = BASED.is_match(token);
    if based {
        if let Ok((value, 3..=40)) = literal(token) {
            out.push(value);
        }
    } else {
        keep(token, out);
    }
}

/// Numbers up to the most that are kept. A full one takes no more, or drops its oldest.
#[derive(Default)]
struct Known {
    all: HashSet<Number>,
    newest: std::collections::VecDeque<Number>,
    unread: Vec<String>,
    drops: bool,
}
impl Known {
    fn read(&mut self) {
        for text in self.unread.drain(..) {
            for number in numbers_in(&text) {
                if self.all.contains(&number) {
                    continue;
                }
                if self.all.len() >= MOST_KNOWN {
                    let oldest = self.newest.pop_front().filter(|_| self.drops);
                    let Some(oldest) = oldest else { break };
                    self.all.remove(&oldest);
                }
                self.newest.push_back(number.clone());
                self.all.insert(number);
            }
        }
    }
}

/// The numbers that somebody gave the model, so that a sum on invented ones is noticed. The user's
/// are apart from those of the chat before and of what tools returned.
pub struct Sources {
    words: Known,
    before: Known,
    results: Known,
    nudged: HashSet<String>,
    staged: Vec<String>,
    current_nudges: HashSet<String>,
}

impl Default for Sources {
    fn default() -> Self {
        Self {
            words: Known::default(),
            before: Known::default(),
            results: Known {
                drops: true,
                ..Known::default()
            },
            nudged: HashSet::new(),
            staged: vec![],
            current_nudges: HashSet::new(),
        }
    }
}

impl Sources {
    /// The user's own words, or text that came with them.
    pub fn add(&mut self, text: &str) {
        self.words.unread.push(text.into());
    }
    /// A text of the chat before this request, the newest first.
    pub fn earlier(&mut self, text: &str) {
        self.before.unread.push(text.into());
    }
    /// A text the model has read in this request.
    pub fn found(&mut self, text: &str) {
        self.results.unread.push(text.into());
    }
    /// A result the model reads next. A call it wrote before cannot have used its numbers.
    pub fn stage(&mut self, text: &str) {
        self.staged.push(text.into());
    }
    pub fn next_message(&mut self) {
        self.results.unread.append(&mut self.staged);
        self.nudged.extend(self.current_nudges.drain());
    }
    fn given(&self, number: &Number) -> bool {
        [&self.words, &self.before, &self.results]
            .iter()
            .any(|known| known.all.contains(number))
    }
    /// The answer to the call of `calculate` with these arguments, for a request without a folder.
    pub fn answer(&mut self, args: &Value) -> Value {
        crate::args::validate("calculate", args, false)
            .and_then(|()| self.calculate(args["expression"].as_str().unwrap_or_default()))
            .unwrap_or_else(Error::value)
    }
    pub(crate) fn calculate(&mut self, s: &str) -> Result<Value> {
        let expr = s.trim();
        let (raw, numbers) = evaluate(expr).map_err(Error::invalid)?;
        self.words.read();
        self.before.read();
        self.results.read();
        // The same numbers in the same order with the same answer, however it was written.
        let key = format!("{raw} {numbers:?}");
        if numbers.iter().any(|n| !self.given(n)) && !self.nudged.contains(&key) {
            self.current_nudges.insert(key);
            return Err(Error::new(
                "blocked",
                "unsourced",
                "The numbers in this sum are missing from the request and tool results. Check the source. If the user gave them in words or a picture, repeat the same call.",
            ));
        }
        let value = grouped(&raw);
        self.stage(&value);
        Ok(json!({"ok":true,"text":format!("{expr} = {value}"),"answer":value}))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_and_bounded() {
        for (expression, expected) in [
            ("1/3", "0.3333333333"),
            ("0.1+0.2", "0.3"),
            ("10**5000/10**4999", "10"),
            ("2**100", "1.2676506e+30"),
            ("2^3^2", "512"),
            ("17 mod -5", "-3"),
            ("round(-2.5)", "-3"),
            ("-7//2", "-4"),
            ("sqrt(144)", "12"),
            ("10!", "3628800"),
            ("7 % -3", "-2"),
            ("200*(1+7.5%)", "215"),
            ("sin(pi)", "0"),
            ("log(10**400,10)", "400"),
        ] {
            assert_eq!(evaluate(expression).unwrap().0, expected, "{expression}");
        }
        for input in [
            "1 / 0",
            "sqrt(-1)",
            "tan(pi / 2)",
            "9**9**9",
            "1001!",
            "5!!",
            "1,000",
            "7%-3",
            "open(1)",
            "1e400",
            "2;3",
        ] {
            assert!(evaluate(input).is_err(), "{input}");
        }
    }
    /// The server works out the same.
    #[test]
    fn every_shared_sum_has_its_answer() {
        let cases = include_str!("../../../contracts/cases/sums.json");
        let cases: Vec<Value> = serde_json::from_str(cases).unwrap();
        let mut wrong = vec![];
        for case in cases {
            let expression = case["expression"].as_str().unwrap();
            let got = evaluate(expression.trim()).ok().map(|(answer, _)| answer);
            if json!(got) != case["answer"] {
                wrong.push(format!("{expression:.60}: {} not {got:?}", case["answer"]));
            }
        }
        assert!(wrong.is_empty(), "{}\n{}", wrong.len(), wrong.join("\n"));
    }
    #[test]
    fn every_shared_text_gives_its_numbers() {
        let cases = include_str!("../../../contracts/cases/numbers.json");
        let cases: Vec<Value> = serde_json::from_str(cases).unwrap();
        let mut wrong = vec![];
        for case in cases {
            let text = case["text"].as_str().unwrap();
            for (key, given) in [("gives", true), ("not", false)] {
                for number in case[key].as_array().unwrap() {
                    let mut sources = Sources::default();
                    sources.add(text);
                    let sum = format!("{} + 1", number.as_str().unwrap());
                    if sources.calculate(&sum).is_ok() != given {
                        wrong.push(format!("{text:.60?}: {key} {number}"));
                    }
                }
            }
        }
        assert!(wrong.is_empty(), "{}\n{}", wrong.len(), wrong.join("\n"));
    }
    #[test]
    fn a_source_or_one_nudge() {
        let mut s = Sources::default();
        s.add("12,345");
        assert!(s.calculate("12345+1").is_ok());
        assert!(s.calculate("98765 + 1").is_err());
        assert!(s.calculate("98765+1").is_err());
        s.next_message();
        // However it is written now, it is the same sum. Another one is not.
        assert_eq!(s.calculate("(98765+1)").unwrap()["answer"], "98,766");
        assert!(s.calculate("98764+2").is_err());
    }
}
