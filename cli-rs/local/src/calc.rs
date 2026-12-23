//! A bounded arithmetic grammar, as the server reads it (`jarvis/calc.py`). What is written stays an exact
//! fraction, and so does what is made of it, until a function such as a square root gives a float.
use crate::fraction::{digits, exact_root, minus, nearest, order, over, plus, same, times};
use crate::{Error, Result};
use jarvis_contracts::{CALCULATOR, Json};
use num_bigint::BigInt;
use num_rational::BigRational as Number;
use num_traits::{One, Signed, ToPrimitive, Zero};
use regex::Regex;
use serde_json::{Value, json};
use std::{cmp::Ordering, collections::HashSet, sync::LazyLock};
use unicode_normalization::UnicodeNormalization as _;

type Math<T> = std::result::Result<T, Unworked>;
const MOST: Json = CALCULATOR.at("most");
const MAX_CHARS: usize = MOST.at("characters").whole();
const MAX_NODES: usize = MOST.at("nodes").whole();
const MAX_DEPTH: usize = MOST.at("brackets").whole();
const MAX_BITS: u64 = MOST.at("bits").whole() as u64;
const MAX_POWER: i32 = MOST.at("exponent").code();
const MAX_FACTORIAL: u32 = MOST.at("factorial").whole() as u32;
const MAX_PLACES: i32 = MOST.at("places").code();
const SAID: Json = CALCULATOR.at("said");
const LARGE: &str = SAID.at("large").words();
const LARGE_NUMBER: &str = SAID.at("large_number").words();
const TOO_SMALL: &str = SAID.at("small").words();
const NEAR_ONE: &str = SAID.at("base").words();
const DOMAIN: &str = SAID.at("not_real").words();
const ZERO: &str = SAID.at("zero").words();
const SYNTAX: &str = SAID.at("unread").words();
const COMMA: &str = SAID.at("comma").words();
const DEEP: &str = SAID.at("brackets").words();
/// How strongly a sign holds: more than a product, less than a power.
const SIGN: u8 = 5;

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

/// Why a sum was not worked out. The server's calculator says the same (`jarvis/calc.py`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Unworked {
    pub why: String,
    /// It cannot be read, so writing it in another way can help.
    pub unreadable: bool,
}

impl Unworked {
    fn sentence(&self) -> String {
        let mut rest = self.why.chars();
        let first = rest.next().map(|c| c.to_ascii_uppercase());
        first.into_iter().chain(rest).chain(['.']).collect()
    }
}

fn refused<T>(why: impl Into<String>) -> Math<T> {
    Err(Unworked {
        why: why.into(),
        unreadable: false,
    })
}
fn unreadable<T>(why: impl Into<String>) -> Math<T> {
    Err(Unworked {
        why: why.into(),
        unreadable: true,
    })
}

/// What is said of a limit, and of a name in the sum.
fn most(key: &str, limit: impl ToString) -> String {
    SAID.at(key).words().replace("{most}", &limit.to_string())
}
fn named(key: &str, name: &str) -> String {
    let said = SAID.at(key).words();
    said.replace("{name}", &format!("'{name}'"))
}

/// A value on the way to the answer. It is exact until a function gives one that cannot be.
#[derive(Debug, Clone)]
enum Amount {
    Exact(Number),
    Float(f64),
}
use Amount::{Exact, Float};

impl Amount {
    fn checked(self) -> Math<Self> {
        match &self {
            Exact(x) if size(x) > MAX_BITS => refused(LARGE),
            Float(x) if x.is_nan() => refused(DOMAIN),
            Float(x) if x.is_infinite() => refused(LARGE),
            _ => Ok(self),
        }
    }
    fn exact(&self) -> Number {
        match self {
            Exact(x) => x.clone(),
            // None but a finite one is kept.
            Float(x) => Number::from_float(*x).unwrap_or_else(Number::zero),
        }
    }
    fn float(&self) -> Math<f64> {
        match self {
            Exact(x) => match x.to_f64().filter(|x| x.is_finite()) {
                Some(x) => Ok(x),
                None => refused(LARGE),
            },
            Float(x) => Ok(*x),
        }
    }
    fn whole(&self, what: &str) -> Math<BigInt> {
        let x = self.exact();
        if x.is_integer() {
            Ok(x.to_integer())
        } else {
            refused(const { SAID.at("whole").words() }.replace("{what}", what))
        }
    }
    fn is_zero(&self) -> bool {
        self.exact().is_zero()
    }
    fn is_negative(&self) -> bool {
        self.exact().is_negative()
    }
}

