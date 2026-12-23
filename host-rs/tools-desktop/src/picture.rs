//! Pictures as plain pixels: read from a PNG, laid on one another and written again.

use std::io::Cursor;

use png::{ColorType, Decoder, Encoder, Transformations};

/// Bytes of one pixel: red, green and blue.
const PIXEL: usize = 3;

/// Why a picture is not taken.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Bad {
    Large,
    Unreadable,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Picture {
    pub width: usize,
    pub height: usize,
    pub pixels: Vec<u8>,
}

impl Picture {
    pub fn filled(width: usize, height: usize, colour: [u8; PIXEL]) -> Self {
        Self {
            width,
            height,
            pixels: colour.repeat(width * height),
        }
    }

    /// Reads a PNG that `may_have` its width and height. What is see-through counts as if it were not.
    pub fn read(data: &[u8], may_have: impl Fn(u64, u64) -> bool) -> Result<Self, Bad> {
        let mut decoder = Decoder::new(Cursor::new(data));
        decoder.set_transformations(Transformations::EXPAND | Transformations::STRIP_16);
        let mut reader = decoder.read_info().map_err(|_| Bad::Unreadable)?;
        let (width, height) = reader.info().size();
        if !may_have(width.into(), height.into()) {
            return Err(Bad::Large);
        }
        let mut read = vec![0; reader.output_buffer_size().ok_or(Bad::Large)?];
        reader.next_frame(&mut read).map_err(|_| Bad::Unreadable)?;
        reader.finish().map_err(|_| Bad::Unreadable)?;
        let pixels = match reader.output_color_type().0 {
            ColorType::Rgb => read,
            ColorType::Rgba => read
                .as_chunks()
                .0
                .iter()
                .flat_map(|&[red, green, blue, _]| [red, green, blue])
                .collect(),
            ColorType::Grayscale => read.iter().flat_map(|&grey| [grey; PIXEL]).collect(),
            ColorType::GrayscaleAlpha => read
                .as_chunks()
                .0
                .iter()
                .flat_map(|&[grey, _]| [grey; PIXEL])
                .collect(),
            ColorType::Indexed => return Err(Bad::Unreadable), // expanded to colours already
        };
        Ok(Self {
            width: width as usize,
            height: height as usize,
            pixels,
        })
    }

    pub fn write(&self) -> Option<Vec<u8>> {
        let mut data = Vec::new();
        let (width, height) = (self.width.try_into().ok()?, self.height.try_into().ok()?);
        let mut encoder = Encoder::new(&mut data, width, height);
        encoder.set_color(ColorType::Rgb);
        let mut writer = encoder.write_header().ok()?;
        writer.write_image_data(&self.pixels).ok()?;
        writer.finish().ok()?;
        Some(data)
    }

    /// Lays another picture on this one with its corner at `x`, `y`. What lies beyond the edge is cut.
    pub fn lay(&mut self, other: &Self, x: i64, y: i64) {
        let (Some((left, from, wide)), Some((top, above, high))) = (
            overlap(x, other.width, self.width),
            overlap(y, other.height, self.height),
        ) else {
            return;
        };
        for row in 0..high {
            let at = ((top + row) * self.width + left) * PIXEL;
            let take = ((above + row) * other.width + from) * PIXEL;
            let size = wide * PIXEL;
            self.pixels[at..at + size].copy_from_slice(&other.pixels[take..take + size]);
        }
    }

    /// The same picture in another size, with the pixels that `resize` of Pillow 13 gives. It goes down
    /// before across when the height shrinks by more than twice what the width does, and the rounding
    /// between the two shows.
    pub fn resized(self, width: usize, height: usize) -> Self {
        let less = |before: usize, after: usize| before.cast_signed() - after.cast_signed();
        let shorter = less(self.height, height);
        let across = |picture: Self| {
            if width == picture.width {
                picture
            } else {
                picture.scaled(width, Way::Across)
            }
        };
        let down = |picture: Self| {
            if height == picture.height {
                picture
            } else {
                picture.scaled(height, Way::Down)
            }
        };
        if shorter > 0 && shorter > less(self.width, width) * 2 {
            across(down(self))
        } else {
            down(across(self))
        }
    }

