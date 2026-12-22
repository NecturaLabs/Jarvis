use crate::{
    Result,
    files::{self, MAX_IMAGE, MIB},
    process,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use image::{
    DynamicImage, ImageDecoder, ImageFormat, ImageReader, codecs::jpeg::JpegEncoder,
    imageops::FilterType,
};
use serde_json::Value;
use std::fs::File;
use std::io::{Cursor, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;

const PICTURES: [&str; 5] = jarvis_contracts::CHOICES.at("picture_type").names();
const CLIP: usize = 64 * MIB;
const FRAMES: usize = 4;
const SOURCE: &str = "Choose an original local image or video file within the size limits.";
const PICTURE: &str = "Choose a valid PNG, JPEG, WebP, GIF or BMP image.";
const VIDEO: &str = "Could not sample this video. Try a shorter MP4 or WebM.";
const COUNT: &str = "Up to six images or frames per message.";

struct Picture {
    mime: &'static str,
    data: Vec<u8>,
}

impl Picture {
    fn url(&self) -> String {
        format!("data:{};base64,{}", self.mime, STANDARD.encode(&self.data))
    }
}

fn picture(data: &[u8], preview: bool) -> Result<Picture> {
    let (side, pixels, png_limit) = if preview {
        (1280, 9_000_000, 512 * 1024)
    } else {
        (2560, 40_000_000, 3 * MIB)
    };
    let format = image::guess_format(data).map_err(|_| PICTURE)?;
    if !matches!(
        format,
        ImageFormat::Png | ImageFormat::Jpeg | ImageFormat::Bmp
    ) || preview && format != ImageFormat::Png
    {
        return Err(PICTURE);
    }
    let mut decoder = ImageReader::with_format(Cursor::new(data), format)
        .into_decoder()
        .map_err(|_| PICTURE)?;
    let (width, height) = decoder.dimensions();
    if width == 0 || height == 0 || u64::from(width) * u64::from(height) > pixels {
        return Err("This image is too large to read.");
    }
    let orientation = decoder.orientation().map_err(|_| PICTURE)?;
    let mut image = DynamicImage::from_decoder(decoder).map_err(|_| PICTURE)?;
    image.apply_orientation(orientation);
    let alpha = image.color().has_alpha();
    let mut image = if alpha {
        DynamicImage::ImageRgba8(image.into_rgba8())
    } else {
        DynamicImage::ImageRgb8(image.into_rgb8())
    };
    if image.width().max(image.height()) > side {
        image = image.resize(side, side, FilterType::Lanczos3);
    }
    // Encode only pixels. No paths, EXIF, comments or colour profiles travel with them.
    let mut data = Vec::new();
    image
        .write_to(&mut Cursor::new(&mut data), ImageFormat::Png)
        .map_err(|_| PICTURE)?;
    let mut mime = "image/png";
    if data.len() > png_limit && !alpha {
        data.clear();
        JpegEncoder::new_with_quality(&mut data, 85)
            .encode_image(&image)
            .map_err(|_| PICTURE)?;
        mime = "image/jpeg";
    }
    Ok(Picture { mime, data })
}

#[cfg(target_os = "linux")]
pub fn screenshot(encoded: &[u8]) -> Option<String> {
    if encoded.is_empty() || encoded.len() > 4 * MIB {
        return None;
    }
    picture(&STANDARD.decode(encoded).ok()?, true)
        .ok()
        .map(|p| p.url())
}

fn attachment(item: &Value, remaining: usize, slots: usize) -> Result<(Vec<u8>, bool)> {
    let fields = item.as_object().ok_or(SOURCE)?;
    let (video, path) = if let Some(path) = item["path"].as_str() {
        if fields.len() != 1 || path.replace('\\', "/").starts_with("//") {
            return Err(SOURCE);
        }
        let path = Path::new(path);
        if !path.is_absolute() {
            return Err(SOURCE);
        }
        let ext = path
            .extension()
            .and_then(|s| s.to_str())
            .ok_or(SOURCE)?
            .to_ascii_lowercase();
        let video = match ext.as_str() {
            "mp4" | "mov" | "m4v" | "webm" | "mkv" => true,
            "png" | "jpg" | "jpeg" | "gif" | "bmp" | "webp" => false,
            _ => return Err(SOURCE),
        };
        (video, Some(path))
    } else {
        if fields.len() != 2 {
            return Err(SOURCE);
        }
        let video = match item["mime"].as_str().ok_or(SOURCE)? {
            "video/mp4" | "video/webm" | "video/quicktime" | "video/x-matroska" | "video/x-m4v" => {
                true
            }
            mime if PICTURES.contains(&mime) => false,
            _ => return Err(SOURCE),
        };
        (video, None)
    };
    if slots < if video { FRAMES } else { 1 } {
        return Err(COUNT);
    }
    let limit = if video {
        remaining
    } else {
        remaining.min(MAX_IMAGE)
    };
    let data = if let Some(path) = path {
        files::read(path, limit).map_err(|_| SOURCE)?
    } else {
        let encoded = item["base64"].as_str().ok_or(SOURCE)?;
        if encoded.len() > limit.div_ceil(3) * 4 {
            return Err(SOURCE);
        }
        STANDARD.decode(encoded).map_err(|_| SOURCE)?
    };
    if data.is_empty() || data.len() > limit {
        return Err(SOURCE);
    }
    Ok((data, video))
}

/// Bytes from the same bounded read used to prepare the model input.
pub struct Original {
    bytes: Vec<u8>,
    extension: &'static str,
    video: bool,
}

impl Original {
    pub fn bytes(&self) -> &[u8] {
        &self.bytes
    }
    pub fn into_bytes(self) -> Vec<u8> {
        self.bytes
    }
    pub fn extension(&self) -> &'static str {
        self.extension
    }
    pub fn kind(&self) -> &'static str {
        if self.video { "Video" } else { "Image" }
    }
}