fn literal(token: &str) -> Math<(Number, usize)> {
    let s = token.to_ascii_lowercase().replace('_', "");
    let read = |raw: &str, radix| match BigInt::parse_bytes(raw.as_bytes(), radix) {
        Some(n) => Ok(n),
        None => unreadable(SYNTAX),
    };
    for (prefix, radix) in [("0x", 16), ("0b", 2), ("0o", 8)] {
        if let Some(raw) = s.strip_prefix(prefix) {
            let n = read(raw, radix)?;
            let digits = n.to_string().trim_matches('0').len();
            return Ok((Number::from_integer(n), digits));
        }
    }
    let (mantissa, exp) = if let Some((base, power)) = s.split_once('e') {
        let exponent = power.parse::<i32>().unwrap_or(i32::MAX);
        if exponent.unsigned_abs() > MAX_POWER as u32
            || s.parse::<f64>().is_ok_and(|n| n.is_infinite())
        {
            return refused(LARGE_NUMBER);
        }
        (base, exponent)
    } else {
        (s.as_str(), 0)
    };
    let (whole, frac) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    let raw = format!("{whole}{frac}");
    let n = read(&raw, 10)?;
    // 0_1 is no number, 0_1.5 is one and a half.
    if mantissa == s && !s.contains('.') && s.starts_with('0') && !n.is_zero() {
        return unreadable(SYNTAX);
    }
    let x = times(
        &Number::from_integer(n),
        &integer(10).pow(exp - frac.len() as i32),
    );
    Ok((x, raw.trim_matches('0').len()))
}

/// The natural logarithm of a whole number above 0, also of one that is no float.
fn ln_whole(n: &BigInt) -> f64 {
    if let Some(x) = n.to_f64().filter(|x| x.is_finite()) {
        return x.ln();
    }
    let bits = n.bits();
    let mantissa = (n >> (bits - 64)).to_f64().unwrap_or_default() / 2f64.powi(64);
    mantissa.ln() + 2f64.ln() * bits as f64
}

/// The natural logarithm of a number above 0. Near 1 the difference of two would lose it.
fn ln(x: &Number) -> Math<f64> {
    if x.numer() * 2 > *x.denom() && *x.numer() < x.denom() * 2 {
        return Ok(Exact(minus(x, &integer(1))).float()?.ln_1p());
    }
    Ok(ln_whole(x.numer()) - ln_whole(x.denom()))
}

/// The logarithm when it is a whole number: that of 1000 to 10 is 3.
fn exact_log(x: &Number, base: &Number) -> Math<Option<Number>> {
    let guess = (ln(x)? / ln(base)?).round_ties_even();
    if !guess.is_finite() {
        return refused(LARGE);
    }
    if guess.abs() > f64::from(MAX_POWER) || size(base) * guess.abs() as u64 > MAX_BITS {
        return Ok(None);
    }
    let guess = guess as i32;
    Ok(same(&base.pow(guess), x).then(|| integer(guess)))
}

