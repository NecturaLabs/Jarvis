"""Which common Latin-letter language a transcript is in, told by its most frequent small words.

Qwen3-ASR takes the pinned language (`audio.transcribe_languages`) only as a hint: speech that
sounds like French comes out as French words even with English pinned (#117), so a transcript in
Latin letters is checked by what it says. Each language here has its most frequent function words
(articles, pronouns, prepositions, auxiliaries); a word that is also English is no evidence for
another language, so English keeps a wider list (its function words and its most common verbs and
adverbs). These are general-language word lists, the same for everyone: never the owner's phrases
or commands.

A transcript counts as another language only on clear evidence: at least `MIN_WORDS` of that
language's words and not one word of a configured language. English that names a song, a place or
a person in another language ("play La Vie en Rose") keeps its English words and stays English.
"""

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection

MIN_WORDS = 2  # one word is no evidence: a title or a name can hold it

_ENGLISH = """
about above after again against all also always am an and any are around as at away back be
because been before being below between both but by can cannot could did do does doing done down
during each either else enough even ever every few for from further had has have having he her
here hers herself him himself his how however if in into is it its itself just least less let
lets like many may me might mine more most much must my myself never next no nor not now of off
often on once one only or other our ours ourselves out over own please quite rather really
same shall she should since so some something soon still such than thanks thank that the their
theirs them themselves then there these they this those though through till to today tomorrow
tonight too toward under until up upon us very was we well were what whatever when where whether
which while who whom whose why will with within without would yes yet you your yours yourself
okay ok hey hi hello sorry maybe instead
add ask become begin believe bring buy call change check clear close come continue create cut
feel find follow get give go going gonna got happen have hear help hold keep know learn leave
listen look lose make mean meet move need open pay play put read remember run say see seem send
set show sing sit speak stand start stay stop take talk tell think try turn understand use wait
want watch work write
"""
ENGLISH = frozenset(_ENGLISH.split())

_FUNCTION_WORDS: dict[str, str] = {
    "fr": """
        le la les une des du de et ou où je tu il elle nous vous ils elles ce cette ces est sont
        suis pas ne que qui quoi dans pour avec sur au aux mon mes tes ses leur moi toi lui oui
        mais très bien peut fait été être avoir ça voilà peut-être demain
    """,
    "es": """
        el la los las una unos unas del al que qué es está están soy eres por para pero muy como
        cómo yo tú él ella nosotros ellos mi mis tu su sus lo le les se sí también más puede hace
        esto eso esta este algo nada quiero hoy mañana
    """,
    "pt": """
        os um uma uns umas da dos das de em na nos nas ao aos à ou que é são sou está estou não
        sim com por para pra mas muito como eu você ele ela nós eles meu minha seu sua isso isto
        esse essa talvez também mais pode faz tem hoje amanhã
    """,
    "it": """
        il lo la gli le un una uno del della dei delle di da per su è che chi sono sei ma mi ti ci
        si io tu lui lei noi voi loro mio mia tuo suo questo questa quello anche più molto perché
        cosa ho hai forse sì qualcosa oggi domani
    """,
    "de": """
        der das dem des ein eine einen einem und oder ich du sie wir ihr es ist sind nicht
        mit von zu auf für aus bei nach auch noch doch wie wo mein meine dein sein kein keine sehr
        schon bitte ja nein mich dich uns euch ihm ihn habe kann wird vielleicht jetzt heute etwas
    """,
    "nl": """
        de het een en zijn ben niet wel ook maar met van voor naar op bij uit aan om dat dit
        deze wat wie waar hoe ik jij je jou jouw hij zij ze mijn haar ons onze hun heb hebt heeft
        kan wil wilt zal moet misschien nu al nog graag ja nee te toch als vandaag morgen
    """,
}

# A word that is also English tells nothing about another language.
WORDS: dict[str, frozenset[str]] = {
    "en": ENGLISH,
    **{code: frozenset(words.split()) - ENGLISH for code, words in _FUNCTION_WORDS.items()},
}

_WORD = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*")


def words(text: str) -> list[str]:
    """Return the words of `text` in lower case, leaving out a letter alone (an elided "l'")."""
    return [word for word in _WORD.findall(text.casefold()) if len(word) > 1]


def other_language(text: str, heard: Collection[str]) -> str:
    """Return the Latin-letter language `text` is clearly in when it is none of `heard`, else "".

    `heard` are the Latin-letter languages speech is heard in (Voxtype's codes). With one this
    module cannot tell apart from the others (Polish, say), nothing is judged and "" is returned.
    """
    if any(code not in WORDS for code in heard):
        return ""
    said = words(text)
    counts = {code: sum(word in known for word in said) for code, known in WORDS.items()}
    if any(counts[code] for code in heard):
        return ""
    others = [code for code in counts if code not in heard]
    best = max(others, key=counts.__getitem__, default="")
    return best if best and counts[best] >= MIN_WORDS else ""
