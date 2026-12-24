//! What Jarvis Web needs before it serves (ADR 0070): `jarvis-web serve` reads its options, the
//! settings and the credentials here, makes the tables and the certificate, and binds its address.
//!
//! What is wrong is said in one line, and nothing is served then: a site that starts with less than it
//! was asked for could be open to people it should turn away.

mod certificate;
pub mod options;
mod told;

use std::{
    io::ErrorKind,
    net::{Ipv4Addr, TcpListener, UdpSocket},
    os::fd::OwnedFd,
    path::{Path, PathBuf},
};

use jarvis_line::{LINE, filled};
use jarvis_logs::LogFiles;
use jarvis_services::{
    Mode, Place, Strata, keys,
    programs::{self, Digests, Unusable},
};
use jarvis_settings::folders::Folders;
use serde_json::Value;

use crate::{
    options::{Certificate, Options},
    told::Known,
};
pub use told::AUTHORITIES;

const PROGRAM: &str = "jarvis-web";
/// What answers the requests, each in a sandbox of its own.
const ENGINE: &str = "jarvis-engine";

/// A sentence of `webchat` in `contracts/jarvisctl.json`.
pub fn said(name: &str, about: &[(&str, &str)]) -> String {
    filled(&LINE.webchat[name], about)
}

/// Why nothing is served: what is said, and the exit code.
#[derive(Debug, PartialEq)]
pub struct Stop {
    pub said: String,
    /// 2 for what stays wrong until the user changes it, 1 for the rest.
    pub code: u8,
}

impl Stop {
    fn new(why: &str, code: u8) -> Self {
        Self {
            said: said("wrong", &[("why", why)]),
            code,
        }
    }

    fn wrong(why: &str) -> Self {
        Self::new(why, 2)
    }

    fn failed(name: &str, file: &Path, why: &str) -> Self {
        let file = file.display().to_string();
        Self::new(&said(name, &[("file", &file), ("why", why)]), 1)
    }
}

/// A site that is ready to serve.
pub struct Site {
    /// What the server knows of it, with the secrets of its providers and of the model server.
    pub hello: Value,
    /// Its address: TCP, and UDP with a certificate.
    pub sockets: Vec<OwnedFd>,
    /// What is said once it serves.
    pub listening: String,
    /// The folder with a folder for each account.
    pub profiles: PathBuf,
    /// The program that answers the requests, where accounts have workspaces.
    engine: Option<PathBuf>,
    /// Where what it does is logged, by the settings.
    pub logs: LogFiles,
    /// The options of the Python process behind it.
    pub behind: Vec<String>,
}

impl Site {
    /// Why no request is answered, though the site is served: with the name of the program.
    pub fn answers_nobody(&self) -> Option<(&'static str, Unusable)> {
        let protocol = told::protocol(ENGINE);
        let why = programs::problem(self.engine.as_ref()?, ENGINE, protocol, &mut Digests::new());
        why.map(|why| (ENGINE, why))
    }
}

/// What was read of a site.
pub struct Read {
    pub hello: Value,
    pub logs: LogFiles,
    engine: PathBuf,
}

/// Reads what a site is served with. Nothing is made and nothing bound yet.
///
/// # Errors
///
/// What is asked for cannot be served.
pub fn read(options: &Options, python: &Path) -> Result<Read, Stop> {
    let tls = match &options.certificate {
        Certificate::None => None,
        Certificate::Files { chain, key } => Some((chain.clone(), key.clone())),
        Certificate::Own => {
            let folder = options.state.join("tls");
            Some((folder.join("cert.pem"), folder.join("key.pem")))
        }
    };
    let place = Place::chosen(python).ok_or_else(|| Stop::wrong(&said("no_place", &[])))?;
    let settings = place
        .settings()
        .map_err(|refused| Stop::wrong(&refused.0))?;
    // As its lines are called when Python writes them down.
    let logs = LogFiles::open(Path::new(&place.state), PROGRAM, Some(&settings));
    let values = settings.values;
    let defaults = Folders::of_user().and_then(|folders| jarvis_settings::parse("", &folders).ok());
    let defaults = defaults.ok_or_else(|| Stop::wrong(&said("no_place", &[])))?;
    let client = values["spotify"]["client_id"].as_str().unwrap_or_default();
    if options.spotify && (client.is_empty() || !options.has_accounts()) {
        return Err(Stop::wrong(&said("spotify", &[])));
    }
    let strata = Strata::of(&values, Mode::Normal);
    let key = match keys::read(&strata, &place) {
        // Which says what helps.
        Err(why) if why.kind() == ErrorKind::PermissionDenied => {
            return Err(Stop::wrong(&why.to_string()));
        }
        key => key.ok().flatten(),
    };
    let key = key.ok_or_else(|| Stop::wrong(&said("no_key", &[])))?;
    let known = Known {
        options,
        place: &place,
        values: &values,
        defaults: &defaults.values,
        key: &key,
    };
    let set = values["webchat"]["engine_program"].as_str();
    Ok(Read {
        hello: known.told(tls.as_ref())?,
        logs,
        engine: programs::place(
            &told::checkout(&place),
            place.home(),
            ENGINE,
            set.unwrap_or_default(),
        ),
    })
}

/// Makes what a site keeps and binds its address.
///
/// # Errors
///
/// What is asked for cannot be served, or a file or the address cannot be had.
pub fn open(options: &Options, python: &Path) -> Result<Site, Stop> {
    let Read {
        hello,
        logs,
        engine,
    } = read(options, python)?;
    if let Certificate::Files { chain, key } = &options.certificate {
        certificate::given(chain, key).map_err(|why| {
            let [chain, key] = [chain, key].map(|file| file.display().to_string());
            let about = [("chain", &*chain), ("key", &key), ("why", &why.to_string())];
            Stop::wrong(&said("no_https", &about))
        })?;
    }
    // The address first: while another server has it, that one also has the files.
    let sockets = bind(options)?;
    if options.certificate == Certificate::Own {
        let folder = options.state.join("tls");
        certificate::own(&folder, told::site_host(options))
            .map_err(|why| Stop::failed("no_certificate", &folder, &why.to_string()))?;
    }
    jarvis_accounts::prepare(&options.state, options.has_accounts())
        .map_err(|(file, why)| Stop::failed("no_tables", &file, &format!("{why:#}")))?;
    let protocols = match options.certificate {
        Certificate::None => String::new(),
        _ => said("protocols", &[]),
    };
    let about = [("origin", &*options.origin), ("protocols", &protocols)];
    Ok(Site {
        hello,
        sockets,
        listening: said("listening", &about),
        profiles: options.state.join("profiles"),
        engine: options.has_workspaces.then_some(engine),
        logs,
        behind: options.behind.clone(),
    })
}

/// Only this PC reaches the address: a tunnel or a proxy brings the rest.
fn bind(options: &Options) -> Result<Vec<OwnedFd>, Stop> {
    let address = (Ipv4Addr::LOCALHOST, options.port);
    let taken = |why: std::io::Error| {
        let about = [("address", &*options.loopback), ("why", &why.to_string())];
        Stop::new(&said("no_address", &about), 1)
    };
    let mut sockets = vec![TcpListener::bind(address).map_err(taken)?.into()];
    if options.certificate != Certificate::None {
        sockets.push(UdpSocket::bind(address).map_err(taken)?.into());
    }
    Ok(sockets)
}