/// `base` is None for the natural logarithm. A fraction does not become a float first: it can be too
/// large or too small for one, or too close to 1.
fn logarithm(x: &Amount, base: Option<&Amount>) -> Math<Amount> {
    let positive = |x: &Amount| !x.is_negative() && !x.is_zero();
    if !positive(x) || base.is_some_and(|base| !positive(base) || base.exact().is_one()) {
        return refused(const { SAID.at("log").words() });
    }
    let natural = |x: &Amount| match x {
        Exact(x) => ln(x),
        Float(x) => Ok(x.ln()),
    };
    let Some(base) = base else {
        return Ok(Float(natural(x)?));
    };
    let below = natural(base)?;
    if below == 0.0 {
        return refused(NEAR_ONE);
    }
    if let (Exact(x), Exact(base)) = (x, base)
        && let Some(whole) = exact_log(x, base)?
    {
        return Ok(Exact(whole));
    }
    Ok(Float(natural(x)? / below))
}

fn power(x: &Amount, y: &Amount) -> Math<Amount> {
    if let (Exact(x), Exact(y)) = (x, y)
        && y.is_integer()
    {
        let p = y.to_integer().to_i32().unwrap_or(i32::MAX);
        if p.unsigned_abs() > MAX_POWER as u32 || u64::from(p.unsigned_abs()) * size(x) > MAX_BITS {
            return refused(LARGE);
        }
        if x.is_zero() && p < 0 {
            return refused(ZERO);
        }
        return Ok(Exact(x.pow(p)));
    }
    if x.is_negative() && y.float()?.fract() != 0.0 {
        return refused(const { SAID.at("power").words() });
    }
    let (x, y) = (x.float()?, y.float()?);
    if x == 0.0 && y < 0.0 {
        return refused(DOMAIN);
    }
    Ok(Float(x.powf(y)))
}

/// How few and how many numbers a function takes, None when there is no such function.
fn takes(name: &str) -> Option<(usize, usize)> {
    Some(match name {
        "min" | "max" => (1, 20),
        "round" | "log" => (1, 2),
        "abs" | "floor" | "ceil" | "sqrt" | "ln" | "log2" | "log10" | "exp" | "sin" | "cos"
        | "tan" | "radians" | "degrees" | "factorial" => (1, 1),
        _ => return None,
    })
}

/// `y`, or the whole number that only rounding keeps it from. The sine of pi is 0.
fn snapped(y: f64, x: f64) -> Amount {
    let ulp = x.abs().next_up() - x.abs();
    if (y - y.round_ties_even()).abs() <= (ulp * 4.0).min(1e-9) {
        Exact(Number::from_float(y.round_ties_even()).unwrap_or_else(Number::zero))
    } else {
        Float(y)
    }
}

fn factorial(x: &Amount) -> Math<Amount> {
    let n = x.whole("a factorial")?;
    if n.is_negative() {
        return refused(const { SAID.at("factorial").words() });
    }
    match n.to_u32().filter(|n| *n <= MAX_FACTORIAL) {
        Some(n) => Ok(Exact(Number::from_integer(
            (1..=n).map(BigInt::from).product(),
        ))),
        None => refused(most("large_factorial", MAX_FACTORIAL)),
    }
}

fn rounded(x: &Amount, places: Option<&Amount>) -> Math<Amount> {
    let places = places.map_or(Ok(BigInt::zero()), |places| places.whole("rounding"))?;
    let Some(places) = places.to_i32().filter(|n| (0..=MAX_PLACES).contains(n)) else {
        return refused(most("places", MAX_PLACES));
    };
    let scale = integer(10).pow(places);
    let whole = nearest(&times(&x.exact(), &scale));
    Ok(Exact(over(&Number::from_integer(whole), &scale)))
}

fn root(x: &Amount) -> Math<Amount> {
    if x.is_negative() {
        return refused(const { SAID.at("root").words() });
    }
    if let Exact(x) = x
        && let Some(root) = exact_root(x)
    {
        return Ok(Exact(root));
    }
    Ok(Float(x.float()?.sqrt()))
}