#[derive(Default)]
pub struct Submission {
    pub pictures: Vec<String>,
    pub originals: Vec<Original>,
}

fn extension(item: &Value, data: &[u8], video: bool) -> Result<&'static str> {
    if video {
        let suffix = item["path"]
            .as_str()
            .and_then(|s| Path::new(s).extension()?.to_str())
            .or_else(|| item["mime"].as_str())
            .ok_or(SOURCE)?
            .to_ascii_lowercase();
        return match suffix.as_str() {
            "mp4" | "video/mp4" => Ok("mp4"),
            "m4v" | "video/x-m4v" => Ok("m4v"),
            "mov" | "video/quicktime" => Ok("mov"),
            "webm" | "video/webm" => Ok("webm"),
            "mkv" | "video/x-matroska" => Ok("mkv"),
            _ => Err(SOURCE),
        };
    }
    match image::guess_format(data) {
        Ok(ImageFormat::Png) => Ok("png"),
        Ok(ImageFormat::Jpeg) => Ok("jpg"),
        Ok(ImageFormat::Gif) => Ok("gif"),
        Ok(ImageFormat::WebP) => Ok("webp"),
        Ok(ImageFormat::Bmp) => Ok("bmp"),
        _ => Err(PICTURE),
    }
}

/// Convert the current submission to fresh data URLs in marker order.
pub fn prepare(attachments: &[Value]) -> std::result::Result<Vec<String>, String> {
    Ok(submission(attachments)?.pictures)
}

/// Retain one original per attachment, including videos sampled into several frames.
pub fn submission(attachments: &[Value]) -> std::result::Result<Submission, String> {
    let mut originals = Vec::new();
    if attachments.len() > 6 {
        return Err(COUNT.into());
    }
    let mut remaining = CLIP;
    let mut encoded = 0;
    let mut photos = Vec::new();
    for item in attachments {
        let (data, video) = attachment(item, remaining, 6 - photos.len())?;
        remaining -= data.len();
        let extension = extension(item, &data, video)?;
        let frames = if video {
            frames(&data, &tool("ffprobe")?, &tool("ffmpeg")?)?
        } else if matches!(
            image::guess_format(&data),
            Ok(ImageFormat::Gif | ImageFormat::WebP)
        ) {
            let ffmpeg =
                tool("ffmpeg").map_err(|_| "Install FFmpeg to paste GIF or WebP images.")?;
            vec![still(&data, &ffmpeg)?]
        } else {
            Vec::new()
        };
        let inputs = if frames.is_empty() {
            std::slice::from_ref(&data)
        } else {
            &frames
        };
        for frame in inputs {
            let photo = picture(frame, false)?;
            encoded += photo.data.len();
            if encoded > 12 * MIB {
                return Err("Images exceed 12 MiB. Remove an attachment.".into());
            }
            photos.push(photo.url());
        }
        originals.push(Original {
            bytes: data,
            extension,
            video,
        });
    }
    Ok(Submission {
        pictures: photos,
        originals,
    })
}

fn tool(name: &str) -> Result<PathBuf> {
    let cwd = std::env::current_dir().map_err(|_| SOURCE)?;
    process::installed(name, &cwd).ok_or("Install FFmpeg and FFprobe to paste video.")
}

fn source(data: &[u8]) -> Result<File> {
    let mut source = tempfile::tempfile().map_err(|_| SOURCE)?;
    source.write_all(data).map_err(|_| SOURCE)?;
    Ok(source)
}