    fn scaled(&self, size: usize, way: Way) -> Self {
        let (lines, before, step) = match way {
            Way::Across => (self.height, self.width, PIXEL),
            Way::Down => (self.width, self.height, self.width * PIXEL),
        };
        let (width, height, new_step) = match way {
            Way::Across => (size, self.height, PIXEL),
            Way::Down => (self.width, size, self.width * PIXEL),
        };
        let line_start = |line: usize, width: usize| match way {
            Way::Across => line * width * PIXEL,
            Way::Down => line * PIXEL,
        };
        let shares = shares(before, size);
        let mut pixels = vec![0; width * height * PIXEL];
        for line in 0..lines {
            let (from, to) = (line_start(line, self.width), line_start(line, width));
            for (at, share) in shares.iter().enumerate() {
                for colour in 0..PIXEL {
                    let start = from + share.first * step + colour;
                    let mut sum = 1 << (PRECISION - 1); // so that it is rounded
                    for (weight, place) in share.weights.iter().zip(0..) {
                        sum += i32::from(self.pixels[start + place * step]) * weight;
                    }
                    let value = (sum >> PRECISION).clamp(0, 255);
                    pixels[to + at * new_step + colour] = u8::try_from(value).unwrap_or(u8::MAX);
                }
            }
        }
        Self {
            width,
            height,
            pixels,
        }
    }
}

#[derive(Clone, Copy)]
enum Way {
    Across,
    Down,
}

/// Where a line of `size` that begins at `at` lies on one of `room`: its start there, how much of it is
/// cut before that, and how long it is.
fn overlap(at: i64, size: usize, room: usize) -> Option<(usize, usize, usize)> {
    let cut = usize::try_from(at.min(0).unsigned_abs()).ok()?;
    let start = usize::try_from(at.max(0)).ok()?;
    let left = size.checked_sub(cut)?.min(room.checked_sub(start)?);
    (left > 0).then_some((start, cut, left))
}

/// Bits behind the point of a weight, as in Pillow's `Resample.c`.
const PRECISION: u32 = 32 - 8 - 2;

/// Which pixels of the old line make one of the new, and how much each counts.
struct Share {
    first: usize,
    weights: Vec<i32>,
}

/// Pillow's `precompute_coeffs` for its bicubic filter.
#[expect(
    clippy::cast_possible_truncation,
    clippy::cast_precision_loss,
    clippy::cast_sign_loss,
    reason = "sizes of pictures, far below what these types hold"
)]
fn shares(before: usize, after: usize) -> Vec<Share> {
    let scale = before as f64 / after as f64;
    let wide = scale.max(1.0);
    let support = 2.0 * wide;
    let share = |at: usize| {
        let center = (at as f64 + 0.5) * scale;
        let first = (center - support + 0.5).max(0.0) as usize;
        let end = ((center + support + 0.5) as usize).min(before);
        let weight = |place: usize| bicubic((place as f64 - center + 0.5) * (1.0 / wide));
        let weights: Vec<f64> = (first..end).map(weight).collect();
        let whole: f64 = weights.iter().sum();
        let fixed = |weight: &f64| {
            let share = if whole == 0.0 {
                *weight
            } else {
                weight / whole
            };
            let share = share * f64::from(1 << PRECISION);
            (share + if share < 0.0 { -0.5 } else { 0.5 }) as i32
        };
        Share {
            first,
            weights: weights.iter().map(fixed).collect(),
        }
    };
    (0..after).map(share).collect()
}

fn bicubic(x: f64) -> f64 {
    const A: f64 = -0.5;
    let x = x.abs();
    if x < 1.0 {
        ((A + 2.0) * x - (A + 3.0)) * x * x + 1.0
    } else if x < 2.0 {
        (((x - 5.0) * x + 8.0) * x - 4.0) * A
    } else {
        0.0
    }
}