/// What the function called `name`, which there is, makes of `args`.
fn applied(name: &str, args: &[Amount]) -> Math<Amount> {
    let x = &args[0];
    let float = |function: fn(f64) -> f64| Ok(Float(function(x.float()?)));
    let whole = |function: fn(&Number) -> Number| Ok(Exact(function(&x.exact())));
    let ten = Exact(integer(10));
    match name {
        "abs" if x.is_negative() => Ok(negative(x.clone())),
        "abs" => Ok(x.clone()),
        // The first of those that are the same.
        "min" | "max" => {
            let better = if name == "min" {
                Ordering::Less
            } else {
                Ordering::Greater
            };
            let best = args[1..].iter().fold(x, |best, one| {
                let is_better = order(&one.exact(), &best.exact()) == better;
                if is_better { one } else { best }
            });
            Ok(best.clone())
        }
        "floor" => whole(Number::floor),
        "ceil" => whole(Number::ceil),
        "round" => rounded(x, args.get(1)),
        "factorial" => factorial(x),
        "sqrt" => root(x),
        "log" | "log10" => logarithm(x, Some(args.get(1).unwrap_or(&ten))),
        "log2" => logarithm(x, Some(&Exact(integer(2)))),
        "ln" => logarithm(x, None),
        "exp" => float(f64::exp),
        "radians" => float(f64::to_radians),
        "degrees" => float(f64::to_degrees),
        _ => {
            let x = x.float()?;
            if name == "sin" {
                return Ok(snapped(x.sin(), x));
            }
            let cos = snapped(x.cos(), x);
            if name == "cos" {
                Ok(cos)
            } else if cos.is_zero() {
                refused(const { SAID.at("undefined").words() })
            } else {
                Ok(snapped(x.tan(), x))
            }
        }
    }
}

fn negative(x: Amount) -> Amount {
    match x {
        Exact(x) => Exact(-x),
        Float(x) => Float(-x),
    }
}

/// The whole times `y` goes into `x`, rounded down, and what is left, with the sign of `y`.
fn float_parts(x: f64, y: f64) -> (f64, f64) {
    let mut left = x % y;
    let mut times = (x - left) / y;
    if left != 0.0 && (y < 0.0) != (left < 0.0) {
        left += y;
        times -= 1.0;
    }
    let whole = times.floor();
    (
        if times - whole > 0.5 {
            whole + 1.0
        } else {
            whole
        },
        left,
    )
}

/// The whole times `y` goes into `x`, rounded down.
fn whole_times(x: &Number, y: &Number) -> Number {
    let (top, bottom) = (x.numer() * y.denom(), x.denom() * y.numer());
    let mut whole = &top / &bottom;
    if top.is_negative() != bottom.is_negative() && &whole * bottom != top {
        whole -= 1;
    }
    Number::from_integer(whole)
}

#[derive(Debug, Clone, Copy)]
enum Op {
    Power,
    Times,
    Over,
    WholeOver,
    Left,
    Plus,
    Minus,
}

fn joined(op: Op, x: &Amount, y: &Amount) -> Math<Amount> {
    if matches!(op, Op::Over | Op::WholeOver | Op::Left) && y.is_zero() {
        return refused(ZERO);
    }
    let (Exact(a), Exact(b)) = (x, y) else {
        if matches!(op, Op::Power) {
            return power(x, y);
        }
        let (x, y) = (x.float()?, y.float()?);
        if matches!(op, Op::Over | Op::WholeOver | Op::Left) && y == 0.0 {
            return refused(TOO_SMALL);
        }
        return Ok(Float(match op {
            Op::Power => x.powf(y),
            Op::Times => x * y,
            Op::Over => x / y,
            Op::WholeOver => float_parts(x, y).0,
            Op::Left => float_parts(x, y).1,
            Op::Plus => x + y,
            Op::Minus => x - y,
        }));
    };
    Ok(Exact(match op {
        Op::Power => return power(x, y),
        Op::Times => times(a, b),
        Op::Over => over(a, b),
        Op::WholeOver => whole_times(a, b),
        Op::Left => minus(a, &times(b, &whole_times(a, b))),
        Op::Plus => plus(a, b),
        Op::Minus => minus(a, b),
    }))
}

