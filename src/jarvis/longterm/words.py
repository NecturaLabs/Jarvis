"""Grammar words that say nothing about what a memory or a request is about.

Long-term memory is found by the words a request shares with it (`store`). "The", "is" and
"my" are in nearly every sentence, so sharing one is no sign that a memory bears on a request,
and a store with a handful of memories has too few to learn that from its own counts. These
lists take such words out of the comparison, as a search index does. English always counts
(memories are written in it by default); the language replies are in adds its own, for the
languages whose words the index can tell apart. A list is used only with its language, since one
language's grammar word is another's name ("mia", "son", "ella").

They weigh words when memories are ranked and nothing else: no request is read, routed or
answered by them, and which tool a request needs stays the model's choice (ADR 0013). A word
that is also a common name ("will", "may", "mark") is left out, so a person is still found.
"""

_ENGLISH = """
a about after again all also am an and any are as at be because been before being but by can
could did do does doing don down for from had has have having he her here hers him his how i if
in into is it its just me more most my no nor not now of off on once only or other our ours out
over own s same she should so some such t than that the their theirs them then there these they
this those through to too under until up us very was we were what when where which while who
whom why with would you your yours
"""
_BY_LANGUAGE = {
    "es": """
al algo como con cual cuando de del donde el ella ellas ellos en era eres es esa ese eso esta
estas este esto estos fue ha han hay la las le les lo los me mi mis muy ni nos o para pero por
que quien se ser si sin sobre son su sus te tu tus un una uno unos y ya yo
""",
    "fr": """
au aux avec ce ces cette comme dans de des du elle elles en est et il ils je la le les leur
leurs lui ma mais me mes moi mon ne nos notre nous on ou par pas pour qu que qui sa se ses si
son sont sur ta te tes toi ton tu un une vos votre vous y
""",
    "it": """
ad al alla alle anche che chi ci come con cui da dal dalla dei del della delle di dove ed era
gli ha hanno ho il in io la le lei lo loro lui ma mi mia mie miei mio ne nei nel nella non o
per piu quale quando se sei si sono su sua sue suo tra tu tua tuo un una uno
""",
    "pt-br": """
ao aos as com como da das de dela dele do dos ela elas ele eles em era essa esse esta este eu
foi ha isso isto ja la lhe mais mas me meu meus minha minhas na nas nem no nos num numa o os ou
para pela pelo por qual quando que quem se sem ser seu seus sua suas tambem te tem teu tua um
uma voce
""",
}

# As the index keeps words: lower case, accents folded away.
ENGLISH = frozenset(_ENGLISH.split())
_LISTS = {code: ENGLISH | frozenset(words.split()) for code, words in _BY_LANGUAGE.items()}


def grammar_words(language: str = "") -> frozenset[str]:
    """Return the grammar words left out of ranking when replies are in `language` ("": English)."""
    return _LISTS.get(language, ENGLISH)
