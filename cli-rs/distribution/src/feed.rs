use crate::bundle::{self, MANIFEST_LIMIT, Manifest, TARGET, check_source};
use anyhow::{Context, Result, bail, ensure};
use std::{
    env,
    fs::File,
    io::{self, Read, Seek, SeekFrom, Write},
    path::Path,
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

#[derive(Clone)]
pub(crate) struct Origin {
    pub source: String,
    pub key: [u8; 32],
    pub target: &'static str,
}

impl Origin {
    pub fn configured() -> Result<Self> {
        let source = option_env!("JARVIS_UPDATE_SOURCE").unwrap_or_default();
        check_source(source).context("this build has no valid native update source")?;
        let mut key = [0; 32];
        hex::decode_to_slice(
            option_env!("JARVIS_UPDATE_PUBLIC_KEY").unwrap_or_default(),
            &mut key,
        )
        .context("this build has no valid native update public key")?;
        Ok(Self {
            source: source.into(),
            key,
            target: TARGET,
        })
    }

    pub fn identity(&self, version: &str, build: u64) -> String {
        // Never expose a configured server through the probe's output.
        bundle::sha256(
            &serde_json::to_vec(&(
                version,
                build,
                self.target,
                &self.source,
                self.key,
                option_env!("JARVIS_DEFAULT_SERVER_URL").unwrap_or_default(),
            ))
            .unwrap(),
        )
    }

    pub fn verify(&self, bytes: &[u8]) -> Result<Manifest> {
        let m = Manifest::verify(bytes, &self.key, &self.source)?;
        m.artifact(self.target)?;
        Ok(m)
    }

    fn fetch(
        &self,
        offline: Option<&Path>,
        path: &str,
        max: u64,
        mut out: impl Write,
    ) -> Result<u64> {
        let mut input: Box<dyn Read> = if let Some(dir) = offline {
            Box::new(File::open(dir.join(path))?)
        } else {
            // A new client for each file. No gateway headers, ambient proxy,
            // cookies, decompression, redirects or arbitrary manifest URLs.
            let agent: ureq::Agent = ureq::Agent::config_builder()
                .proxy(None)
                .https_only(true)
                .max_redirects(0)
                .timeout_connect(Some(Duration::from_secs(10)))
                .timeout_global(Some(Duration::from_secs(120)))
                .build()
                .into();
            let response = agent
                .get(format!("{}/{path}", self.source))
                .header("Accept-Encoding", "identity")
                .header("Cache-Control", "no-cache")
                .call()
                .map_err(|_| anyhow::anyhow!("could not download a native release file"))?;
            ensure!(
                response.status() == 200,
                "unexpected response from distribution site"
            );
            Box::new(response.into_body().into_reader())
        };
        let len = io::copy(&mut input.by_ref().take(max + 1), &mut out)?;
        ensure!(len <= max, "release file exceeds size limit");
        Ok(len)
    }

    pub fn download(
        &self,
        root: &Path,
        offline: Option<&Path>,
        high: Option<bundle::Revision>,
    ) -> Result<Option<Download>> {
        let mut envelope = vec![];
        self.fetch(offline, "latest.json", MANIFEST_LIMIT, &mut envelope)?;
        let manifest = self.verify(&envelope)?;
        let revision = manifest.revision()?;
        if high.is_some_and(|latest| revision <= latest) {
            return Ok(None);
        }
        let artifact = manifest.artifact(self.target)?;
        let mut archive = tempfile::tempfile_in(root)?;
        let size = self.fetch(
            offline,
            &artifact.archive_path(),
            artifact.size,
            &mut archive,
        )?;
        archive.rewind()?;
        ensure!(
            size == artifact.size && bundle::hash_reader(&mut archive)? == artifact.sha256,
            "native archive failed SHA-256 verification"
        );
        archive.rewind()?;
        Ok(Some(Download {
            envelope,
            manifest,
            archive,
        }))
    }

    pub fn smoke(&self, program: &Path, m: &Manifest) -> Result<()> {
        let folder = program.parent().unwrap();
        let mut output = tempfile::tempfile_in(folder)?;
        let mut cmd = Command::new(program);
        cmd.current_dir(folder)
            .env_clear()
            .arg(PROBE)
            .stdin(Stdio::null())
            .stdout(output.try_clone()?)
            .stderr(Stdio::null());
        #[cfg(windows)]
        for key in ["SYSTEMROOT", "WINDIR"] {
            if let Some(value) = env::var_os(key) {
                cmd.env(key, value);
            }
        }
        let mut child = cmd.spawn().context("could not start staged Jarvis CLI")?;
        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            if let Some(status) = child.try_wait()? {
                ensure!(status.success(), "staged CLI failed its startup check");
                break;
            }
            if Instant::now() >= deadline {
                let _ = child.kill();
                let _ = child.wait();
                bail!("staged CLI startup timed out");
            }
            thread::sleep(Duration::from_millis(15));
        }
        output.seek(SeekFrom::Start(0))?;
        let mut actual = String::new();
        output.take(128).read_to_string(&mut actual)?;
        ensure!(
            actual.trim_end() == self.identity(&m.version, m.build),
            "staged CLI version, build, target or distribution configuration did not match"
        );
        Ok(())
    }
}

pub(crate) struct Download {
    pub envelope: Vec<u8>,
    pub manifest: Manifest,
    pub archive: File,
}

const PROBE: &str = "--jarvis-distribution-probe";

/// Call first in the client main function, before argument parsing, user
/// configuration, sign-in, terminal setup or network activity.
pub fn handle_probe(version: &str) -> bool {
    if env::args_os().skip(1).eq([PROBE]) {
        if let (Ok(origin), Some(build)) = (
            Origin::configured(),
            option_env!("JARVIS_BUILD_NUMBER").and_then(|n| n.parse::<u64>().ok()),
        ) {
            println!("{}", origin.identity(version, build));
        }
        return true;
    }
    false
}
