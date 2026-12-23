//! The tools of Spotify that the contract has, against those this library does.

use jarvis_operations::names;
use jarvis_tools_spotify::Spotify;

#[test]
fn every_tool_the_contract_has_is_done_here() {
    let mut music = names()
        .filter(|name| name.starts_with("spotify_"))
        .peekable();
    assert!(music.peek().is_some());
    for name in music {
        assert!(Spotify::knows(name), "{name}");
    }
}
