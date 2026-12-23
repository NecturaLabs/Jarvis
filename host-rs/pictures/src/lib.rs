//! Pictures people send: read, checked, shrunk and written anew, as `jarvis/pictures.py` does it.
//!
//! The bytes are someone else's, so only the decoders of a few common formats see them, and the
//! number of pixels is looked at before any of them is decoded. What is kept is a new PNG, or a JPEG
//! for a photo that stays large, with nothing in it but the pixels: no place, no device, no comment.

use std::{
    io::{self, Cursor, Write},
    panic::catch_unwind,
    sync::LazyLock,
};

use image::{
    DynamicImage, ImageDecoder, ImageFormat, ImageResult, Limits, RgbImage, RgbaImage,
    codecs::{
        bmp::BmpDecoder,
        gif::GifDecoder,
        jpeg::{JpegDecoder, JpegEncoder},
        png::{CompressionType, FilterType, PngDecoder, PngEncoder},
        webp::WebPDecoder,
    },
    imageops::{self, FilterType::Lanczos3},
    metadata::Orientation,
};
use jarvis_contracts::{Json, LIMITS, TEXTS};
use regex_lite::Regex;

pub const PICTURE: Json = LIMITS.at("picture");
const MOST_PIXELS: usize = PICTURE.at("pixels").whole();
/// The same for a file on the user's own PC.
pub const PC_PIXELS: usize = PICTURE.at("pc_pixels").whole();
const LONGEST_SIDE: u32 = PICTURE.at("side").whole() as u32;
/// The same when many are looked at together, and for one that the user is shown.
pub const MANY_SIDE: u32 = PICTURE.at("many_side").whole() as u32;
pub const SHOWN_SIDE: u32 = PICTURE.at("shown_side").whole() as u32;
const LARGEST_PNG: usize = PICTURE.at("png_bytes").whole();
const QUALITY: u8 = PICTURE.at("jpeg_quality").whole() as u8;
/// As zlib by itself, which Pillow leaves as it is: how large a PNG gets decides what a photo becomes.
const COMPRESSION: CompressionType = CompressionType::Level(6);
/// What the decoder of a PNG may take beside the pixels: a row of 16 bits of four colours each is the most
/// there is. It unpacks a colour profile into it, too.
const fn memory(most_pixels: usize) -> u64 {
    most_pixels as u64 * 8 + (16 << 20)
}

/// A picture that was checked.
#[derive(Debug)]
pub struct Picture {
    pub mime: &'static str,
    pub bytes: Vec<u8>,
    pub width: u32,
    pub height: u32,
}

/// Why it is none.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Wrong {
    /// It is none of the formats, or its head cannot be read.
    Unknown,
    TooLarge,
    Broken,
}

impl Wrong {
    pub fn words(self) -> String {
        self.words_of("image", MOST_PIXELS)
    }

    /// The same of a picture that is called `name`, of which so many pixels are read.
    pub fn words_of(self, name: &str, most_pixels: usize) -> String {
        let said = TEXTS.at("picture");
        let said = match self {
            Self::Unknown => said.at("unknown"),
            Self::TooLarge => said.at("too_large"),
            Self::Broken => said.at("broken"),
        };
        let millions = (most_pixels / 1_000_000).to_string();
        let said = said.words().replace("{millions}", &millions);
        said.replace("{name}", name)
    }
}

/// Reads a picture of any of the formats. A decoder that panics found a broken one.
pub fn prepare(bytes: &[u8]) -> Result<Picture, Wrong> {
    prepare_up_to(bytes, MOST_PIXELS)
}

/// The same with a limit of the caller's.
pub fn prepare_up_to(bytes: &[u8], most_pixels: usize) -> Result<Picture, Wrong> {
    prepare_within(bytes, most_pixels, LONGEST_SIDE)
}

