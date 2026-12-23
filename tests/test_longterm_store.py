"""The long-term memory store: what is kept, found, refused and forgotten (ADR 0040)."""

import contextlib
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest

from jarvis import contract
from jarvis.longterm import store as store_module
from jarvis.longterm.store import (
    HISTORY,
    MAX_ITEMS,
    MAX_TEXT,
    RECALL_CHARS,
    RECALL_ITEMS,
    RECALL_WORDS,
    ChangedError,
    FullError,
    Memory,
    MemoryStore,
    SecretError,
    StoreError,
    looks_secret,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

DAY = 86_400.0
START = 1_800_000_000.0  # 2027-01-15 08:00 UTC


class Clock:
    """A wall clock a test moves."""

    def __init__(self) -> None:
        super().__init__()
        self.now = START

    def __call__(self) -> float:
        return self.now


def _store(tmp_path: Path, clock: Clock | None = None) -> MemoryStore:
    return MemoryStore(tmp_path / "state" / "memory.sqlite", clock=clock or Clock())


def _texts(found: Iterable[Memory]) -> list[str]:
    return [memory.text for memory in found]


# --- keeping -------------------------------------------------------------------------------


def test_a_memory_is_kept_privately_and_read_back_by_another_store(tmp_path: Path) -> None:
    store = _store(tmp_path)

    saved = store.save("The owner's sister is called Ann.")

    path = tmp_path / "state" / "memory.sqlite"
    assert saved.status == "saved"
    assert saved.memory is not None
    assert saved.memory.id == 1
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    again = MemoryStore(path).get(1)  # a restart, or the other front end
    assert again is not None
    assert again.text == "The owner's sister is called Ann."
    assert again.saved == START
    assert not again.outside


def test_nothing_is_made_on_disk_until_something_is_saved(tmp_path: Path) -> None:
    store = _store(tmp_path)

    assert store.count() == 0
    assert store.newest() == []
    assert store.search("sister") == []
    assert store.recall("who is my sister") == []
    assert store.get(1) is None
    assert not (tmp_path / "state").exists()


def test_a_memory_is_one_printable_line(tmp_path: Path) -> None:
    store = _store(tmp_path)

    saved = store.save("  The owner's bike\nis\x1b[31m red.\t ")

    assert saved.memory is not None
    assert saved.memory.text == "The owner's bike is [31m red."


@pytest.mark.parametrize("text", ["", "   ", "\n\t", "x" * (MAX_TEXT + 1)])
def test_an_empty_or_overlong_memory_is_refused(tmp_path: Path, text: str) -> None:
    store = _store(tmp_path)

    with pytest.raises(ValueError, match="memory"):
        store.save(text)
    assert store.count() == 0


def test_ids_are_never_used_again(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    store.forget(1)

    saved = store.save("The owner's car is blue.")

    assert saved.memory is not None
    assert saved.memory.id == 2


def test_the_store_keeps_up_to_a_hundred_thousand_memories() -> None:
    assert store_module.MAX_ITEMS == 100_000


def test_the_store_refuses_one_more_than_it_holds(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory.sqlite", limit=3)
    for word in ("kettle", "ladder", "violin"):
        store.save(f"The owner has a {word}.", separate=True)

    with pytest.raises(FullError):
        store.save("The owner has a canoe.", separate=True)

    assert store.count() == 3
    assert MAX_ITEMS >= 1_000


def test_saving_while_outside_text_was_read_is_marked(tmp_path: Path) -> None:
    store = _store(tmp_path)

    saved = store.save("The bins are collected on Tuesdays.", outside=True)

    assert saved.memory is not None
    assert saved.memory.outside
    again = store.get(saved.memory.id)
    assert again is not None
    assert again.outside


# --- duplicates and corrections ---------------------------------------------------------------


@pytest.mark.parametrize(
    "again",
    [
        "The owner's sister is called Ann.",
        "the owner's  sister is called ann",
        "The Owner's sister is called Ann!",
    ],
)
def test_the_same_memory_twice_is_kept_once(tmp_path: Path, again: str) -> None:
    clock = Clock()
    store = _store(tmp_path, clock)
    store.save("The owner's sister is called Ann.")
    clock.now += 3 * DAY

    saved = store.save(again)

    assert saved.status == "known"
    assert saved.memory is not None
    assert saved.memory.id == 1
    assert store.count() == 1
    assert saved.memory.recalled  # being told again counts as use


def test_a_memory_close_to_one_kept_is_not_added_but_shown(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's sister Ann has her birthday on 3 May.")
    store.save("The owner's bike is red.")

    saved = store.save("The owner's sister Ann has her birthday on 4 May.")

    assert saved.status == "similar"
    assert saved.memory is None
    assert _texts(saved.similar) == ["The owner's sister Ann has her birthday on 3 May."]
    assert store.count() == 2


def test_a_close_memory_is_added_when_both_are_wanted(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's sister Ann has her birthday on 3 May.")

    saved = store.save("The owner's sister Ann has her birthday on 4 May.", separate=True)

    assert saved.status == "saved"
    assert store.count() == 2


def test_memories_that_share_only_their_frame_are_not_close(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's sister is called Ann.")

    saved = store.save("The owner's dog is called Rex.")

    assert saved.status == "saved"
    assert store.count() == 2


def test_a_memory_is_corrected_in_place(tmp_path: Path) -> None:
    clock = Clock()
    store = _store(tmp_path, clock)
    store.save("The owner's sister Ann has her birthday on 3 May.")
    clock.now += DAY

    saved = store.save("The owner's sister Ann has her birthday on 4 May.", replaces=1)

    assert saved.status == "replaced"
    assert saved.memory is not None
    assert saved.memory.id == 1
    assert saved.memory.saved == START
    assert saved.memory.changed == START + DAY
    assert saved.memory.revision == 2
    assert _texts(store.newest()) == ["The owner's sister Ann has her birthday on 4 May."]
    assert store.search("3 May birthday")[0].text.endswith("4 May.")


def test_correcting_a_memory_that_is_gone_or_changed_since_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")

    with pytest.raises(LookupError):
        store.save("The owner's bike is green.", replaces=7)
    with pytest.raises(ChangedError):
        store.save("The owner's bike is green.", replaces=1, revision=4)

    assert _texts(store.newest()) == ["The owner's bike is red."]


def test_a_correction_that_repeats_another_memory_is_refused_as_known(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    store.save("The owner's kettle is copper.")

    saved = store.save("The owner's bike is red.", replaces=2)

    assert saved.status == "known"
    assert saved.memory is not None
    assert saved.memory.id == 1
    assert store.count() == 2


# --- secrets ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "The owner's key is sk-abcdefghijklmnopqrstuvwxyz012345.",
        "The owner's token is ghp_abcdefghijklmnopqrstuvwxyz0123.",
        "-----BEGIN OPENSSH PRIVATE KEY----- b3BlbnNzaC1rZXk",
        "The database is at postgres://admin:hunter2@db.example.org/main.",
        "The backup phrase is 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822c.",
        "The owner's card is 4111 1111 1111 1111.",
        "The owner's card is 4111-1111-1111-1111, expiring soon.",
        "The API key is Zx81kQ0pLm42vNc7Tb93Hj5Rw6Yd8Ef1.",
    ],
)
def test_a_memory_that_holds_a_secret_is_never_stored(tmp_path: Path, text: str) -> None:
    store = _store(tmp_path)

    assert looks_secret(text)
    with pytest.raises(SecretError):
        store.save(text)
    with pytest.raises(SecretError):
        store.save(text, separate=True)

    assert store.count() == 0


def test_a_secret_among_the_topics_is_refused_too(tmp_path: Path) -> None:
    store = _store(tmp_path)

    with pytest.raises(SecretError):
        store.save("The owner has a spare key.", topics=("sk-abcdefghijklmnopqrstuvwxyz012345",))

    assert store.count() == 0


def test_a_correction_that_holds_a_secret_changes_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")

    with pytest.raises(SecretError):
        store.save("The owner's card is 4111 1111 1111 1111.", replaces=1)

    assert _texts(store.newest()) == ["The owner's bike is red."]


@pytest.mark.parametrize(
    "text",
    [
        "The owner's sister is called Ann.",
        "The owner's phone number is 020 7946 0000.",
        "The owner was born on 12 March 1990 in Wolverhampton.",
        "The order number for the desk was 1234 5678 9012 3456.",  # 16 digits, fails the checksum
        "The owner's favourite word is supercalifragilisticexpialidocious.",
        "The router's network is called Greenhouse-5G.",
    ],
)
def test_an_ordinary_memory_is_not_taken_for_a_secret(text: str) -> None:
    assert not looks_secret(text)


# --- forgetting -------------------------------------------------------------------------------


def test_a_forgotten_memory_is_gone_from_the_file(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    store.save("The owner keeps a zanzibarian marmoset.", topics=("quokkapet",))

    gone = store.forget(2)

    path = tmp_path / "state" / "memory.sqlite"
    assert gone.text == "The owner keeps a zanzibarian marmoset."
    assert store.get(2) is None
    assert store.search("marmoset") == []
    assert store.search("quokkapet") == []
    for kept in path.parent.iterdir():  # the database and anything SQLite left beside it
        data = kept.read_bytes().lower()
        assert b"marmoset" not in data, kept.name
        assert b"zanzibarian" not in data, kept.name
        assert b"quokkapet" not in data, kept.name
    assert b"bike" in path.read_bytes()


def test_a_corrected_memorys_old_words_are_gone_from_the_file(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner keeps a zanzibarian marmoset.")

    store.save("The owner keeps a tortoise.", replaces=1)

    data = (tmp_path / "state" / "memory.sqlite").read_bytes().lower()
    assert b"marmoset" not in data
    assert b"tortoise" in data


def test_forgetting_what_is_gone_or_changed_since_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")

    with pytest.raises(LookupError):
        store.forget(9)
    with pytest.raises(ChangedError):
        store.forget(1, revision=2)

    assert store.count() == 1


def test_everything_is_cleared_at_once(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    store.save("The owner keeps a zanzibarian marmoset.")

    assert store.clear() == 2

    assert store.count() == 0
    assert b"marmoset" not in (tmp_path / "state" / "memory.sqlite").read_bytes().lower()


# --- finding ----------------------------------------------------------------------------------


def _family(store: MemoryStore) -> None:
    for text in (
        "The owner's sister is called Ann.",
        "The owner's sister Ann lives in Leeds.",
        "The owner's bike is red.",
        "The owner's dentist is Dr Patel on Mill Road.",
        "The owner's wifi network is called Greenhouse.",
        "The owner prefers window seats on trains.",
        "The owner's car is a blue estate.",
        "The owner's mother's birthday is 9 August.",
        "The owner takes oat milk in coffee.",
        "The owner's landlord is called Mr Okafor.",
    ):
        store.save(text, separate=True)


def test_search_ranks_what_shares_the_rarer_words_first(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _family(store)

    found = store.search("where does the owner's sister live, in Leeds?")

    assert found[0].text == "The owner's sister Ann lives in Leeds."
    assert "The owner's sister is called Ann." in _texts(found)
    assert "The owner's bike is red." not in _texts(found)  # shares only words every memory has


def test_search_reads_past_case_accents_and_a_plural(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's café order is a flat white.")
    store.save("The owner has two bikes.")

    assert _texts(store.search("CAFE")) == ["The owner's café order is a flat white."]
    assert _texts(store.search("bike")) == ["The owner has two bikes."]


def test_search_finds_a_memory_by_its_topics(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(
        "The owner's sister Ann has two children, Mia and Tom.", topics=("kids", "niece", "nephew")
    )
    store.save("The owner's bike is red.")

    found = store.search("what are the kids called")

    assert _texts(found) == ["The owner's sister Ann has two children, Mia and Tom."]
    assert found[0].topics == ("kids", "niece", "nephew")


def test_search_takes_query_marks_as_words_not_as_syntax(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")

    for query in ('bike" OR text:*', "NEAR(bike) AND -red", "bike*", "(((", '"', "col:bike ^ +"):
        assert len(store.search(query)) <= 1


def test_without_words_the_newest_come_first_in_pages(tmp_path: Path) -> None:
    clock = Clock()
    store = _store(tmp_path, clock)
    for word in ("kettle", "ladder", "violin"):
        store.save(f"The owner has a {word}.", separate=True)
        clock.now += DAY

    assert _texts(store.newest(limit=2)) == ["The owner has a violin.", "The owner has a ladder."]
    assert _texts(store.newest(limit=2, offset=2)) == ["The owner has a kettle."]
    assert _texts(store.search("", limit=2)) == _texts(store.newest(limit=2))


# --- recall with a request --------------------------------------------------------------------


def test_recall_gives_only_what_bears_on_the_words(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _family(store)

    assert _texts(store.recall("when is my mother's birthday again")) == [
        "The owner's mother's birthday is 9 August."
    ]
    assert store.recall("pause the music and turn the volume down a bit") == []
    assert store.recall("what is the weather like tomorrow") == []
    assert store.recall("") == []


def test_a_word_most_memories_hold_recalls_none_of_them(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for thing in ("kettle", "ladder", "violin", "canoe", "tent", "lathe", "easel", "anvil"):
        for colour in ("red", "blue", "green"):
            store.save(f"The owner's {colour} {thing} is in the loft.", separate=True)

    assert store.recall("who is the owner of this repository") == []
    assert store.recall("is the loft insulated") == []
    assert _texts(store.recall("where is the green canoe")) == [
        "The owner's green canoe is in the loft."
    ]


def test_recall_is_capped_in_items_and_characters(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for number in range(8):
        store.save(f"The owner's allotment plot {number} grows {'marrows ' * 30}.", separate=True)
    store.save("The owner's bike is red.")

    found = store.recall("what grows on the allotment plot")

    assert 1 <= len(found) <= RECALL_ITEMS
    assert sum(len(memory.text) for memory in found) <= RECALL_CHARS


def test_recall_notes_the_day_each_memory_was_used(tmp_path: Path) -> None:
    clock = Clock()
    store = _store(tmp_path, clock)
    _family(store)

    for _ in range(HISTORY + 4):
        store.recall("when is my mother's birthday")
        store.recall("when is my mother's birthday")  # twice a day counts once
        clock.now += DAY

    kept = store.search("mother birthday")[0]
    assert len(kept.recalled) == HISTORY
    assert kept.recalled == tuple(sorted(kept.recalled))
    assert store.search("bike")[0].recalled == ()


def test_recall_prefers_among_equals_the_memory_used_most_lately(tmp_path: Path) -> None:
    clock = Clock()
    store = _store(tmp_path, clock)
    store.save("The owner's allotment has a shed.", separate=True)
    clock.now += DAY
    store.save("The owner's allotment has a pond.", separate=True)
    clock.now += 30 * DAY
    store.recall("is the shed locked")  # the older one is used
    clock.now += DAY

    found = store.recall("tell me about my allotment")

    assert _texts(found)[0] == "The owner's allotment has a shed."


def test_memories_unused_for_a_while_are_listed_for_review(tmp_path: Path) -> None:
    clock = Clock()
    store = _store(tmp_path, clock)
    store.save("The owner's bike is red.")
    store.save("The owner's mother's birthday is 9 August.")
    clock.now += 200 * DAY
    store.recall("when is my mother's birthday")
    store.save("The owner's car is a blue estate.")

    assert _texts(store.unused(days=180)) == ["The owner's bike is red."]
    assert store.unused(days=365) == []


# --- the file ---------------------------------------------------------------------------------


def test_a_file_others_can_read_or_a_link_is_not_used(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    path = tmp_path / "state" / "memory.sqlite"
    path.chmod(0o644)

    with pytest.raises(StoreError, match="private"):
        store.newest()
    with pytest.raises(StoreError, match="private"):
        store.save("The owner's car is blue.")

    path.chmod(0o600)
    moved = path.with_name("elsewhere.sqlite")
    path.rename(moved)
    path.symlink_to(moved)
    with pytest.raises(StoreError, match="link"):
        store.newest()


def test_a_folder_widened_after_the_first_save_is_made_private_again_on_the_next_open(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    folder = tmp_path / "state"
    folder.chmod(0o755)

    assert [m.text for m in store.newest()] == ["The owner's bike is red."]

    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_a_file_swapped_after_its_check_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    path = tmp_path / "state" / "memory.sqlite"
    other = _store(tmp_path / "other")
    other.save("Planted.")
    planted = tmp_path / "other" / "state" / "memory.sqlite"
    connect = sqlite3.connect

    def swapped(target: str, **kwargs: float | None) -> sqlite3.Connection:
        planted.replace(path)  # between the check and SQLite's open
        return connect(target, timeout=kwargs["timeout"] or 5.0, isolation_level=None, uri=True)

    monkeypatch.setattr(store_module.sqlite3, "connect", swapped)

    with pytest.raises(StoreError, match="changed"):
        store.newest()


@pytest.mark.parametrize("write", [False, True])
def test_another_file_opened_by_a_link_is_not_used_while_another_request_has_the_right_one_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, write: bool
) -> None:
    store, other = _store(tmp_path), _store(tmp_path / "other")
    store.save("The owner's bike is red.")
    other.save("Planted.")
    path, theirs = (root / "state" / "memory.sqlite" for root in (tmp_path, tmp_path / "other"))
    before = theirs.read_bytes()
    connect = sqlite3.connect

    def swapped(target: str, **kwargs: float | None) -> sqlite3.Connection:
        path.rename(aside := path.with_name("aside"))
        path.symlink_to(theirs)
        try:  # SQLite follows the link here, and the name is as it was when it is looked at again
            return connect(target, timeout=kwargs["timeout"] or 5.0, isolation_level=None, uri=True)
        finally:
            path.unlink()
            aside.rename(path)

    with path.open("rb"):  # as another request of the same process holds it
        monkeypatch.setattr(store_module.sqlite3, "connect", swapped)
        with pytest.raises(StoreError, match="changed"):
            store.save("Another fact.") if write else store.newest()
    monkeypatch.undo()
    assert theirs.read_bytes() == before
    assert _texts(store.newest()) == ["The owner's bike is red."]


def test_a_descriptor_another_thread_reuses_during_the_check_is_not_taken_for_a_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another thread's connection can close a descriptor on the memory file and open another
    # file on the same number between reading the descriptor's name and its status.
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    path = tmp_path / "state" / "memory.sqlite"
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("another file")
    theirs = os.open(path, os.O_RDONLY)
    other = os.open(elsewhere, os.O_RDONLY)
    stat_of = Path.stat

    def reused(self: Path, **kwargs: bool) -> os.stat_result:
        if str(self) == f"/proc/self/fd/{theirs}":
            os.dup2(other, theirs)  # closed and opened on another file in one step
        return stat_of(self, **kwargs)

    monkeypatch.setattr(Path, "stat", reused)
    try:
        assert _texts(store.newest()) == ["The owner's bike is red."]
    finally:
        os.close(theirs)
        os.close(other)


@pytest.mark.parametrize("through", ["link", "dots"])
def test_a_file_swapped_after_its_check_is_not_used_through_a_linked_or_dotted_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, through: str
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    base = tmp_path / "link" if through == "link" else real / ".." / "real"
    store = MemoryStore(base / "state" / "memory.sqlite", clock=Clock())
    store.save("The owner's bike is red.")
    other = _store(tmp_path / "other")
    other.save("Planted.")
    planted = tmp_path / "other" / "state" / "memory.sqlite"
    connect = sqlite3.connect

    def swapped(target: str, **kwargs: float | None) -> sqlite3.Connection:
        planted.replace(real / "state" / "memory.sqlite")
        return connect(target, timeout=kwargs["timeout"] or 5.0, isolation_level=None, uri=True)

    monkeypatch.setattr(store_module.sqlite3, "connect", swapped)

    with pytest.raises(StoreError, match="changed"):
        store.newest()


def test_a_file_that_is_not_a_memory_store_is_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "memory.sqlite"
    path.write_text("not a database at all, but long enough to be read as one " * 40)
    path.chmod(0o600)
    before = path.read_bytes()

    with pytest.raises(StoreError):
        MemoryStore(path).newest()
    with pytest.raises(StoreError):
        MemoryStore(path).save("The owner's bike is red.")

    assert path.read_bytes() == before


def test_a_store_written_by_a_newer_jarvis_is_not_touched(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    path = tmp_path / "state" / "memory.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version = 99")
    db.close()

    with pytest.raises(StoreError, match="newer"):
        store.newest()
    with pytest.raises(StoreError, match="newer"):
        store.save("The owner's car is blue.")


def test_two_stores_on_one_file_both_write(tmp_path: Path) -> None:
    path = tmp_path / "memory.sqlite"
    voice, chat = MemoryStore(path), MemoryStore(path)

    voice.save("The owner's bike is red.")
    chat.save("The owner's car is a blue estate.")
    voice.forget(1)

    assert _texts(chat.newest()) == ["The owner's car is a blue estate."]


def test_many_writers_at_once_all_keep_their_memories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_module, "LOCK_WAIT_S", 60.0)  # however busy the computer is
    path = tmp_path / "memory.sqlite"
    MemoryStore(path).save("The owner's bike is red.")  # the file and its tables are there
    writers, each = 6, 5
    start = threading.Barrier(writers)
    failed: list[BaseException] = []

    def write(writer: int) -> None:
        store = MemoryStore(path)  # every front end has its own
        start.wait(timeout=30)
        try:
            for number in range(each):
                store.save(f"Shelf {writer} holds box {number} of screws.", separate=True)
        except BaseException as exc:  # ruff: ignore[catch-exception-or-base-exception] - reported below, in the test
            failed.append(exc)

    threads = [threading.Thread(target=write, args=(writer,)) for writer in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not failed
    kept = MemoryStore(path).newest(100)
    assert len(kept) == writers * each + 1
    assert len({memory.id for memory in kept}) == len(kept)
    assert len({memory.text for memory in kept}) == len(kept)


def test_a_writer_that_cannot_get_the_file_in_time_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    monkeypatch.setattr(store_module, "LOCK_WAIT_S", 0.05)
    other = sqlite3.connect(tmp_path / "state" / "memory.sqlite", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")  # the other front end is in the middle of a change
    try:
        with pytest.raises(StoreError):
            store.save("The owner's car is blue.")
    finally:
        other.execute("ROLLBACK")
        other.close()

    assert _texts(store.newest()) == ["The owner's bike is red."]


# --- review fixes: the mark, the bound text, recall's bounds, the journal ---------------------


def test_a_memory_without_a_word_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)

    for text in (
        "?!",
        "...",
        "- - -",
        "\u2122",
        "\u2026 \u00a9",
    ):  # signs, however they are written
        with pytest.raises(ValueError, match="words"):
            store.save(text)

    assert store.count() == 0


def test_a_correction_keeps_the_mark_while_the_old_topics_stay(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The bins are collected on Tuesdays.", topics=["rubbish"], outside=True)

    saved = store.save("The bins are collected on Fridays.", replaces=1)

    assert saved.memory is not None
    assert saved.memory.topics == ("rubbish",)
    assert saved.memory.outside


def test_a_correction_with_the_same_words_keeps_the_mark(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The bins are collected on Tuesdays.", outside=True)

    saved = store.save("the bins are collected on tuesdays", topics=["rubbish"], replaces=1)

    assert saved.status == "replaced"
    assert saved.memory is not None
    assert saved.memory.outside


def test_a_correction_never_takes_a_mark_the_request_gives(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The bins are collected on Tuesdays.", topics=["rubbish"])

    saved = store.save(
        "The bins are collected on Fridays.", topics=["waste"], outside=True, replaces=1
    )

    assert saved.memory is not None
    assert saved.memory.outside


def test_new_words_and_new_topics_from_a_clean_request_clear_the_mark(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The bins are collected on Tuesdays.", topics=["rubbish"], outside=True)
    store.save("The recycling goes out on Mondays.", outside=True)

    with_topics = store.save("The bins are collected on Fridays.", topics=["waste"], replaces=1)
    without = store.save("The recycling goes out on Thursdays.", replaces=2)

    assert with_topics.memory is not None
    assert with_topics.memory.topics == ("waste",)
    assert not with_topics.memory.outside
    assert without.memory is not None
    assert not without.memory.outside  # it had no topics: nothing of the old text is left


def test_a_correction_can_drop_the_topics(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The bins are collected on Tuesdays.", topics=["rubbish"], outside=True)

    saved = store.save("The bins are collected on Fridays.", topics=[], replaces=1)

    assert saved.memory is not None
    assert saved.memory.topics == ()
    assert not saved.memory.outside
    assert store.search("rubbish") == []


def test_a_change_is_held_to_the_memory_that_was_read(tmp_path: Path) -> None:
    path = tmp_path / "state" / "memory.sqlite"
    seen = _store(tmp_path).save("The owner's bike is red.", topics=["cycling"]).memory
    assert seen is not None
    path.unlink()  # everything was forgotten meanwhile, and another first memory kept
    store = _store(tmp_path)
    store.save("The owner's kettle is copper.")

    with pytest.raises(ChangedError):
        store.forget(1, revision=1, stamp=seen.stamp)
    with pytest.raises(ChangedError):
        store.save("The owner's bike is green.", replaces=1, revision=1, stamp=seen.stamp)

    assert _texts(store.newest()) == ["The owner's kettle is copper."]
    now = store.get(1)
    assert now is not None
    assert store.forget(1, revision=1, stamp=now.stamp).id == 1


def test_the_same_words_kept_anew_with_other_topics_are_another_memory(tmp_path: Path) -> None:
    clock = Clock()
    path = tmp_path / "state" / "memory.sqlite"
    seen = _store(tmp_path, clock).save("The owner's bike is red.", topics=["cycling"]).memory
    assert seen is not None
    path.unlink()
    clock.now += DAY
    store = _store(tmp_path, clock)
    store.save("The owner's bike is red.", topics=["garage"])  # same number, revision and words

    with pytest.raises(ChangedError):
        store.forget(1, revision=1, stamp=seen.stamp)
    with pytest.raises(ChangedError):
        store.save("The owner's bike is green.", replaces=1, revision=1, stamp=seen.stamp)

    kept = store.get(1)
    assert kept is not None
    assert kept.topics == ("garage",)


def test_using_a_memory_does_not_make_it_another(tmp_path: Path) -> None:
    store = _store(tmp_path)
    seen = store.save("The owner's bike is red.").memory
    assert seen is not None

    assert store.recall("what colour is my bike")  # notes the day it was used

    assert store.forget(1, stamp=seen.stamp).id == 1


def test_a_correction_that_gives_an_old_topic_again_keeps_the_mark(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The bins are collected on Tuesdays.", topics=["Rubbish", "bins"], outside=True)

    saved = store.save(
        "The bins are collected on Fridays.", topics=["waste", "rubbish"], replaces=1
    )

    assert saved.memory is not None
    assert saved.memory.topics == ("waste", "rubbish")
    assert saved.memory.outside  # a word saved beside outside text is still there to find it by


def test_recall_looks_up_only_so_many_words_of_a_long_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    looked: list[str] = []
    connect = sqlite3.connect

    def traced(
        path: str, *, timeout: float, isolation_level: None, uri: bool
    ) -> sqlite3.Connection:
        db = connect(path, timeout=timeout, isolation_level=isolation_level, uri=uri)
        # Each word looked up is one read of the index's vocabulary.
        db.set_trace_callback(
            lambda sql: looked.append(sql) if "FROM memory_vocab" in sql else None
        )
        return db

    monkeypatch.setattr(store_module.sqlite3, "connect", traced)

    found = store.recall(" ".join(f"word{number}" for number in range(5_000)) + " bike red")

    assert found == []  # two words in thousands do not bear on it
    assert 0 < len(looked) <= RECALL_WORDS


@pytest.mark.parametrize("noted", [False, True])
def test_recall_does_not_wait_for_a_busy_file_to_note_a_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, noted: bool
) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    if noted:
        store.recall("what colour is my bike")  # today is noted already
    monkeypatch.setattr(store_module, "LOCK_WAIT_S", 30.0)
    other = sqlite3.connect(tmp_path / "state" / "memory.sqlite", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")  # the other front end is in the middle of a change
    found: list[list[Memory]] = []
    reader = threading.Thread(
        target=lambda: found.append(store.recall("what colour is my bike")), daemon=True
    )
    try:
        reader.start()
        reader.join(timeout=10)
        waited = reader.is_alive()
    finally:
        other.execute("ROLLBACK")
        other.close()

    assert not waited
    assert _texts(found[0]) == ["The owner's bike is red."]
    # Unnoted, the day stays so: the request did not wait to write it.
    assert len(store.search("bike")[0].recalled) == int(noted)


def test_recall_gives_what_it_ranked_and_notes_no_use_on_a_memory_corrected_since(
    tmp_path: Path,
) -> None:
    class Meanwhile(Clock):
        """A clock whose first reading after `arm` lets the other front end correct memory 1."""

        armed = False

        @override
        def __call__(self) -> float:
            if self.armed:
                self.armed = False
                _store(tmp_path).save(f"The owner's shed holds {'spades ' * 38}.", replaces=1)
            return self.now

    clock = Meanwhile()
    store = _store(tmp_path, clock)
    store.save("The owner's bike is red.")
    clock.armed = True

    found = store.recall("what colour is my bike")

    # What was read and ranked is what is given: never the words put there after the reading,
    # which were neither ranked nor measured. And those are not noted as used.
    assert _texts(found) == ["The owner's bike is red."]
    corrected = store.get(1)
    assert corrected is not None
    assert "spades" in corrected.text
    assert corrected.recalled == ()


def test_a_store_left_in_another_journal_mode_is_put_back(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    path = tmp_path / "state" / "memory.sqlite"
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
    db.close()

    store.save("The owner's car is blue.")

    db = sqlite3.connect(path)
    mode = db.execute("PRAGMA journal_mode").fetchone()[0]
    db.close()
    assert mode == "delete"
    assert not path.with_name("memory.sqlite-wal").exists()
    assert not path.with_name("memory.sqlite-shm").exists()
    assert store.count() == 2


def test_a_store_another_program_holds_in_another_journal_mode_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    monkeypatch.setattr(store_module, "LOCK_WAIT_S", 0.05)
    other = sqlite3.connect(tmp_path / "state" / "memory.sqlite")
    other.execute("PRAGMA journal_mode = WAL")
    other.execute("SELECT count(*) FROM memories").fetchone()
    try:
        with pytest.raises(StoreError):
            store.save("The owner's car is blue.")
    finally:
        other.close()


# --- many memories: the work of a call does not grow with them -------------------------------


class _CountedCursor(sqlite3.Cursor):
    """A cursor that counts the rows it hands to Python."""

    rows = 0

    @override
    def __next__(self) -> object:
        row = super().__next__()
        _CountedCursor.rows += 1
        return row

    @override
    def fetchone(self) -> object:
        row = super().fetchone()
        _CountedCursor.rows += row is not None
        return row

    @override
    def fetchall(self) -> list[object]:
        rows = super().fetchall()
        _CountedCursor.rows += len(rows)
        return rows


class _CountedConnection(sqlite3.Connection):
    """A connection whose statements run on a counting cursor."""

    @override
    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        return self.cursor(_CountedCursor).execute(sql, parameters)

    @override
    def executemany(self, sql: str, parameters: Any, /) -> sqlite3.Cursor:
        return self.cursor(_CountedCursor).executemany(sql, parameters)


def _count_rows_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Count the rows every statement of the store hands to Python from now on."""
    connect = sqlite3.connect
    _CountedCursor.rows = 0

    def counted(
        path: str, *, timeout: float, isolation_level: None, uri: bool
    ) -> sqlite3.Connection:
        return connect(
            path,
            timeout=timeout,
            isolation_level=isolation_level,
            uri=uri,
            factory=_CountedConnection,
        )

    monkeypatch.setattr(store_module.sqlite3, "connect", counted)


def _herd(tmp_path: Path, size: int, extra: Iterable[str] = ()) -> MemoryStore:
    """Return a store of `size` memories that all hold "zebra", then the `extra` memories.

    They are put in at once, as a long-used store would hold them: each saved a minute after
    the one before it.
    """
    store = MemoryStore(tmp_path / "memory.sqlite", clock=Clock(), limit=10**9)
    store.save("The owner has a zebra number 0.", separate=True)
    db = sqlite3.connect(tmp_path / "memory.sqlite", isolation_level=None)
    try:
        db.execute("BEGIN")
        texts = [f"The owner has a zebra number {number}." for number in range(1, size)]
        texts += list(extra)
        db.executemany(
            "INSERT INTO memories(text, topics, same, saved, changed, outside)"
            " VALUES (?, '', ?, ?, ?, 0)",
            [
                (text, text.casefold(), START + 60 * at, START + 60 * at)
                for at, text in enumerate(texts, 1)
            ],
        )
        db.execute("COMMIT")
    finally:
        db.close()
    return store


def test_a_recall_reads_few_rows_however_many_memories_hold_a_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _herd(tmp_path, 3_000, ["The owner's okapi lives in Zurich."])
    _count_rows_read(monkeypatch)

    found = store.recall("where does the okapi live, is it in Zurich near the zebra")

    assert _texts(found) == ["The owner's okapi lives in Zurich."]
    assert _CountedCursor.rows < 1_000  # not the 3,000 holders of "zebra"


def test_a_search_reads_few_rows_however_many_memories_hold_a_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _herd(tmp_path, 3_000, ["The owner's okapi lives in Zurich."])
    _count_rows_read(monkeypatch)

    found = store.search("okapi zebra")

    assert found[0].text == "The owner's okapi lives in Zurich."
    assert _CountedCursor.rows < 1_000


def test_a_save_reads_few_rows_however_many_memories_hold_a_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _herd(tmp_path, 3_000)
    _count_rows_read(monkeypatch)

    saved = store.save("The owner has a zebra called Stripes.")

    assert saved.status == "saved"
    assert _CountedCursor.rows < 1_000


def test_a_search_reaches_only_so_many_memories(tmp_path: Path) -> None:
    store = _herd(tmp_path, 1_500)

    found = store.search("zebra", limit=10_000)

    assert len(found) == store_module.SEARCH_DEPTH
    assert found[0].text == "The owner has a zebra number 1499."  # the newest first among equals
    assert store.search("zebra", limit=5, offset=store_module.SEARCH_DEPTH) == []


def test_words_too_common_to_read_whole_still_find_the_memory_they_help_to_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _herd(tmp_path, 1_500, ["The owner keeps the okapi papers in Zurich."])
    monkeypatch.setattr(store_module, "SCAN_ROWS", 500)  # 1,500 holders are too many to read
    _count_rows_read(monkeypatch)

    assert _texts(store.recall("zebra okapi Zurich")) == [
        "The owner keeps the okapi papers in Zurich."
    ]
    assert _CountedCursor.rows < 1_000
    assert _texts(store.search("zebra okapi")[:1]) == [
        "The owner keeps the okapi papers in Zurich."
    ]
    # With only the common word, the newest of its holders are the candidates.
    assert [m.text for m in store.search("zebra", limit=2)] == [
        "The owner has a zebra number 1499.",
        "The owner has a zebra number 1498.",
    ]
    assert store.recall("zebra") == []  # a word nearly every memory holds recalls none


def test_a_memory_held_by_two_forms_of_a_word_is_counted_once(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for text in (
        "The owner's bike and bikes are red.",
        "The owner has a violin.",
        "The owner has a kettle.",
        "The owner has a ladder.",
    ):
        store.save(text, separate=True)

    # "bike" and "bikes" are in one memory: it counts as one holder, so the word weighs what a
    # word held by a single memory does, and the memory is recalled by it.
    assert _texts(store.recall("what colour is the bike")) == [
        "The owner's bike and bikes are red."
    ]


# --- the copy made before the first change by the store in Rust -----------------------------------

NAME = "memory.sqlite.jarvis-before-first-change"


def _correct(store: MemoryStore) -> None:
    assert store.save("The owner's bike is blue.", replaces=1).status == "replaced"


CHANGES = {"correct": _correct, "forget": lambda store: store.forget(1), "clear": MemoryStore.clear}


def _dated(file: Path, days: int) -> None:
    when = time.time() + days * DAY
    os.utime(file, (when, when))


def _with_copy(tmp_path: Path) -> tuple[MemoryStore, Path]:
    """A store of one memory, with the copy that the store in Rust leaves of it."""
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    copy = tmp_path / "state" / NAME
    copy.write_bytes((tmp_path / "state" / "memory.sqlite").read_bytes())
    with contextlib.closing(sqlite3.connect(copy)) as db:
        db.execute(f"PRAGMA application_id = {contract.MEMORY['backup_mark']}")
    return store, copy


@pytest.mark.parametrize("change", CHANGES)
def test_the_copy_is_gone_before_the_words_are(
    tmp_path: Path, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Jarvis may end right after the change is there for good."""
    store, copy = _with_copy(tmp_path)
    seen: list[tuple[list[str], bool]] = []
    drop = MemoryStore.drop_copy

    def dropped(self: MemoryStore) -> str:
        left = drop(self)
        seen.append((_texts(_store(tmp_path).newest()), copy.exists()))
        return left

    monkeypatch.setattr(MemoryStore, "drop_copy", dropped)
    CHANGES[change](store)
    assert seen == [(["The owner's bike is red."], False)]


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("kind", ["database", "words", "short", "folder", "link"])
def test_a_file_that_is_no_copy_of_ours_stays_and_is_told(
    tmp_path: Path, change: str, kind: str
) -> None:
    store = _store(tmp_path)
    store.save("The owner's bike is red.")
    data = (tmp_path / "state" / "memory.sqlite").read_bytes()
    own, copy = tmp_path / "own", tmp_path / "state" / NAME
    own.write_bytes({"words": b"My own copy.", "short": data[:90]}.get(kind, data))
    if kind == "folder":
        copy.mkdir()
    elif kind == "link":  # to a copy of another store
        with contextlib.closing(sqlite3.connect(own)) as db:
            db.execute(f"PRAGMA application_id = {contract.MEMORY['backup_mark']}")
        copy.symlink_to(own)
    else:
        copy.write_bytes(own.read_bytes())
    before = own.read_bytes()
    if kind != "link":
        _dated(copy, -31)

    assert store.count() == 1
    store.save("The owner's sister is called Ann.")
    CHANGES[change](store)
    said = store.drop_copy()
    assert (
        said == f"{NAME} is not a copy that Jarvis made, so it was left alone and may still "
        "hold this"
    )
    assert copy.is_symlink() == (kind == "link")
    assert copy.is_dir() if kind == "folder" else copy.read_bytes() == before


@pytest.mark.parametrize(("days", "stays"), [(-29, True), (-31, False), (2, False)])
def test_an_old_copy_goes_by_itself(tmp_path: Path, days: int, *, stays: bool) -> None:
    store, copy = _with_copy(tmp_path)
    _dated(copy, days)
    assert store.count() == 1
    assert copy.exists() == stays


def test_an_empty_copy_was_cut_off_and_goes(tmp_path: Path) -> None:
    store, copy = _with_copy(tmp_path)
    copy.write_bytes(b"")
    assert not store.drop_copy()
    assert not copy.exists()