fn decode(
    binary: &Path,
    input: &mut File,
    formats: &str,
    probe: bool,
    seek: Option<f64>,
) -> Result<Vec<u8>> {
    let dir = tempfile::tempdir().map_err(|_| SOURCE)?;
    let mut cmd = process::private(binary, dir.path());
    if !probe {
        cmd.arg("-nostdin");
    }
    cmd.args([
        "-v",
        "error",
        "-protocol_whitelist",
        "fd",
        "-format_whitelist",
        formats,
        "-max_alloc",
        "134217728",
        "-max_pixels",
        "40000000",
    ]);
    if probe {
        cmd.args(["-show_entries", "format=duration", "-of", "csv=p=0"]);
    } else {
        cmd.args(["-threads", "1"]);
    }
    if let Some(seconds) = seek {
        cmd.arg("-ss").arg(format!("{seconds:?}"));
    }
    cmd.args(["-i", "fd:"]);
    if !probe {
        let scale = if seek.is_some() {
            "scale=1024:1024:force_original_aspect_ratio=decrease"
        } else {
            "scale=min(2560\\,iw):min(2560\\,ih):force_original_aspect_ratio=decrease:flags=lanczos"
        };
        cmd.args([
            "-map",
            "0:V:0",
            "-frames:v",
            "1",
            "-an",
            "-sn",
            "-dn",
            "-map_metadata",
            "-1",
        ])
        .args([
            "-vf",
            scale,
            "-c:v",
            "png",
            "-threads",
            "1",
            "-f",
            "image2pipe",
            "pipe:1",
        ]);
    }
    let limit = if probe { 128 } else { 32 * MIB as u64 };
    process::output(&mut cmd, input, Duration::from_secs(5), limit).map_err(|_| VIDEO)
}

fn still(data: &[u8], ffmpeg: &Path) -> Result<Vec<u8>> {
    decode(
        ffmpeg,
        &mut source(data)?,
        "gif,gif_pipe,webp_pipe,webp_anim",
        false,
        None,
    )
    .map_err(|_| PICTURE)
}

fn frames(data: &[u8], ffprobe: &Path, ffmpeg: &Path) -> Result<Vec<Vec<u8>>> {
    let mut input = source(data)?;
    let formats = "mov,matroska,webm";
    let raw = decode(ffprobe, &mut input, formats, true, None)?;
    let seconds = std::str::from_utf8(&raw)
        .ok()
        .and_then(|s| s.trim().parse::<f64>().ok())
        .filter(|n| n.is_finite() && *n > 0.)
        .ok_or(VIDEO)?;
    (0..FRAMES)
        .map(|i| {
            let frame = decode(
                ffmpeg,
                &mut input,
                formats,
                false,
                Some(seconds / FRAMES as f64 * i as f64),
            )?;
            if !frame.starts_with(b"\x89PNG\r\n\x1a\n") {
                return Err(VIDEO);
            }
            Ok(frame)
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn count_frames_and_both_per_item_and_message_limits_before_decoding() {
        let clip = json!({"mime":"video/mp4","base64":STANDARD.encode(b"clip")});
        let picture = json!({"mime":"image/jpeg","base64":STANDARD.encode(b"photo")});
        assert_eq!(attachment(&clip, 100, 3), Err(COUNT));
        assert_eq!(attachment(&clip, 3, 6), Err(SOURCE));
        assert_eq!(attachment(&picture, 4, 1), Err(SOURCE));
        assert_eq!(attachment(&clip, 4, 4), Ok((b"clip".to_vec(), true)));
    }

    #[test]
    fn dimensions_and_alpha_survive_a_bounded_reencode() {
        let mut bytes = Cursor::new(Vec::new());
        DynamicImage::new_rgba8(3000, 10)
            .write_to(&mut bytes, ImageFormat::Png)
            .unwrap();
        let small = picture(bytes.get_ref(), true).unwrap();
        let regular = picture(bytes.get_ref(), false).unwrap();
        assert_eq!(image::load_from_memory(&small.data).unwrap().width(), 1280);
        let decoded = image::load_from_memory(&regular.data).unwrap();
        assert_eq!(decoded.width(), 2560);
        assert!(decoded.color().has_alpha());
    }

    #[cfg(unix)]
    #[test]
    fn video_uses_four_silent_seeks_on_the_same_private_file() {
        use crate::tests::{png, program};
        let temp = tempfile::tempdir().unwrap();
        std::fs::write(temp.path().join("pixel"), png()).unwrap();
        let common = r#"
            dir=${0%/*}
            test "$(/bin/cat)" = clip
            printf '%s\n' "$*" >> "$dir/log"
            test -z "${HOME-}" && test -z "${DISPLAY-}" || exit 1
        "#;
        let probe = program(temp.path(), "probe", &format!("{common}\necho 20"));
        let decode = program(
            temp.path(),
            "decoder",
            &format!("{common}\n/bin/cat \"$dir/pixel\""),
        );
        let sampled = frames(b"clip", &probe, &decode).unwrap();
        assert_eq!(sampled, vec![png(); 4]);
        let log = std::fs::read_to_string(temp.path().join("log")).unwrap();
        assert_eq!(log.lines().count(), 5);
        for (n, line) in log.lines().enumerate() {
            assert!(line.contains("-protocol_whitelist fd -format_whitelist mov,matroska,webm"));
            assert!(line.contains("-i fd:"));
            if n > 0 {
                assert!(line.contains(&format!("-ss {}.0 ", 5 * (n - 1))));
                assert!(line.contains("-nostdin"));
                assert!(line.contains("-frames:v 1 -an -sn -dn"));
            }
        }
        let invalid = program(temp.path(), "duration", "echo NaN");
        assert!(frames(b"clip", &invalid, &decode).is_err());
    }
}
