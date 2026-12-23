//! Standard input and output for the protocol alone.

use std::{fs::File, io};

use rustix::{
    io::fcntl_dupfd_cloexec,
    stdio::{dup2_stdin, dup2_stdout, stderr, stdin, stdout},
};

/// Private copies of standard input and output. After this descriptor 0 reads nothing and descriptor 1
/// is the error output, so a program that a tool starts can neither take lines of the protocol nor
/// write into it.
pub fn claim() -> io::Result<(File, File)> {
    // Above the three that every program has.
    let source = fcntl_dupfd_cloexec(stdin(), 3)?;
    let out = fcntl_dupfd_cloexec(stdout(), 3)?;
    dup2_stdin(File::open("/dev/null")?)?;
    dup2_stdout(stderr())?;
    Ok((source.into(), out.into()))
}
