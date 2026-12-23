"""Grammar words that say nothing about what a memory or a request is about.

Long-term memory is found by the words a request shares with it (`store`). "The", "is" and
"my" are in nearly every sentence, so sharing one is no sign that a memory bears on a request,
and a store with a handful of memories has too few to learn that from its own counts. These
lists take such words out of the comparison, as a search index does. English always counts
(memories are written in it by default); the language replies are in adds its own, for the
languages whose words the index can tell apart. A list is used only with its language, since one
language's grammar word is another's name ("mia", "son", "ella").

The lists are in `contracts/memory.json`, which the terminal client reads too. They weigh words
when memories are ranked and nothing else: no request is read, routed or answered by them, and
which tool a request needs stays the model's choice (ADR 0013). A word that is also a common name
("will", "may", "mark") is left out, so a person is still found.
"""

from typing import Final

from jarvis.contract import MEMORY

# As the index keeps words: lower case, accents folded away.
ENGLISH: Final = frozenset(MEMORY["grammar"]["en"].split())
_LISTS: Final = {code: ENGLISH.union(words.split()) for code, words in MEMORY["grammar"].items()}


def grammar_words(language: str = "") -> frozenset[str]:
    """Return the grammar words left out of ranking when replies are in `language` ("": English)."""
    return _LISTS.get(language, ENGLISH)
