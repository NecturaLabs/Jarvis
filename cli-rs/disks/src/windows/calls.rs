//! The one call of Windows that Rust's own library does not have.

use std::{fs::File, io, os::windows::io::AsRawHandle as _, ptr::null_mut};

use windows_sys::Win32::System::IO::DeviceIoControl;

/// Asks a drive's driver. What it answers is written to the start of `answer`, and how long it is is returned.
///
/// # Errors
///
/// What Windows says of the call.
pub fn ask(drive: &File, what: u32, question: &[u8], answer: &mut [u8]) -> io::Result<usize> {
    let size = |bytes: &[u8]| u32::try_from(bytes.len()).map_err(io::Error::other);
    let (asked, room, mut written) = (size(question)?, size(answer)?, 0);
    // SAFETY: the handle is open as long as `drive` is borrowed. Both buffers live through the call, which waits
    // for its answer as the file was not opened for overlapped use, and Windows is told how large they are.
    let done = unsafe {
        DeviceIoControl(
            drive.as_raw_handle(),
            what,
            question.as_ptr().cast(),
            asked,
            answer.as_mut_ptr().cast(),
            room,
            &mut written,
            null_mut(),
        )
    };
    if done == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok((written as usize).min(answer.len()))
}