/// The same with a longest side of the caller's, too.
pub fn prepare_within(bytes: &[u8], most_pixels: usize, side: u32) -> Result<Picture, Wrong> {
    catch_unwind(|| read(bytes, most_pixels, side)).unwrap_or(Err(Wrong::Broken))
}

fn read(bytes: &[u8], most: usize, side: u32) -> Result<Picture, Wrong> {
    let file = Cursor::new(bytes);
    match image::guess_format(bytes) {
        // It reads all before the pixels at once, so it is told its limits first.
        Ok(ImageFormat::Png) => {
            let decoder = PngDecoder::with_limits(file, up_to(memory(most)));
            drawn(decoder, false, most, side)
        }
        Ok(ImageFormat::Bmp) => drawn(BmpDecoder::new(file), false, most, side),
        Ok(ImageFormat::Gif) => drawn(GifDecoder::new(file), true, most, side),
        Ok(ImageFormat::WebP) if is_as_long_as_it_says(bytes) => {
            if has_too_many_pixels(bytes, most) {
                return Err(Wrong::TooLarge);
            }
            drawn(WebPDecoder::new(file), false, most, side)
        }
        // Its decoder makes up what is missing at the end.
        Ok(ImageFormat::Jpeg) => {
            drawn(JpegDecoder::new(file), false, most, side).and_then(|picture| {
                let is_whole = ends(bytes).ok_or(Wrong::Broken);
                is_whole.map(|()| picture)
            })
        }
        _ => Err(Wrong::Unknown),
    }
}

fn up_to(bytes: u64) -> Limits {
    let mut limits = Limits::default();
    limits.max_alloc = Some(bytes);
    limits
}

/// With `may_be_opaque` its alpha channel says nothing: a GIF is decoded with one in any case.
fn drawn(
    decoder: ImageResult<impl ImageDecoder>,
    may_be_opaque: bool,
    most: usize,
    side: u32,
) -> Result<Picture, Wrong> {
    let mut decoder = decoder.map_err(|_| Wrong::Unknown)?;
    let (width, height) = decoder.dimensions();
    if width as usize * height as usize > most {
        return Err(Wrong::TooLarge);
    }
    // A frame may be larger than its screen.
    decoder
        .set_limits(up_to(most as u64 * 4))
        .map_err(|_| Wrong::Broken)?;
    let turned = orientation(&mut decoder);
    let drawn = DynamicImage::from_decoder(decoder).map_err(|_| Wrong::Broken)?;
    let is_opaque = match drawn.as_rgba8().filter(|_| may_be_opaque) {
        Some(drawn) => drawn.pixels().all(|pixel| pixel.0[3] == u8::MAX),
        None => !drawn.color().has_alpha(),
    };
    // Rounded as it is once it is upright: from 5 on a turn makes the height the width.
    let size = if turned.to_exif() < 5 {
        shrunk(drawn.width(), drawn.height(), side)
    } else {
        let (height, width) = shrunk(drawn.height(), drawn.width(), side);
        (width, height)
    };
    let mut drawn = if is_opaque {
        smaller(drawn.into_rgb8(), size)
    } else {
        smaller_with_alpha(drawn.into_rgba8(), size)
    };
    drawn.apply_orientation(turned);
    let (mime, bytes) = written(&drawn).map_err(|_| Wrong::Broken)?;
    let (width, height) = (drawn.width(), drawn.height());
    Ok(Picture {
        mime,
        bytes,
        width,
        height,
    })
}

