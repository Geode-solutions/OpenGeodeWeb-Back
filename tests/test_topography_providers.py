from __future__ import annotations

# Standard library imports
import dataclasses
import urllib.error
import urllib.parse
from datetime import UTC, datetime

# Third party imports
import pytest

# Local application imports
from opengeodeweb_back.basemap import (
    basemap_mesh,
    topography_providers,
    topography_services,
    topography_sources,
)
from opengeodeweb_back.basemap.topography_sources import (
    NoTopographyError,
    TopographyFailedError,
    fetch_heights,
    possible_providers,
)
from tests.cog_helpers import COG_SERVICES, LUXEMBOURG, NEW_ZEALAND, UNITED_STATES
from tests.topography_helpers import (
    CHAMONIX,
    IGN,
    IGN_HOST,
    JAPAN,
    OWN_GRIDS,
    SERVICES,
    Answering,
    FakeServers,
    around,
    downloading,
    fetch_either,
    flat,
    geotiff,
    grid_asked,
    http_error,
    place_of,
    placed,
    slope,
)

# The requests and the decoding are tested whatever the licence of each entry
pytestmark = pytest.mark.usefixtures("every_height_provider_offered")


@pytest.mark.parametrize(
    ("longitude", "latitude"),
    [
        (9.2, 42.2),
        (-61.5, 16.2),
        (-61.0, 14.6),
        (-53.0, 4.0),
        (55.5, -21.1),
        (45.15, -12.8),
        (-56.3, 46.9),
    ],
)
def test_every_french_territory_asks_the_ign(
    servers: FakeServers, longitude: float, latitude: float
) -> None:
    servers.ign = flat(1.0)
    grid = fetch_either(around(longitude, latitude, 1_000.0, 1_000.0), 10)
    assert grid.source == "ign_rge_alti"


def test_every_provider_is_tested() -> None:
    sources = [provider.source for provider in topography_providers.NATIONAL_PROVIDERS]
    assert sources == [
        IGN,
        *(service.source for service in SERVICES),
        *(service.source for service in OWN_GRIDS),
        JAPAN,
        *(service.source for service in COG_SERVICES),
    ]


def test_credits_carry_the_date_of_the_request(answering: Answering) -> None:
    answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    before = datetime.now(UTC)
    estonia = fetch_heights(place_of("maaamet_dtm"), 10, ["maaamet_dtm"]).attribution
    germany = fetch_heights(place_of("mv_dgm"), 10, ["mv_dgm"]).attribution
    days = {f"{before:%Y-%m-%d}", f"{datetime.now(UTC):%Y-%m-%d}"}
    assert estonia.removeprefix("Elevation data ")[:10] in days
    assert germany in {f"© GeoBasis-DE/M-V {day[:4]}, CC BY 4.0 (modified)" for day in days}


@pytest.mark.parametrize(
    ("status", "exportable", "offered"),
    [
        ("verified", True, True),
        ("verified", False, False),
        ("to_check", True, False),
        ("to_check", False, False),
    ],
)
def test_only_verified_and_exportable_providers_are_offered(
    monkeypatch: pytest.MonkeyPatch,
    status: topography_services.Status,
    *,
    exportable: bool,
    offered: bool,
) -> None:
    ign = topography_providers.NATIONAL_PROVIDERS[0]
    entry = dataclasses.replace(ign, source="new", status=status, exportable=exportable)
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (entry,))
    asked: list[str] = []

    def failing(url: str) -> bytes:
        asked.append(url)
        raise http_error(503)

    monkeypatch.setattr(topography_sources, "download", downloading(failing))
    assert bool(possible_providers(CHAMONIX, 10)) is offered
    # Even when named
    with pytest.raises(TopographyFailedError if offered else NoTopographyError):
        fetch_heights(CHAMONIX, 10, ["new"])
    assert bool(asked) is offered


