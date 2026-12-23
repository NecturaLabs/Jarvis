"""Countries, states and provinces said as places: which clock and which city they mean."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import httpx
import pytest
from looked_up import look_up, needs_program, ops_on, web_programs

from jarvis import contract
from jarvis.config import Config
from jarvis.operations import OperationError

if TYPE_CHECKING:
    from jarvis.operations import Result

__all__ = ["web_programs"]  # asks the program from here

pytestmark = needs_program

WINTER = datetime(2026, 11, 24, 9, 35, tzinfo=UTC)
SUMMER = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)


class Lookup:
    """Asks for the time of a place, and keeps what the place service was asked."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[dict[str, object]] = []  # by the place service
        self.asked: list[httpx.URL] = []

    def time(self, place: str, now: datetime = WINTER) -> Result:
        """Return what the time tool says."""

        def answer(request: httpx.Request) -> httpx.Response:
            self.asked.append(request.url)
            return httpx.Response(200, json={"results": self.found})

        client = httpx.Client(transport=httpx.MockTransport(answer))
        ops = ops_on(client, Config(), clock=lambda: now, local_zone=UTC)
        return look_up(ops, "time_now", place=place)


@pytest.fixture
def lookup() -> Lookup:
    return Lookup()


# --- countries ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "code"),
    [
        ("South Korea", "KR"),
        ("france", "FR"),
        ("North Korea", "KP"),
        ("the UK", "GB"),
        ("Britain", "GB"),
        ("England", "GB"),
        ("Georgia", "GE"),
        ("Georgia (country)", "GE"),
        ("the country of Georgia", "GE"),
        ("Georgia the country", "GE"),
        ("Côte d'Ivoire", "CI"),  # accents and curly quotes are matched as plain letters
        ("Cote d\u2019Ivoire", "CI"),
        ("Ivory Coast", "CI"),
        ("Réunion", "RE"),
        ("Türkiye", "TR"),
        ("Burma", "MM"),
        ("Swaziland", "SZ"),  # the country, as the place service has it too
        ("Germany", "DE"),  # one clock: Busingen keeps Berlin's time
    ],
)
def test_a_country_with_one_clock_is_told_by_it(lookup: Lookup, said: str, code: str) -> None:
    assert lookup.time(said).text.startswith(f"Time in {said} ({code}): ")
    assert not lookup.asked


@pytest.mark.parametrize(
    "said", ["the United States", "United States", "USA", "the U.S.", "America"]
)
def test_each_us_clock_is_said_once_from_east_to_west(lookup: Lookup, said: str) -> None:
    text = lookup.time(said).text
    assert "on its 6 clocks now" in text
    cities = ["New York", "Chicago", "Denver", "Los Angeles", "Anchorage", "Honolulu"]
    assert _in_order(text, cities)


def test_zones_sharing_a_time_are_said_by_the_main_city_in_summer_too(lookup: Lookup) -> None:
    # Phoenix keeps standard time, so in summer it shows Los Angeles's time, and Adak leaves
    # Honolulu's: the zone kept for each time is still the one people know.
    text = lookup.time("United States", SUMMER).text
    assert "on its 7 clocks now" in text
    cities = ["New York", "Chicago", "Denver", "Los Angeles", "Anchorage", "Adak", "Honolulu"]
    assert _in_order(text, cities)


def _in_order(text: str, cities: list[str]) -> bool:
    at = [text.index(city) for city in cities]
    return at == sorted(at)


@pytest.mark.parametrize(
    ("country", "city"),
    [
        ("Russia", "Moscow"),
        ("Brazil", "Sao Paulo"),
        ("Mexico", "Mexico City"),
        ("Canada", "Vancouver"),
        ("Canada", "Toronto"),
        # Regression: the shortest comment named these clocks by a smaller city of the same time.
        ("Brazil", "Manaus"),
        ("Russia", "Samara"),
        ("Russia", "Novosibirsk"),
    ],
)
def test_a_large_country_names_its_main_cities(lookup: Lookup, country: str, city: str) -> None:
    assert f" in {city}" in lookup.time(country).text


# --- states and provinces -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "city"),
    [
        ("Texas", "Houston"),
        ("texas", "Houston"),
        ("the state of Texas", "Houston"),
        ("Texas, USA", "Houston"),
        ("New York State", "New York"),
        ("Ontario", "Toronto"),
        ("Ontario, Canada", "Toronto"),
        ("Quebec province", "Montreal"),
        ("Victoria state", "Melbourne"),
        ("Victoria, Australia", "Melbourne"),
        ("Georgia state", "Atlanta"),
        ("Georgia, US", "Atlanta"),
        ("the state of Washington", "Seattle"),
        ("Washington State", "Seattle"),
        # Regression: the trailing "territory" of the name itself was taken as a qualifier.
        ("Northern Territory", "Darwin"),
        ("the territory of Northern Territory", "Darwin"),
        ("Missouri", "St. Louis"),
        ("the Australian Capital Territory", "Canberra"),
        ("Yukon Territory", "Whitehorse"),
        ("the province of Quebec", "Montreal"),
    ],
)
def test_a_region_is_found_by_the_ways_people_say_it(lookup: Lookup, said: str, city: str) -> None:
    text = lookup.time(said).text
    assert f", at {city}): " in text
    assert "was meant" not in text  # there is no other reading
    assert not lookup.asked


@pytest.mark.parametrize(
    "said",
    [
        "Washington",  # the capital
        "Quebec",  # Quebec City's own name
        "Victoria",  # British Columbia's capital, the Seychelles' capital, Hong Kong's harbour
        "Washington, D.C.",
        "Houston",
        "Paris",
        "Texas, Canada",  # no such province
        "Ontario, Australia",
        "Tokyo",
        "Atlantis",
        "Korea",  # two countries share it
        "Virgin Islands",
    ],
)
def test_any_other_name_is_left_to_the_place_service(lookup: Lookup, said: str) -> None:
    with pytest.raises(OperationError, match="was found"):
        lookup.time(said)
    assert len(lookup.asked) == 1


def test_every_region_has_a_real_zone_and_a_point_in_its_hemisphere() -> None:
    regions = contract.WEB["regions"]["rows"]
    assert len(regions) > 70
    for name, country, _city, latitude, longitude, zone in regions:
        ZoneInfo(zone)  # raises for a zone the database does not know
        north = country != "AU"
        assert (latitude > 0) is north, name
        assert longitude < 0 if north else longitude > 0, name


@pytest.mark.parametrize(
    ("said", "meant"),
    [
        ("Georgia", "US state was meant: 4:35 AM (at Atlanta)"),
        ("Washington", "US state was meant: 1:35 AM (at Seattle)"),
        ("quebec", "Canadian province was meant: 4:35 AM (at Montreal)"),
        ("Victoria", "Australian state was meant: 8:35 PM (at Melbourne)"),
    ],
)
def test_a_plain_name_shared_with_a_region_offers_the_region_too(
    lookup: Lookup, said: str, meant: str
) -> None:
    lookup.found = [
        {"latitude": 1.0, "longitude": 2.0, "timezone": "Europe/Paris", "country_code": "FR"}
    ]
    assert f"If the {meant}" in lookup.time(said).text
    assert "was meant" not in lookup.time("Texas").text