/// How the camera says it was held: in EXIF, or in XMP when that says nothing of it.
fn orientation(decoder: &mut impl ImageDecoder) -> Orientation {
    static IN_XMP: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r#"tiff:Orientation(?:="|>)([1-8])"#).expect("the pattern is a pattern")
    });
    let exif = decoder.exif_metadata().ok().flatten();
    let said = exif.and_then(|exif| {
        // Some programs keep the mark that it has in a JPEG.
        Orientation::from_exif_chunk(exif.strip_prefix(b"Exif\0\0").unwrap_or(&exif))
    });
    let in_xmp = |decoder: &mut dyn ImageDecoder| {
        let xmp = decoder.xmp_metadata().ok().flatten()?;
        let xmp = String::from_utf8_lossy(&xmp);
        let digit = IN_XMP.captures(&xmp)?.get(1)?.as_str();
        Orientation::from_exif(digit.parse().ok()?)
    };
    said.or_else(|| in_xmp(decoder))
        .unwrap_or(Orientation::NoTransforms)
}

/// The size that fits the longest side, rounded as `Image.thumbnail` rounds it.
fn shrunk(width: u32, height: u32, longest: u32) -> (u32, u32) {
    if width.max(height) <= longest {
        return (width, height);
    }
    let shape = f64::from(width) / f64::from(height);
    let side = f64::from(longest);
    // Of the two whole numbers around it the one that keeps the shape better, the smaller at a tie.
    let round = |exact: f64, off: &dyn Fn(f64) -> f64| {
        let (below, above) = (exact.floor(), exact.ceil());
        let best = if off(above) < off(below) {
            above
        } else {
            below
        };
        best.max(1.0) as u32
    };
    if shape <= 1.0 {
        let width = round(side * shape, &|n| (shape - n / side).abs());
        (width, longest)
    } else {
        let off = |n: f64| match n {
            0.0 => 0.0,
            n => (shape - side / n).abs(),
        };
        (longest, round(side / shape, &off))
    }
}

fn smaller(drawn: RgbImage, (width, height): (u32, u32)) -> DynamicImage {
    if drawn.dimensions() == (width, height) {
        return drawn.into();
    }
    imageops::resize(&drawn, width, height, Lanczos3).into()
}

/// The colour of what nobody sees must not come through at the edges.
fn smaller_with_alpha(mut drawn: RgbaImage, (width, height): (u32, u32)) -> DynamicImage {
    if drawn.dimensions() == (width, height) {
        return drawn.into();
    }
    for pixel in drawn.pixels_mut() {
        let [red, green, blue, alpha] = pixel.0;
        let times = |colour: u8| ((u16::from(colour) * u16::from(alpha) + 127) / 255) as u8;
        pixel.0 = [times(red), times(green), times(blue), alpha];
    }
    let mut drawn = imageops::resize(&drawn, width, height, Lanczos3);
    for pixel in drawn.pixels_mut() {
        let [red, green, blue, alpha] = pixel.0;
        if alpha > 0 {
            let over = |colour: u8| (u16::from(colour) * 255 / u16::from(alpha)).min(255) as u8;
            pixel.0 = [over(red), over(green), over(blue), alpha];
        }
    }
    drawn.into()
}

/// A PNG, or a JPEG when nothing shows through and the PNG would be too large.
fn written(drawn: &DynamicImage) -> ImageResult<(&'static str, Vec<u8>)> {
    let most = if drawn.color().has_alpha() {
        usize::MAX
    } else {
        LARGEST_PNG
    };
    let mut png = UpTo {
        most,
        bytes: Vec::new(),
        is_over: false,
    };
    let encoder = PngEncoder::new_with_quality(&mut png, COMPRESSION, FilterType::Adaptive);
    match drawn.write_with_encoder(encoder) {
        Ok(()) => return Ok(("image/png", png.bytes)),
        Err(_) if png.is_over => {}
        Err(error) => return Err(error),
    }
    let mut bytes = png.bytes;
    bytes.clear();
    JpegEncoder::new_with_quality(&mut bytes, QUALITY).encode_image(drawn)?;
    Ok(("image/jpeg", bytes))
}

/// Takes no more than so many bytes: nobody waits for the rest of a file that will not be kept.
struct UpTo {
    most: usize,
    bytes: Vec<u8>,
    is_over: bool,
}

