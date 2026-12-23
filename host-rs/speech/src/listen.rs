//! What takes sound piece by piece and answers each: a dictation, and what waits for the wake word.
//! When the process goes away meanwhile, the next one goes on with it.

use std::sync::Arc;

use serde_json::{Value, json};

use crate::{Client, Failed, Request, talk::MOST_BYTES, words};

/// What more sound brought to a dictation.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Heard {
    /// All that is heard so far, when that was looked at.
    pub words: String,
    /// The request is over: its speaker has stopped.
    pub ended: bool,
}

/// A request that takes sound, once it is ready for some.
async fn begun(client: &Arc<Client>, does: &str, about: &Value) -> Result<Request, Failed> {
    let mut request = client.begin(does, about.clone(), true).await?;
    request.answer().await?;
    Ok(request)
}

/// One dictation. Its sound is kept here, for its recording and for a process that comes back.
pub struct Listening {
    client: Arc<Client>,
    about: Value,
    pub request: Request,
    sound: Vec<u8>,
    sent: usize,
    ended: bool,
}

impl Client {
    /// Listens while something is said. When it `ends_by_itself`, it is over after a pause.
    pub async fn listen(self: &Arc<Self>, ends_by_itself: bool) -> Result<Listening, Failed> {
        let about = json!({"request": ends_by_itself});
        let request = begun(self, "listen", &about).await?;
        Ok(Listening {
            client: Arc::clone(self),
            about,
            request,
            sound: Vec::new(),
            sent: 0,
            ended: false,
        })
    }

    /// Waits for the wake word, in whole frames of sound.
    pub async fn wait_for_its_name(self: &Arc<Self>) -> Result<Ear, Failed> {
        Ok(Ear {
            client: Arc::clone(self),
            request: begun(self, "wake", &json!({})).await?,
        })
    }
}

impl Listening {
    /// Takes more sound, for `hear` or `finish`.
    pub fn add(&mut self, sound: &[u8]) {
        self.sound.extend_from_slice(sound);
    }

    /// The sound that was taken, its whole samples.
    pub fn recording(&self) -> &[u8] {
        &self.sound[..self.sound.len() / 2 * 2]
    }

    /// Begins again with a process that comes back, which gets all of the sound.
    async fn again(&mut self) -> Result<(), Failed> {
        self.sent = 0;
        self.request = begun(&self.client, "listen", &self.about).await?;
        Ok(())
    }

    /// Listens to what was added.
    pub async fn hear(&mut self) -> Result<Heard, Failed> {
        match self.follow().await {
            Err(Failed::Lost) => {
                self.again().await?;
                self.follow().await
            }
            heard => heard,
        }
    }

    async fn follow(&mut self) -> Result<Heard, Failed> {
        let mut told = String::new();
        while self.sent < self.sound.len() {
            let end = self.sound.len().min(self.sent + MOST_BYTES);
            self.request
                .send(json!({}), &self.sound[self.sent..end])
                .await?;
            self.sent = end;
            let (heard, _) = self.request.answer().await?;
            let more = words(&heard)?;
            if !more.is_empty() {
                told = more;
            }
            self.ended = heard.get("ended") == Some(&true.into());
        }
        Ok(Heard {
            words: told,
            ended: self.ended,
        })
    }

    /// The words of the whole recording, none when a request was none.
    pub async fn finish(&mut self) -> Result<String, Failed> {
        match self.end().await {
            Err(Failed::Lost) => {
                self.again().await?;
                self.end().await
            }
            told => told,
        }
    }

    async fn end(&mut self) -> Result<String, Failed> {
        self.follow().await?;
        self.request.send(json!({"end": true}), &[]).await?;
        words(&self.request.answer().await?.0)
    }
}

/// What waits for the wake word. It begins afresh when the process ends.
pub struct Ear {
    client: Arc<Client>,
    pub request: Request,
}

/// Where the wake word ended.
#[derive(Debug, PartialEq, Eq)]
pub struct Wake {
    /// The number of the frame, of those that were heard last.
    pub frame: u64,
    pub phrase: String,
}

impl Ear {
    /// Whether a wake word ended in these frames.
    pub async fn heard(&mut self, frames: &[u8]) -> Result<Option<Wake>, Failed> {
        match self.asked(frames).await {
            Err(Failed::Lost) => {
                self.request = begun(&self.client, "wake", &json!({})).await?;
                self.asked(frames).await
            }
            heard => heard,
        }
    }

    async fn asked(&mut self, frames: &[u8]) -> Result<Option<Wake>, Failed> {
        if frames.is_empty() {
            return Ok(None);
        }
        self.request.send(json!({}), frames).await?;
        let (heard, _) = self.request.answer().await?;
        let phrase = heard.get("phrase").and_then(Value::as_str);
        Ok(heard
            .get("frame")
            .and_then(Value::as_u64)
            .map(|frame| Wake {
                frame,
                phrase: phrase.unwrap_or_default().to_owned(),
            }))
    }
}

impl AsMut<Request> for Listening {
    fn as_mut(&mut self) -> &mut Request {
        &mut self.request
    }
}

impl AsMut<Request> for Ear {
    fn as_mut(&mut self) -> &mut Request {
        &mut self.request
    }
}