/// A sum as it is written.
#[derive(Debug)]
enum Sum {
    Number(Number),
    TooLarge,
    Name(String),
    Negative(Box<Sum>),
    Joined(Op, Box<[Sum; 2]>),
    Call(String, Vec<Sum>),
}

impl Sum {
    fn value(&self) -> Math<Amount> {
        match self {
            Self::Number(x) => Exact(x.clone()).checked(),
            Self::TooLarge => refused(LARGE_NUMBER),
            Self::Name(name) => Ok(Float(match &**name {
                "pi" => std::f64::consts::PI,
                "tau" => std::f64::consts::TAU,
                "e" => std::f64::consts::E,
                _ => return refused(named("name", name)),
            })),
            Self::Negative(x) => Ok(negative(x.value()?)),
            Self::Joined(op, of) => joined(*op, &of[0].value()?, &of[1].value()?)?.checked(),
            Self::Call(name, args) => {
                let Some((fewest, most)) = takes(name) else {
                    return refused(named("no_function", name));
                };
                if !(fewest..=most).contains(&args.len()) {
                    return refused(
                        const { SAID.at("takes").words() }
                            .replace("{name}", name)
                            .replace("{fewest}", &fewest.to_string())
                            .replace("{most}", &most.to_string()),
                    );
                }
                let args: Vec<_> = args.iter().map(Self::value).collect::<Math<_>>()?;
                applied(name, &args)?.checked()
            }
        }
    }
}

/// Whether a text begins with the word `mod`, which 5 mode does not have.
fn is_mod(text: &str) -> bool {
    text.strip_prefix("mod")
        .is_some_and(|after| !after.starts_with(|c: char| c.is_alphanumeric() || c == '_'))
}

