//! Keep devices at their system format. Fractional sample positions persist
//! across callbacks, including at 44.1 kHz.
use super::Wav;
use crate::{Frame, RATE, SAMPLES};

pub(super) struct Downmix {
    rate: u32,
    phase: u32,
    sum: f32,
    frame: Frame,
    used: usize,
}

impl Downmix {
    pub(super) fn new(rate: u32) -> Self {
        Self {
            rate,
            phase: 0,
            sum: 0.,
            frame: [0; 2 * SAMPLES],
            used: 0,
        }
    }

    // Integrate over the output sample period, weighting a source sample
    // shared by two periods according to their overlap.
    pub(super) fn push(&mut self, sample: f32, mut send: impl FnMut(Frame)) {
        let mut remaining = RATE as u32;
        while remaining > 0 {
            let width = remaining.min(self.rate - self.phase);
            self.sum += sample * width as f32;
            self.phase += width;
            remaining -= width;
            if self.phase == self.rate {
                let value = (self.sum * (32768. / self.rate as f32)).round() as i16;
                self.phase = 0;
                self.sum = 0.;
                self.frame[self.used..self.used + 2].copy_from_slice(&value.to_le_bytes());
                self.used += 2;
                if self.used == self.frame.len() {
                    send(self.frame);
                    self.used = 0;
                }
            }
        }
    }
}

pub(super) struct Playback {
    wav: Wav,
    position: u64,
    rate: u64,
}

impl Playback {
    pub(super) fn new(wav: Wav, rate: u32) -> Self {
        Self {
            wav,
            position: 0,
            rate: rate.into(),
        }
    }

    pub(super) fn next(&mut self) -> Option<[f32; 2]> {
        let index = (self.position / self.rate) as usize;
        let frac = (self.position % self.rate) as f32 / self.rate as f32;
        let channels = usize::from(self.wav.channels);
        let length = self.wav.pcm.len() / (channels * 2);
        if index >= length {
            return None;
        }
        self.position += u64::from(self.wav.rate);
        let sample = |i: usize, c: usize| {
            let offset = (channels * i + c.min(channels - 1)) * 2;
            let bytes = &self.wav.pcm[offset..];
            f32::from(i16::from_le_bytes([bytes[0], bytes[1]])) / 32768.
        };
        Some(std::array::from_fn(|c| {
            let first = sample(index, c);
            first + frac * (sample((index + 1).min(length - 1), c) - first)
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn capture_matches_the_gateway_clock_including_fractional_rates() {
        for rate in [8_000, 16_000, 44_100, 48_000, 96_000] {
            let mut mix = Downmix::new(rate);
            let mut frames = vec![];
            for _ in 0..rate * 4 / 5 {
                mix.push(-0.5, |frame| frames.push(frame));
            }
            assert_eq!(frames.len(), 25);
            assert!(
                frames
                    .iter()
                    .all(|f| f.as_chunks::<2>().0.iter().all(|s| *s == [0, 192]))
            );
        }
    }

    #[test]
    fn playback_preserves_stereo_and_interpolates_at_the_output_rate() {
        let wav = Wav {
            rate: 24_000,
            channels: 2,
            pcm: vec![0, 0, 0, 64, 0, 64, 0, 0],
        };
        let mut output = Playback::new(wav, 48_000);
        assert_eq!(output.next(), Some([0., 0.5]));
        assert_eq!(output.next(), Some([0.25, 0.25]));
        assert_eq!(output.next(), Some([0.5, 0.]));
        assert_eq!(output.next(), Some([0.5, 0.]));
        assert_eq!(output.next(), None);
        let mono = Wav {
            rate: 16_000,
            channels: 1,
            pcm: vec![0, 128],
        };
        assert_eq!(Playback::new(mono, 16_000).next(), Some([-1., -1.]));
    }
}
