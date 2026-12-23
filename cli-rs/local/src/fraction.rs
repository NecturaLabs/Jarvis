//! Sums of exact fractions, however large. The library finds a common divisor one bit at a time, also of
//! a large number and a small one, which made a long sum of large fractions take many seconds.
use num_bigint::{BigInt, BigUint};
use num_rational::BigRational as Number;
use num_traits::{One, Signed, ToPrimitive, Zero};
use std::cmp::Ordering;

/// The largest number that divides both, after Lehmer: the first 60 bits of the two say what about 30 bits'
/// worth of steps of Euclid's come to, and those are then done at once.
fn divisor(x: &BigUint, y: &BigUint) -> BigUint {
    let (mut x, mut y) = if x < y {
        (y.clone(), x.clone())
    } else {
        (x.clone(), y.clone())
    };
    while !y.is_zero() {
        let below = x.bits().saturating_sub(60);
        let first = |n: &BigUint| (n >> below).to_i64().unwrap_or_default();
        let (mut p, mut q) = (first(&x), first(&y));
        // After these steps x is a * x - b * y and y is d * y - c * x, both the other way round when
        // the number of steps is odd.
        let (mut a, mut b, mut c, mut d) = (1_i64, 0_i64, 0_i64, 1_i64);
        let mut odd = false;
        while q != c {
            let times = (p + (a - 1)) / (q - c);
            let (next, left) = (b + times * d, p - times * q);
            if next > left {
                break; // the bits below could change the next step
            }
            (p, q) = (q, left);
            (a, b, c, d) = (d, c, next, a + times * c);
            odd = !odd;
        }
        if b == 0 {
            let left = &x % &y;
            (x, y) = (y, left);
            continue;
        }
        let of = |n: &BigUint, times: i64| n * times.unsigned_abs();
        (x, y) = if odd {
            (of(&y, a) - of(&x, b), of(&x, d) - of(&y, c))
        } else {
            (of(&x, a) - of(&y, b), of(&y, d) - of(&x, c))
        };
    }
    x
}

fn common(x: &BigInt, y: &BigInt) -> BigInt {
    divisor(x.magnitude(), y.magnitude()).into()
}

pub(crate) fn times(x: &Number, y: &Number) -> Number {
    let (one, other) = (common(x.numer(), y.denom()), common(y.numer(), x.denom()));
    Number::new_raw(
        x.numer() / &one * (y.numer() / &other),
        x.denom() / other * (y.denom() / one),
    )
}

/// `x / y`, which is not 0.
pub(crate) fn over(x: &Number, y: &Number) -> Number {
    let sign = y.numer().signum();
    times(x, &Number::new_raw(y.denom() * &sign, y.numer() * sign))
}

pub(crate) fn plus(x: &Number, y: &Number) -> Number {
    let shared = common(x.denom(), y.denom());
    let (of_x, of_y) = (x.denom() / &shared, y.denom() / &shared);
    let top = x.numer() * &of_y + y.numer() * &of_x;
    // Only what the two bottoms share can still divide the top.
    let by = common(&top, &shared);
    Number::new_raw(top / &by, of_x * (y.denom() / by))
}

pub(crate) fn minus(x: &Number, y: &Number) -> Number {
    plus(x, &-y)
}

/// `x` to the nearest whole number. Half goes away from 0, as on a calculator.
pub(crate) fn nearest(x: &Number) -> BigInt {
    let twice = x.denom() * 2;
    (x.numer().abs() * 2 + x.denom()) / twice * x.numer().signum()
}

/// Which of two is larger. The library's own way goes one call deeper for each step of a continued
/// fraction, which is too deep for large ones that are close. Its `==` does the same.
pub(crate) fn order(x: &Number, y: &Number) -> Ordering {
    (x.numer() * y.denom()).cmp(&(y.numer() * x.denom()))
}
pub(crate) fn same(x: &Number, y: &Number) -> bool {
    x.numer() == y.numer() && x.denom() == y.denom()
}