struct Parser<'a> {
    rest: &'a str,
    /// What the sum is made of, counted as the server counts it.
    nodes: usize,
    /// The brackets around this place, and the most of them so far. A percentage and a factorial
    /// have one of their own.
    depth: usize,
    deepest: usize,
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

    fn open(&mut self) -> Math<()> {
        self.depth += 1;
        self.deepest = self.deepest.max(self.depth);
        if self.depth > MAX_DEPTH {
            unreadable(DEEP)
        } else {
            Ok(())
        }
    }

    fn close(&mut self) -> Math<()> {
        self.depth -= 1;
        if self.consume(")") {
            Ok(())
        } else if self.rest.trim_start().starts_with(',') {
            unreadable(COMMA)
        } else {
            unreadable(SYNTAX)
        }
    }

    fn number(&mut self, token: &str) -> Math<Sum> {
        if token.starts_with('0') && token[1..].starts_with(|c: char| c.is_ascii_digit()) {
            return unreadable(COMMA);
        }
        let number = match literal(token) {
            Ok((x, digits)) => {
                if digits >= 3 {
                    self.operands.push(x.clone());
                }
                Sum::Number(x)
            }
            Err(no) if no.unreadable => return Err(no),
            // Said only once all of the sum is read.
            Err(_) => Sum::TooLarge,
        };
        self.nodes += 1;
        self.rest = &self.rest[token.len()..];
        let adjacent = self.rest.starts_with('%');
        let Some(next) = self.rest.trim_start().strip_prefix('%') else {
            return Ok(number);
        };
        let operand =
            |s: &str| s.starts_with(|c: char| c.is_alphanumeric() || matches!(c, '(' | '.' | '_'));
        if adjacent && next.strip_prefix('-').is_some_and(operand) {
            return refused(const { SAID.at("minus").words() });
        }
        let after = next.trim_start();
        // 5% mod 3 is what is left of a percentage.
        if operand(after) && !is_mod(after) || !adjacent && after.starts_with(['+', '-']) {
            return Ok(number);
        }
        self.rest = next;
        self.nodes += 3;
        self.deepest = self.deepest.max(self.depth + 1);
        let hundred = Sum::Number(integer(100));
        Ok(Sum::Joined(Op::Over, Box::new([number, hundred])))
    }

    fn atom(&mut self) -> Math<Sum> {
        self.rest = self.rest.trim_start();
        if self.consume("(") {
            self.open()?;
            let inner = self.sum(0)?;
            self.close()?;
            return Ok(inner);
        }
        if self.rest.starts_with('!') {
            return refused(const { SAID.at("mark").words() });
        }
        if let Some(token) = TOKEN.find(self.rest) {
            return self.number(token.as_str());
        }
        let end = self
            .rest
            .find(|c: char| !c.is_alphanumeric() && c != '_')
            .unwrap_or(self.rest.len());
        // Names that look the same are the same, as in Python.
        let name: String = self.rest[..end].nfkc().collect();
        if !name.starts_with(|c: char| c.is_alphabetic() || c == '_') || name == "mod" {
            return unreadable(SYNTAX);
        }
        self.rest = &self.rest[end..];
        self.nodes += 2;
        if !self.consume("(") {
            return Ok(Sum::Name(name));
        }
        self.open()?;
        self.nodes += 1;
        let mut args = vec![];
        while !self.rest.trim_start().starts_with(')') {
            args.push(self.sum(0)?);
            if !self.consume(",") {
                break;
            }
        }
        self.close()?;
        Ok(Sum::Call(name, args))
    }

    fn sum(&mut self, min: u8) -> Math<Sum> {
        let mut signs = vec![];
        while let Some(sign) = ["-", "+"].into_iter().find(|sign| self.consume(sign)) {
            signs.push(sign);
            self.nodes += 2;
        }
        // A sign holds what follows it up to a product.
        let mut x = if signs.is_empty() {
            self.operand()?
        } else {
            self.sum(SIGN)?
        };
        if signs.iter().filter(|sign| **sign == "-").count() % 2 == 1 {
            x = Sum::Negative(Box::new(x));
        }
        loop {
            self.rest = self.rest.trim_start();
            let Some((sign, op, prec)) = [
                ("**", Op::Power, 6),
                ("//", Op::WholeOver, 3),
                ("mod", Op::Left, 3),
                ("*", Op::Times, 3),
                ("/", Op::Over, 3),
                ("%", Op::Left, 3),
                ("+", Op::Plus, 1),
                ("-", Op::Minus, 1),
            ]
            .into_iter()
            .find(|(sign, ..)| self.rest.starts_with(sign)) else {
                break;
            };
            let next = &self.rest[sign.len()..];
            if prec < min {
                break;
            }
            if sign == "mod" && !is_mod(self.rest) {
                return unreadable(SYNTAX);
            }
            self.rest = next;
            self.nodes += 2;
            let y = self.sum(if prec == 6 { SIGN } else { prec + 1 })?;
            x = Sum::Joined(op, Box::new([x, y]));
        }
        Ok(x)
    }

    /// A number, a name, a call or a sum in brackets, with the ! after it.
    fn operand(&mut self) -> Math<Sum> {
        let before = std::mem::replace(&mut self.deepest, self.depth);
        let mut x = self.atom()?;
        if self.consume("!") {
            if self.rest.trim_start().starts_with('!') {
                return refused(const { SAID.at("double").words() });
            }
            self.nodes += 3;
            self.deepest += 1;
            x = Sum::Call("factorial".into(), vec![x]);
        }
        self.deepest = self.deepest.max(before);
        Ok(x)
    }
}

/// Whether a number begins with a zero, as the end of 1 000 does.
fn leading_zero(text: &str) -> bool {
    let mut before = ' ';
    text.char_indices().any(|(at, c)| {
        let begins = !before.is_alphanumeric() && !matches!(before, '_' | '.');
        before = c;
        begins && c == '0' && text[at + 1..].starts_with(|c: char| c.is_ascii_digit())
    })
}

