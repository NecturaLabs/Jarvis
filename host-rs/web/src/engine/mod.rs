//! The server's end of the engine, one request at a time (`engine-seam` in ADR 0073).
//!
//! Python still does this. Only the look-ups of the terminal client call something here: who judges what
//! leaves, and how the model is asked. The rest is built for its tests alone.

#[cfg(test)]
mod calls;
#[cfg(test)]
mod chat;
#[cfg(test)]
mod childlog;
#[cfg(test)]
mod described;
#[cfg(test)]
mod earlier;
#[cfg_attr(
    not(test),
    expect(
        dead_code,
        reason = "the rest is for the engine, which nothing calls yet"
    )
)]
pub mod filter;
#[cfg(test)]
mod lines;
#[cfg_attr(
    not(test),
    expect(
        dead_code,
        reason = "the rest is for the engine, which nothing calls yet"
    )
)]
pub mod model;
#[cfg(test)]
mod network;
#[cfg(test)]
mod outside;
#[cfg(test)]
mod sandbox;
#[cfg(test)]
mod scratch;
#[cfg(test)]
mod seccomp;
#[cfg(test)]
mod shut;
#[cfg(test)]
mod told;
#[cfg(test)]
mod toolbox;
#[cfg(test)]
mod tools;
#[cfg(test)]
mod transcript;
#[cfg(test)]
mod typed;
#[cfg(test)]
mod usrview;
