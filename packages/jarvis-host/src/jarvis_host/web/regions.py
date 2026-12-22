"""States, provinces and territories said as places, each answered at its main city.

The geocoder finds places by name, not regions: its best "Texas" is a village in Mexico, its best
"California" a town in Colombia, its best "Ontario" a city in California. A region the owner names
is answered here instead, at its main city (the centre of its largest metropolitan area) and in
that city's time zone, so its time needs nothing from the network and its weather is the forecast
for that city. A region with several time zones gets its main city's.

Four names are a region only with a word that says so ("Georgia state", "Georgia, US",
"Washington state", "the province of Quebec", "Victoria, Australia"): plain "Georgia" is the
country, and plain "Washington", "Quebec" and "Victoria" are left to the geocoder, which finds
the capital, Quebec City and a city called Victoria.
"""

import re
from dataclasses import dataclass

from jarvis import contract
from jarvis_host.web.zones import bare


@dataclass(frozen=True, slots=True)
class Region:
    """A state, province or territory: its country's ISO code, and its main city's place."""

    name: str
    country: str
    city: str
    latitude: float
    longitude: float
    zone: str


# Name, country, main city, its latitude and longitude, and its IANA time zone.
_REGIONS = contract.WEB["regions"]
_ROWS: list[tuple[str, str, str, float, float, str]] = _REGIONS["rows"]
_BY_NAME = {bare(row[0]): Region(*row) for row in _ROWS}
_COUNTRY_WORDS: dict[str, list[str]] = _REGIONS["countries"]
# Said alone, these name something else first: the country Georgia, the capital Washington, Quebec
# City and the cities called Victoria (British Columbia's capital, the Seychelles' capital).
_NEEDS_A_WORD: frozenset[str] = frozenset(_REGIONS["need_a_word"])
_OF = re.compile(r"^(?:state|province|territory) of ")
_KIND = re.compile(
    r"^(?:(?:state|province|territory) of )?(?P<name>.+?)(?: (?:state|province|territory))?$"
)


_KINDS: dict[str, str] = _REGIONS["kinds"]


def also_meant(place: str) -> Region | None:
    """Return the region a name said alone may also mean ("Georgia": the US state), or None.

    The plain name is answered as the country or the geocoder's place; this is the other reading,
    for the caller to offer beside it, since the model passes "the state of Georgia" as "Georgia".
    """
    name = bare(place)
    return _BY_NAME[name] if name in _NEEDS_A_WORD else None


def kind_of(region: Region) -> str:
    """Return what a region is called: "US state", "Canadian province", "Australian state"."""
    return _KINDS[region.country]


def find_region(place: str) -> Region | None:
    """Return the state, province or territory `place` names, or None for anything else.

    It may carry the word for what it is ("the state of Texas", "Ontario province") or its
    country ("Florida, US", "Victoria Australia").
    """
    said = bare(place)
    kind = _KIND.fullmatch(said)
    stripped = kind["name"] if kind else said
    # The name as said first: "territory" in "Northern Territory" is part of the name.
    for name in dict.fromkeys((said, _OF.sub("", said), stripped)):
        region = _BY_NAME.get(name)
        if region is not None:
            return None if name == said and name in _NEEDS_A_WORD else region
    for code, words in _COUNTRY_WORDS.items():
        for word in words:
            if stripped.endswith(f" {word}"):
                found = _BY_NAME.get(stripped.removesuffix(f" {word}"))
                if found is not None and found.country == code:
                    return found
    return None