/// The sum as it is written, and the numbers in it that need a source.
fn read(expression: &str) -> Math<(Sum, Vec<Number>)> {
    parsed(expression).map_err(|no| {
        if no.why == SYNTAX && leading_zero(expression) {
            Unworked {
                why: COMMA.into(),
                ..no
            }
        } else {
            no
        }
    })
}

fn parsed(expression: &str) -> Math<(Sum, Vec<Number>)> {
    if expression.chars().count() > MAX_CHARS {
        return unreadable(most("characters", MAX_CHARS));
    }
    let input = expression
        .replace(['×', '·'], "*")
        .replace('÷', "/")
        .replace(['−', '–'], "-")
        .replace('^', "**");
    if input.trim().is_empty() {
        return unreadable(const { SAID.at("empty").words() });
    }
    let mut parser = Parser {
        rest: &input,
        nodes: 1,
        depth: 0,
        deepest: 0,
        operands: vec![],
    };
    let sum = parser.sum(0)?;
    let rest = parser.rest.trim();
    if rest.starts_with(',') {
        return unreadable(COMMA);
    }
    if !rest.is_empty() {
        return unreadable(SYNTAX);
    }
    if parser.deepest > MAX_DEPTH {
        return unreadable(DEEP);
    }
    if parser.nodes > MAX_NODES {
        return unreadable(const { SAID.at("long").words() });
    }
    Ok((sum, parser.operands))
}

fn evaluate(expression: &str) -> Math<(String, Vec<Number>)> {
    let (sum, numbers) = read(expression)?;
    Ok((written(&sum.value()?), numbers))
}

/// The answer to a sum, without marks between its thousands.
pub fn work_out(expression: &str) -> Math<String> {
    Ok(evaluate(expression.trim())?.0)
}

fn written(x: &Amount) -> String {
    match x {
        // The digits that tell it from every other float, not all it has.
        Float(x) if x.fract() != 0.0 || x.abs() >= 1e20 => {
            let digits = literal(&format!("{:e}", x.abs()))
                .map_or_else(|_| Float(x.abs()).exact(), |(read, _)| read);
            shown(if *x < 0.0 { -digits } else { digits })
        }
        x => shown(x.exact()),
    }
}

