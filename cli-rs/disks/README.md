# jarvis-disks

How healthy the computer's drives say they are: `read` gives each drive's model, size and mounted folders with
what it tells of its wear, spare blocks, errors, temperature, hours and written data. `pc_stats` of
`jarvis-tools` uses it.

- [`health.rs`](src/health.rs): the figures, and from which limit one is a warning.
- [`words.rs`](src/words.rs): how a drive is told of, the same for every system.
- [`linux.rs`](src/linux.rs): asks UDisks over the system bus with `busctl`. It never starts UDisks, reads a drive anew or tests one.

Another system gets a source of its own beside `linux.rs`. Until then `read` says that it cannot tell there.

No serial number may leave a source: not in an answer, an error, a log line or a test. The tests' drives are
made up.
