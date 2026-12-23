//! Reminders and scheduled requests: when they are due, and how that is said.
//!
//! [`times::plan`] makes a job of what was asked for and [`times::following`] says when it is due again.
//! Nothing here reads a clock or the time zone by itself: both are given.

mod facts;
pub mod job;
pub mod memory;
pub mod store;
pub mod times;
pub mod tools;
pub mod words;
