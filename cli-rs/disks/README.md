# jarvis-disks

How healthy the computer's drives say they are: `read` gives each drive's model, size and mounted folders with
what it tells of its wear, spare blocks, errors, temperature, hours and written data. `pc_stats` of
`jarvis-tools` and `disk_health` of the terminal client use it.

- [`health.rs`](src/health.rs): the figures, and from which limit one is a warning.
- [`words.rs`](src/words.rs): how a drive is told of, the same for every system.
- [`report.rs`](src/report.rs): the whole answer, for a program that runs where the drives are.
- [`linux.rs`](src/linux.rs): asks UDisks over the system bus with `busctl`. It never starts UDisks, reads a drive anew or tests one.
- [`macos.rs`](src/macos.rs): reads the lists of `diskutil`.
- [`windows.rs`](src/windows.rs): asks the drivers. The one call that needs `unsafe` is in [`calls.rs`](src/windows/calls.rs).
- [`nvme.rs`](src/nvme.rs), [`ata.rs`](src/ata.rs): what the health log of NVMe and the attributes of SATA mean.

No source needs an administrator or asks for one. What each system tells any user:

| Drive | Linux | Windows | macOS |
|---|---|---|---|
| Internal NVMe | The health log, if UDisks runs | The health log | The health log |
| SATA | The attributes, if UDisks runs | Whether it fails, and the attributes when Windows gives them, without their limits | Whether it fails |
| USB, RAID, virtual | Mostly nothing | Mostly nothing | Mostly nothing |

What is not told is said to be unknown. A drive that is silent, gave no answer, or gave only a part of its figures is
never counted among those that report no problem. The figures are of now on Windows and macOS. UDisks keeps them, so on
Linux they may be older, and `age` says how old. On another system it
says that it cannot tell.

The answers of all three systems are read in tests on every system, from made-up ones. [One test](tests/here.rs) asks the real
computer that runs it and prints nothing of it.

No serial number may leave a source: not in an answer, an error, a log line or a test. The tests' drives are
made up.