impl Write for UpTo {
    fn write(&mut self, more: &[u8]) -> io::Result<usize> {
        if self.bytes.len() + more.len() > self.most {
            self.is_over = true;
            return Err(io::ErrorKind::FileTooLarge.into());
        }
        self.bytes.extend_from_slice(more);
        Ok(more.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

/// Whether a WebP, which is a RIFF file, is all there. Pillow reads not even the size of one that is not.
fn is_as_long_as_it_says(bytes: &[u8]) -> bool {
    let said = bytes.get(4..8).and_then(|said| said.try_into().ok());
    said.is_some_and(|said| u32::from_le_bytes(said) as usize + 8 <= bytes.len())
}

/// Whether a picture in a WebP has more pixels than may be. The decoder compares it with the canvas, whose
/// pixels are counted, only once it is decoded.
fn has_too_many_pixels(bytes: &[u8], most: usize) -> bool {
    let pixels = |head: &[u8]| {
        let side = |at: usize| usize::from(u16::from_le_bytes([head[at], head[at + 1]]) & 0x3FFF);
        side(14) * side(16)
    };
    let is_picture = |head: &&[u8]| head.starts_with(b"VP8 ") && head[11..14] == [0x9D, 0x01, 0x2A];
    let mut pictures = bytes.windows(18).filter(is_picture);
    pictures.any(|head| pixels(head) > most)
}

/// Finds the end of a JPEG by its marks.
fn ends(bytes: &[u8]) -> Option<()> {
    let mut rest = bytes;
    loop {
        // What stands between two marks, and the picture itself, in which 0 follows each 255.
        let at = rest
            .windows(2)
            .position(|two| two[0] == 0xFF && !matches!(two[1], 0 | 0x01 | 0xD0..=0xD8 | 0xFF))?;
        let mark = rest[at + 1];
        rest = &rest[at + 2..];
        if mark == 0xD9 {
            return Some(());
        }
        let length = usize::from(u16::from_be_bytes([*rest.first()?, *rest.get(1)?]));
        rest = rest.get(length.max(2)..)?;
    }
}

#[cfg(test)]
mod tests {
    use image::{Rgb, Rgba};

    use super::*;

    fn png(drawn: &DynamicImage) -> Vec<u8> {
        let mut bytes = Vec::new();
        let encoder = PngEncoder::new(&mut bytes);
        drawn.write_with_encoder(encoder).unwrap();
        bytes
    }

    fn jpeg(drawn: &RgbImage) -> Vec<u8> {
        let mut bytes = Vec::new();
        JpegEncoder::new(&mut bytes).encode_image(drawn).unwrap();
        bytes
    }

    #[test]
    fn it_fits_the_longest_side_and_keeps_its_shape() {
        // From `Image.thumbnail`.
        for (size, fits) in [
            ((2560, 2560), (2560, 2560)),
            ((2561, 1), (2560, 1)),
            ((1, 5000), (1, 2560)),
            ((6000, 4000), (2560, 1707)),
            ((4000, 6000), (1707, 2560)),
            ((4032, 3024), (2560, 1920)),
            ((5333, 1777), (2560, 853)),
            ((3001, 2999), (2560, 2558)),
        ] {
            assert_eq!(shrunk(size.0, size.1, LONGEST_SIDE), fits, "{size:?}");
        }
    }

    #[test]
    fn what_shows_through_stays_and_a_large_photo_becomes_a_jpeg() {
        let glass = RgbaImage::from_pixel(8, 4, Rgba([200, 10, 10, 128]));
        let kept = prepare(&png(&glass.into())).unwrap();
        assert_eq!((kept.mime, kept.width, kept.height), ("image/png", 8, 4));
        let read = image::load_from_memory(&kept.bytes).unwrap();
        assert_eq!(read.to_rgba8().get_pixel(3, 3).0, [200, 10, 10, 128]);

        let mut seed = 1u32;
        let noise = RgbImage::from_fn(1200, 1100, |_, _| {
            seed = seed.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
            let [_, red, green, blue] = seed.to_be_bytes();
            Rgb([red, green, blue])
        });
        let kept = prepare(&png(&noise.into())).unwrap();
        assert_eq!(kept.mime, "image/jpeg");
        assert!(kept.bytes.starts_with(b"\xff\xd8\xff"));
    }

    #[test]
    fn a_jpeg_is_whole_only_with_its_end() {
        let bytes = jpeg(&RgbImage::from_pixel(64, 64, Rgb([1, 200, 3])));
        assert_eq!(prepare(&bytes).unwrap().width, 64);
        for cut in [1, 2, 40, bytes.len() / 2] {
            let cut = &bytes[..bytes.len() - cut];
            assert!(prepare(cut).is_err(), "{}", cut.len());
        }
        // What follows the end is nobody's.
        let more = [&bytes[..], b"more\xff"].concat();
        assert!(prepare(&more).is_ok());
    }

    #[test]
    fn a_picture_that_claims_too_much_is_refused_before_it_is_decoded() {
        let mut bytes = png(&RgbImage::new(1, 1).into());
        // The size in the head, and that head's checksum.
        bytes[16..24].copy_from_slice(&[0, 0, 0x13, 0x88, 0, 0, 0x13, 0x88]);
        let sum = crc(&bytes[12..29]);
        bytes[29..33].copy_from_slice(&sum.to_be_bytes());
        assert_eq!(prepare(&bytes).unwrap_err(), Wrong::TooLarge);
        let words = "image is too large to read (over 24 million pixels)";
        assert_eq!(Wrong::TooLarge.words(), words);
        // The user's own PC reads larger ones, up to a limit as well.
        assert_eq!(
            prepare_up_to(&bytes, 25_000_000).unwrap_err(),
            Wrong::Broken
        );
        let words = "a.png is too large to read (over 40 million pixels)";
        assert_eq!(Wrong::TooLarge.words_of("a.png", PC_PIXELS), words);
        for odd in [&b""[..], b"GIF89a", b"<svg/>", b"\x89PNG\r\n\x1a\n"] {
            assert_eq!(prepare(odd).unwrap_err(), Wrong::Unknown, "{odd:?}");
        }
    }

    #[test]
    fn a_picture_that_is_shown_is_smaller() {
        let bytes = png(&RgbImage::from_pixel(1600, 800, Rgb([1, 2, 3])).into());
        let shown = prepare_within(&bytes, PC_PIXELS, SHOWN_SIDE).unwrap();
        assert_eq!((shown.width, shown.height), (1024, 512));
    }

    #[test]
    fn a_picture_larger_than_its_canvas_is_not_decoded() {
        let canvas = b"VP8X\x0a\0\0\0\0\0\0\0\0\0\0\0\0\0";
        let picture = b"VP8 \x0e\0\0\0\x10\0\0\x9d\x01\x2a\xff\x3f\xff\x3f\0\0\0\0";
        let bytes = [&b"RIFF\x2c\0\0\0WEBP"[..], canvas, picture].concat();
        assert_eq!(prepare(&bytes).unwrap_err(), Wrong::TooLarge);

        let mut gif = Vec::new();
        let drawn = DynamicImage::from(RgbaImage::new(5000, 5000));
        let encoder = image::codecs::gif::GifEncoder::new(&mut gif);
        drawn.write_with_encoder(encoder).unwrap();
        gif[6..10].copy_from_slice(&[1, 0, 1, 0]); // the screen that it is on
        assert_eq!(prepare(&gif).unwrap_err(), Wrong::Broken);
    }

    fn crc(bytes: &[u8]) -> u32 {
        !bytes.iter().fold(!0, |sum, byte| {
            (0..8).fold(sum ^ u32::from(*byte), |sum, _| {
                (sum >> 1) ^ (0xEDB8_8320 * (sum & 1))
            })
        })
    }
}
