//! The model server, asked for one request: the connection to it, a question and its answer, and the
//! calls of a request one after the other.

pub mod asks;
pub mod calls;
pub mod client;
pub mod server;
pub mod spent;
#[cfg(any(test, feature = "stand"))]
pub mod stand;
mod trust;