/// The square root, when it is a fraction too. `x` is not below 0.
pub(crate) fn exact_root(x: &Number) -> Option<Number> {
    let (top, bottom) = (x.numer().sqrt(), x.denom().sqrt());
    let is_exact = &top * &top == *x.numer() && &bottom * &bottom == *x.denom();
    is_exact.then(|| Number::new_raw(top, bottom))
}

/// The first `count` digits of `x`, which is above 0, and the power of ten of the first one. Exactly half
/// goes to the even digit.
pub(crate) fn digits(x: &Number, count: i32) -> (BigInt, i32) {
    let ten = |power: i32| BigInt::from(10).pow(power.unsigned_abs());
    let most = ten(count);
    let mut power = x.numer().to_string().len() as i32 - x.denom().to_string().len() as i32;
    loop {
        let shift = count - 1 - power;
        let (top, bottom) = if shift < 0 {
            (x.numer().clone(), x.denom() * ten(shift))
        } else {
            (x.numer() * ten(shift), x.denom().clone())
        };
        let mut read: BigInt = &top / &bottom;
        if read < ten(count - 1) {
            power -= 1; // the top began with a smaller digit
            continue;
        }
        let twice: BigInt = (top - &read * &bottom) * 2;
        let half = twice.cmp(&bottom);
        if half.is_gt() || half.is_eq() && read.bit(0) {
            read += 1;
        }
        if read == most {
            return (BigInt::one() * ten(count - 1), power + 1);
        }
        return (read, power);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Numbers that look made up, the same ones each time, of up to `words` times 32 bits.
    fn made(seed: &mut u64, words: u64) -> BigInt {
        let mut next = || {
            *seed = seed
                .wrapping_mul(6_364_136_223_846_793_005)
                .wrapping_add(1_442_695_040_888_963_407);
            (*seed >> 33) as u32
        };
        let count = u64::from(next()) % words + 1;
        let made = BigUint::new((0..count).map(|_| next()).collect());
        BigInt::from(made) * if next() % 2 == 0 { 1 } else { -1 }
    }

    /// The library's answers are right, and take long only when large.
    #[test]
    fn every_result_is_the_librarys() {
        let mut seed = 7;
        for round in 0..3000 {
            let words = [1, 2, 3, 9][round % 4];
            let mut one = || made(&mut seed, words);
            let (shared, top) = (one(), one());
            let bottoms =
                [one(), one()].map(|n| if n.is_zero() { BigInt::one() } else { n } * &shared);
            if shared.is_zero() {
                continue;
            }
            let (x, y) = (
                Number::new(top, bottoms[0].clone()),
                Number::new(one() * &shared, bottoms[1].clone()),
            );
            let mut all = vec![
                (plus(&x, &y), &x + &y),
                (minus(&x, &y), &x - &y),
                (minus(&x, &x), Number::zero()),
                (times(&x, &y), &x * &y),
                (Number::from_integer(nearest(&x)), x.round()),
            ];
            if !y.is_zero() {
                all.push((over(&x, &y), &x / &y));
            }
            for (at, (ours, theirs)) in all.iter().enumerate() {
                assert!(
                    same(ours, theirs),
                    "{at}: {x} and {y}: {ours}, not {theirs}"
                );
            }
            assert_eq!(
                exact_root(&times(&x, &x)).map(|root| same(&root, &x.abs())),
                Some(true)
            );
        }
    }

    #[test]
    fn digits_are_rounded_once() {
        let of = |top: i64, bottom: i64| {
            let (digits, power) = digits(&Number::new(top.into(), bottom.into()), 3);
            (digits.to_string(), power)
        };
        for (top, bottom, digits, power) in [
            (1, 3, "333", -1),
            (2, 3, "667", -1),
            (9995, 10, "1000", 0),
            (99951, 100, "100", 3),
            (1005, 1, "100", 3),
            (1015, 1, "102", 3),
            (100_501, 1, "101", 5),
            (1, 1000, "100", -3),
        ] {
            let digits = if digits == "1000" {
                ("100".to_owned(), 3)
            } else {
                (digits.to_owned(), power)
            };
            assert_eq!(of(top, bottom), digits, "{top}/{bottom}");
        }
    }
}
