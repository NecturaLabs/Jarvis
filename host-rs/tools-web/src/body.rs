//! A body read to a limit that also holds for what it inflates to.

use flate2::{Decompress, FlushDecompress, Status};

use crate::client::{Answer, Trouble};

/// What went wrong while a body was read.
#[derive(Debug)]
pub enum Fault {
    Trouble(Trouble),
    /// Compressed in a way that is neither gzip nor deflate.
    UnknownCompression,
    BrokenCompression,
}

enum Kind {
    Plain,
    /// With whether it came to its end.
    Deflate(Decompress, bool),
    /// Several files joined together are one gzip body.
    Gzip(Option<Decompress>),
}

/// Undoes a body's `Content-Encoding`, never making more than it is asked for: a few kilobytes can
/// hold gigabytes.
pub struct Inflater(Kind);

const WINDOW: u8 = 15;

impl Inflater {
    pub fn new(encoding: &str) -> Result<Self, Fault> {
        Ok(Self(match encoding.trim().to_ascii_lowercase().as_str() {
            "" | "identity" => Kind::Plain,
            "gzip" | "x-gzip" => Kind::Gzip(Some(Decompress::new_gzip(WINDOW))),
            "deflate" => Kind::Deflate(Decompress::new(true), false),
            _ => return Err(Fault::UnknownCompression),
        }))
    }

    /// Appends what `data` holds to `out`, up to `room` bytes of it.
    pub fn read(&mut self, mut data: &[u8], out: &mut Vec<u8>, room: usize) -> Result<(), Fault> {
        let full = out.len() + room;
        match &mut self.0 {
            Kind::Plain => out.extend_from_slice(&data[..data.len().min(room)]),
            Kind::Deflate(inflate, ended) => {
                *ended |= step(inflate, &mut data, out, full)?;
            }
            Kind::Gzip(member) => {
                while !data.is_empty() && out.len() < full {
                    let inflate = match member {
                        Some(inflate) => inflate,
                        None => {
                            if data.iter().any(|byte| *byte != 0) {
                                member.insert(Decompress::new_gzip(WINDOW))
                            } else {
                                return Ok(()); // zeros that fill up the end of the file
                            }
                        }
                    };
                    if step(inflate, &mut data, out, full)? {
                        *member = None;
                    }
                }
            }
        }
        Ok(())
    }

    /// Whether what it was given ends in the middle.
    fn is_cut(&self) -> bool {
        match &self.0 {
            Kind::Plain | Kind::Gzip(None) => false,
            Kind::Deflate(inflate, ended) => !ended && inflate.total_in() > 0,
            Kind::Gzip(Some(inflate)) => inflate.total_in() > 0,
        }
    }
}

/// Inflates until `data` is used up, `out` is `full` or the stream ends, which it says.
fn step(
    inflate: &mut Decompress,
    data: &mut &[u8],
    out: &mut Vec<u8>,
    full: usize,
) -> Result<bool, Fault> {
    let mut room = [0; 16 * 1024];
    while out.len() < full {
        let (taken, made) = (inflate.total_in(), inflate.total_out());
        let most = room.len().min(full - out.len());
        let status = inflate
            .decompress(data, &mut room[..most], FlushDecompress::None)
            .map_err(|_| Fault::BrokenCompression)?;
        let taken = usize::try_from(inflate.total_in() - taken).unwrap_or(data.len());
        let made = usize::try_from(inflate.total_out() - made).unwrap_or(most);
        *data = &data[taken..];
        out.extend_from_slice(&room[..made]);
        match status {
            Status::StreamEnd => return Ok(true),
            _ if taken == 0 && made == 0 => return Ok(false),
            _ => {}
        }
    }
    Ok(false)
}

/// Reads a body until its end or until it holds `limit` bytes. What the connection still has after
/// that is not read.
pub async fn read(answer: &mut Answer, limit: usize) -> Result<Vec<u8>, Fault> {
    Ok(inflated(answer, limit).await?.0)
}

/// The same for a body that is of no use without its end: one that is cut off is broken.
pub async fn whole(answer: &mut Answer, limit: usize) -> Result<Vec<u8>, Fault> {
    let (body, inflater) = inflated(answer, limit).await?;
    if body.len() < limit && inflater.is_cut() {
        return Err(Fault::BrokenCompression);
    }
    Ok(body)
}

async fn inflated(answer: &mut Answer, limit: usize) -> Result<(Vec<u8>, Inflater), Fault> {
    let encoding = answer.header(http::header::CONTENT_ENCODING);
    let mut inflater = Inflater::new(&encoding)?;
    let mut body = Vec::new();
    while body.len() < limit {
        let Some(chunk) = answer.chunk().await.map_err(Fault::Trouble)? else {
            break;
        };
        let room = limit - body.len();
        inflater.read(&chunk, &mut body, room)?;
    }
    Ok((body, inflater))
}
