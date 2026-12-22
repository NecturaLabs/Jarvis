//! The part of a download that runs inside its sandbox: this program, started again as `bridge`.
//!
//! It reads the job and removes its file, so that the credential in it leaves the disk, carries each
//! connection on the sandbox's own loopback to the proxy's socket, runs the job and ends with it.

use std::{
    collections::HashMap,
    fs, io,
    net::{Shutdown, TcpListener, TcpStream},
    os::unix::net::UnixStream,
    path::Path,
    process::{Command, ExitCode, Stdio},
    thread,
};

use serde::Deserialize;

pub const JOB_FILE: &str = "job.json";

#[derive(Deserialize)]
struct Job {
    argv: Vec<String>,
    env: HashMap<String, String>,
}

/// Runs the job in `folder`, whose programs find the proxy behind `socket` on `port`.
pub fn run(folder: &Path, port: u16, socket: &Path) -> io::Result<ExitCode> {
    let file = folder.join(JOB_FILE);
    let job: Job = serde_json::from_slice(&fs::read(&file)?)?;
    fs::remove_file(&file)?;
    let (program, args) = job.argv.split_first().ok_or(io::ErrorKind::InvalidData)?;
    let listener = TcpListener::bind(("127.0.0.1", port))?;
    let socket = socket.to_owned();
    thread::spawn(move || {
        for client in listener.incoming().flatten() {
            let Ok(proxy) = UnixStream::connect(&socket) else {
                continue;
            };
            let _ = carry(client, proxy);
        }
    });
    let status = Command::new(program)
        .args(args)
        .env_clear()
        .envs(&job.env)
        .current_dir(folder)
        .stdin(Stdio::null())
        .status()?;
    // As a shell says that a signal ended it.
    let code = std::os::unix::process::ExitStatusExt::signal(&status).map(|by| 128 + by);
    let code = code
        .or(status.code())
        .and_then(|code| u8::try_from(code).ok());
    Ok(code.map_or(ExitCode::FAILURE, ExitCode::from))
}

/// Carries bytes both ways, on a thread for each, until each side has ended.
fn carry(client: TcpStream, proxy: UnixStream) -> io::Result<()> {
    let (mut from_client, mut to_client) = (client.try_clone()?, client);
    let (mut from_proxy, mut to_proxy) = (proxy.try_clone()?, proxy);
    thread::Builder::new().spawn(move || {
        let _ = io::copy(&mut from_client, &mut to_proxy);
        let _ = to_proxy.shutdown(Shutdown::Write);
    })?;
    thread::Builder::new().spawn(move || {
        let _ = io::copy(&mut from_proxy, &mut to_client);
        let _ = to_client.shutdown(Shutdown::Both);
    })?;
    Ok(())
}