def test_the_czech_credit_gives_the_years_of_the_data(answering: Answering) -> None:
    answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    credit = fetch_heights(place_of("cuzk_dmr5g"), 10, ["cuzk_dmr5g"]).attribution
    assert credit.startswith("ČÚZK, 2009\u20132013; ČÚZK \u2013 on-line, https://www.cuzk.gov.cz/")
    assert str(datetime.now(UTC).year) not in credit


def test_new_zealand_is_credited_as_for_exported_data() -> None:
    (entry,) = (
        provider
        for provider in topography_providers.NATIONAL_PROVIDERS
        if provider.source == NEW_ZEALAND
    )
    assert entry.attribution == (
        "Sourced from the LINZ Data Service and licensed by LINZ, for re-use under the Creative "
        "Commons Attribution 4.0 International licence (modified)"
    )


def test_the_providers_left_to_check() -> None:
    providers = topography_providers.NATIONAL_PROVIDERS
    held = [provider for provider in providers if not provider.is_offered]
    assert [provider.source for provider in held] == [
        "kartverket_nhm",
        "dhmv_dtm",
        "gugik_nmt",
        "brandenburg_dgm1",
        LUXEMBOURG,
    ]
    assert all(provider.status == "to_check" for provider in held)
    # Flanders and Poland wait for a service answering well, and not for their licence
    waiting = [provider.source for provider in held if provider.exportable]
    assert waiting == ["dhmv_dtm", "gugik_nmt"]


def test_credits_say_that_the_heights_are_modified() -> None:
    asking = ("CC BY", "DL-DE", "Licence Ouverte", "PDL", "Public domain (USGS")
    for provider in topography_providers.NATIONAL_PROVIDERS:
        # Only the licence of North Rhine-Westphalia is used without naming a change
        if provider.licence.startswith(asking) and provider.source != "nrw_dgm":
            said = (
                "(modified)",
                "(modified: resampled)",
                "Daten geändert)",
                "Obra derivada de ",
                "を加工して作成",
            )
            assert any(words in provider.attribution for words in said), provider.source


def test_every_provider_says_who_it_is_and_its_licence() -> None:
    for provider in topography_providers.NATIONAL_PROVIDERS:
        assert provider.provider
        assert provider.country.isalpha()
        assert provider.country.isupper()
        assert len(provider.country) == 2
        name, _, address = provider.licence.rpartition(", ")
        assert name
        assert address.startswith("https://")


def test_the_host_is_the_one_asked() -> None:
    hosts = {provider.source: provider.host for provider in topography_providers.NATIONAL_PROVIDERS}
    services = [(item.source, item.address) for item in SERVICES]
    services += [(item.source, item.address) for item in (*OWN_GRIDS, *COG_SERVICES)]
    expected = {source: urllib.parse.urlsplit(address).netloc for source, address in services}
    assert hosts == expected | {IGN: IGN_HOST, JAPAN: "cyberjapandata.gsi.go.jp"}


def test_the_countries_without_equivalent_protection() -> None:
    providers = topography_providers.NATIONAL_PROVIDERS
    outside = [provider for provider in providers if not provider.equivalent_protection]
    assert [provider.source for provider in outside] == [
        "nrcan_hrdem",
        "ga_lidar_5m",
        JAPAN,
        NEW_ZEALAND,
        UNITED_STATES,
    ]


@pytest.mark.parametrize(
    ("side", "listed"), [(28_000.0, False), (8_000.0, False), (7_000.0, True), (2_000.0, True)]
)
def test_switzerland_is_asked_at_basel_once_the_view_is_close(side: float, *, listed: bool) -> None:
    table = {provider.source: provider for provider in topography_providers.NATIONAL_PROVIDERS}
    assert table["swissalti3d"].is_offered
    # Files of 1 km, 64 at most: 28 km is a project of 14 km with its margin
    x, y = 389_000.0, 5_257_000.0
    half = side / 2
    area = basemap_mesh.bounds_to_3857(
        (x - half, y - half, x + half, y + half), topography_providers.UTM_32
    )
    sources = [provider.source for provider in possible_providers(area, 512)]
    assert ("swissalti3d" in sources) is listed
    assert "ign_rge_alti" in sources