fn shown(x: Number) -> String {
    if x.is_integer() && x.numer().abs() < BigInt::from(10).pow(20) {
        return x.to_integer().to_string();
    }
    let (first, exponent) = digits(&x.abs(), 10);
    let mut digits = first.to_string();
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
    /// What tells a sum from others, when a number in it is one that nobody gave the model. One that
    /// cannot be read has no such numbers.
    pub fn unsourced(&mut self, expression: &str) -> Option<String> {
        let (sum, numbers) = read(expression.trim()).ok()?;
        if numbers.is_empty() {
            return None;
        }
        self.read();
        let is_given = numbers.iter().all(|number| self.given(number));
        (!is_given).then(|| format!("{sum:?}"))
    }
    fn read(&mut self) {
        self.words.read();
        self.before.read();
        self.results.read();
    }
    /// The answer to the call of `calculate` with these arguments, for a request without a folder.
    pub fn answer(&mut self, args: &Value) -> Value {
        crate::args::validate("calculate", args, false)
            .and_then(|()| self.calculate(args["expression"].as_str().unwrap_or_default()))
            .unwrap_or_else(Error::value)
    }
    pub(crate) fn calculate(&mut self, s: &str) -> Result<Value> {
        let expr = s.trim();
        let (raw, numbers) = evaluate(expr).map_err(|no| Error::invalid(&no.sentence()))?;
        self.read();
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
    /// The words why one is not worked out are part of each case.
    #[test]
    fn every_shared_sum_has_its_answer() {
        let cases = include_str!("../../../contracts/cases/sums.json");
        let cases: Vec<Value> = serde_json::from_str(cases).unwrap();
        let mut wrong = vec![];
        for mut case in cases {
            let expression = case["expression"].take();
            let expression = expression.as_str().unwrap();
            let got = match work_out(expression.trim()) {
                Ok(answer) => json!({"expression": null, "answer": answer}),
                Err(Unworked { why, unreadable }) => {
                    json!({"expression": null, "answer": null, "why": why, "unreadable": unreadable})
                }
            };
            if got != case {
                wrong.push(format!("{expression:.60}: {case} not {got}"));
            }
        }
        assert!(wrong.is_empty(), "{}\n{}", wrong.len(), wrong.join("\n"));
    }
    /// However large its numbers are: another program's work may be in this process.
    #[test]
    fn a_sum_needs_little_of_the_stack() {
        for sum in [
            "max(2**9999/3**9999, 2**9999/(3**9999+1))",
            "min(3**9999/7**9999, 3**9999/7**9999 + 1/7**9999/3**9000)",
            "log(3**9000/7**9000 + 1/7**9999/3**9000, 3/7)",
        ] {
            let small = std::thread::Builder::new().stack_size(192 * 1024);
            let answer = small.spawn(move || work_out(sum)).unwrap().join();
            assert!(answer.unwrap().is_ok(), "{sum}");
        }
        // A thread has 1 MiB at least. These are too deep or too long, which is seen while reading.
        for (before, after) in [("(", ")"), ("-(", ")"), ("1^", "")] {
            let sum = format!("{}1{}", before.repeat(149), after.repeat(149));
            let sum: String = sum.chars().take(MAX_CHARS).collect();
            let small = std::thread::Builder::new().stack_size(512 * 1024);
            let answer = small.spawn(move || work_out(&sum)).unwrap().join();
            assert!(answer.unwrap().unwrap_err().unreadable, "{before}");
        }
    }
    #[test]
    fn the_longest_sums_take_little_time() {
        let large = "9**9999/7**9999";
        let began = std::time::Instant::now();
        for sum in [
            format!("({large}+.123456789){}", "*.7".repeat(48)),
            format!("{large}{}", "/3".repeat(60)),
            format!("{large}{}", "+.1".repeat(60)),
            ["1/7**9999", "1/9**9999", "1/5**9999"].join("+"),
            format!("max({})", [large; 18].join(",")),
            format!("991**9990{}", "%1.01**9999".repeat(26)),
        ] {
            assert!(work_out(&sum).is_ok(), "{sum}");
        }
        let took = began.elapsed();
        assert!(took.as_secs() < 10, "{took:?}");
    }
    #[test]
    fn a_refusal_says_why_and_whether_to_write_it_again() {
        for (sum, why, unreadable) in [
            ("pi / 1e-400", TOO_SMALL, false),
            ("e mod 1e-400", TOO_SMALL, false),
            ("log(5, 1 + 1/10**400)", NEAR_ONE, false),
            ("1 / 0", ZERO, false),
            ("max(1,000.5)", COMMA, true),
            ("2 +", SYNTAX, true),
            ("1 000 * 2", COMMA, true),
            ("1,234 * 2", COMMA, true),
            ("mod 3", SYNTAX, true),
            ("mod - 3", SYNTAX, true),
            ("((((((((((((((((((((((((((((((((1", DEEP, true),
        ] {
            let why = why.to_owned();
            assert_eq!(work_out(sum), Err(Unworked { why, unreadable }), "{sum}");
        }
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
    #[test]
    fn a_sum_that_somebody_made_up_is_known_by_what_it_is() {
        let mut s = Sources::default();
        s.add("12,345 and 250");
        for given in ["12345 * 250", "2 + 2", "100 / 0", "98765 +", "98765 7", ""] {
            assert_eq!(s.unsourced(given), None, "{given}");
        }
        let sum = s.unsourced("98765 + 1").unwrap();
        assert_eq!(s.unsourced(" (98765+1) "), Some(sum.clone()));
        assert_ne!(s.unsourced("1 + 98765"), Some(sum));
        // It has no answer, and its number is made up all the same.
        assert!(s.unsourced("98765 / 0").is_some());
        s.found("98765");
        assert_eq!(s.unsourced("98765 + 1"), None);
    }
}
