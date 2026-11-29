"""Tests for maps_link.py: reading a pasted Google Maps link, and judging the
place it leads to.

Parsing decides which Places call gets paid for, and the short-link expansion
is the one place the server fetches a URL somebody typed -- so the redirect
allowlist gets tests of its own.
"""
import pytest

import maps_link
from maps_link import BadLink, MapsLink, check_eligible, cid_of, parse_link

PLACE_URL = ("https://www.google.com/maps/place/Lilia/@40.7175,-73.9524,17z/data=!3m1!4b1"
             "!4m6!3m5!1s0x89c25961a4a3b6a5:0xe0d9e8a2ba2b0f3b!8m2!3d40.71752!4d-73.95221"
             "!16s%2Fg%2F11b6g5p7xd")


def test_a_place_link_gives_name_cid_and_the_pins_coordinates():
    link = parse_link(PLACE_URL)

    assert link == MapsLink(name="Lilia", cid=0xE0D9E8A2BA2B0F3B, lat=40.71752, lng=-73.95221)


def test_the_name_is_url_decoded():
    link = parse_link("https://www.google.com/maps/place/Joe%27s+Pizza/@40.7,-74.0,17z/"
                      "data=!4m2!3m1!1s0x1:0x2")

    assert link.name == "Joe's Pizza"
    assert (link.lat, link.lng) == (40.7, -74.0)  # no !3d/!4d: the map's centre


def test_a_place_id_link_is_used_as_is():
    assert parse_link("https://www.google.com/maps/place/?q=place_id:ChIJN1t_tDeuEmsRUsoyG83frY4"
                      ) == MapsLink(place_id="ChIJN1t_tDeuEmsRUsoyG83frY4")
    assert parse_link("https://www.google.com/maps/search/?api=1&query=Lilia"
                      "&query_place_id=ChIJabcdefghijk").place_id == "ChIJabcdefghijk"


def test_an_ftid_link_gives_name_and_cid():
    link = parse_link("https://maps.google.com/maps?q=Lilia&ftid=0x89c2:0x10")

    assert (link.name, link.cid) == ("Lilia", 16)


def test_a_link_without_a_scheme_is_accepted():
    assert parse_link(PLACE_URL.removeprefix("https://")).name == "Lilia"


def test_other_google_country_domains_are_accepted():
    assert parse_link(PLACE_URL.replace("www.google.com", "www.google.co.uk")).name == "Lilia"


@pytest.mark.parametrize("raw, reason", [
    ("", "Paste a Google Maps link"),
    ("not a link at all", "isn't a Google Maps link"),
    ("https://example.com/maps/place/Lilia", "isn't a Google Maps link"),
    ("https://google.com.evil.example/maps/place/Lilia", "isn't a Google Maps link"),
    ("ftp://www.google.com/maps/place/Lilia", "doesn't look like a link"),
    ("https://www.google.com/maps/dir/Home/Lilia", "directions link"),
    ("https://www.google.com/maps/@40.7,-73.9,15z", "spot on the map"),
    ("https://www.google.com/maps/search/pizza+near+me/", "spot on the map"),
    ("https://maps.google.com/?q=40.7,-73.9", "spot on the map"),
    ("https://maps.google.com/?cid=12345", "no place name"),
    ("https://www.google.com/maps/place/Lilia" + "x" * 3000, "too long"),
])
def test_unusable_links_say_why(raw, reason):
    with pytest.raises(BadLink, match=reason):
        parse_link(raw)


class _Resp:
    def __init__(self, status_code, location=None):
        self.status_code = status_code
        self.headers = {"Location": location} if location else {}


def _fake_redirects(monkeypatch, hops):
    """Serve `hops` as successive responses; returns the URLs fetched."""
    fetched = []
    replies = iter(hops)

    def _get(url, **kw):
        assert kw["allow_redirects"] is False  # hops are checked by hand
        fetched.append(url)
        return next(replies)

    monkeypatch.setattr(maps_link._session, "get", _get)
    return fetched


def test_a_short_link_is_expanded(monkeypatch):
    fetched = _fake_redirects(monkeypatch, [_Resp(302, PLACE_URL)])

    assert parse_link("https://maps.app.goo.gl/AbC123").name == "Lilia"
    assert fetched == ["https://maps.app.goo.gl/AbC123"]


def test_a_short_link_through_the_consent_page_is_followed(monkeypatch):
    from urllib.parse import quote
    consent = "https://consent.google.com/ml?continue=" + quote(PLACE_URL, safe="")
    _fake_redirects(monkeypatch, [_Resp(302, consent)])

    assert parse_link("https://maps.app.goo.gl/AbC123").cid == 0xE0D9E8A2BA2B0F3B


def test_a_short_link_redirecting_off_google_is_refused(monkeypatch):
    fetched = _fake_redirects(monkeypatch, [_Resp(302, "https://169.254.169.254/latest")])

    with pytest.raises(BadLink, match="doesn't lead to Google Maps"):
        parse_link("https://maps.app.goo.gl/AbC123")
    assert fetched == ["https://maps.app.goo.gl/AbC123"]  # the second hop never ran


def test_a_short_link_redirecting_to_plain_http_is_refused(monkeypatch):
    _fake_redirects(monkeypatch, [_Resp(302, PLACE_URL.replace("https:", "http:"))])

    with pytest.raises(BadLink, match="doesn't lead to Google Maps"):
        parse_link("https://maps.app.goo.gl/AbC123")


def test_a_short_link_over_plain_http_is_not_fetched(monkeypatch):
    fetched = _fake_redirects(monkeypatch, [])

    with pytest.raises(BadLink):
        parse_link("http://maps.app.goo.gl/AbC123")
    assert fetched == []


def test_a_redirect_loop_gives_up(monkeypatch):
    loop = "https://maps.app.goo.gl/again"
    _fake_redirects(monkeypatch, [_Resp(302, loop)] * maps_link.MAX_REDIRECTS)

    with pytest.raises(BadLink, match="too many times"):
        parse_link("https://maps.app.goo.gl/AbC123")


def test_a_dead_short_link_says_so(monkeypatch):
    _fake_redirects(monkeypatch, [_Resp(404)])

    with pytest.raises(BadLink, match="expired"):
        parse_link("https://maps.app.goo.gl/AbC123")


def test_an_unreachable_short_link_is_a_bad_link_not_a_crash(monkeypatch):
    def _boom(*a, **kw):
        raise ConnectionError("down")
    monkeypatch.setattr(maps_link._session, "get", _boom)

    with pytest.raises(BadLink, match="couldn't be opened"):
        parse_link("https://maps.app.goo.gl/AbC123")


def test_a_goo_gl_link_outside_maps_is_not_fetched(monkeypatch):
    fetched = _fake_redirects(monkeypatch, [])

    with pytest.raises(BadLink, match="isn't a Google Maps link"):
        parse_link("https://goo.gl/somethingelse")
    assert fetched == []


def test_cid_of_reads_a_places_maps_uri():
    assert cid_of("https://maps.google.com/?cid=16201197440128717627") == 16201197440128717627
    assert cid_of("https://maps.google.com/?cid=1&g_mp=abc") == 1
    assert cid_of(None) is None
    assert cid_of("https://maps.google.com/") is None


# --- eligibility -------------------------------------------------------

def _candidate(status="OPERATIONAL", types=("restaurant", "food", "point_of_interest"),
               primary_type="restaurant"):
    return {"name": "Lilia", "status": status, "types": list(types),
            "primary_type": primary_type}


@pytest.mark.parametrize("types", [
    ("restaurant",), ("italian_restaurant",), ("cafe",), ("clothing_store",),
    ("ice_cream_shop",), ("supermarket",), ("wine_bar",), ("store", "establishment"),
])
def test_restaurants_and_stores_are_eligible(types):
    assert check_eligible(_candidate(types=types)) is None


def test_a_temporarily_closed_place_is_eligible():
    assert check_eligible(_candidate(status="CLOSED_TEMPORARILY")) is None


def _reason(candidate):
    reason = check_eligible(candidate)
    assert reason is not None
    return reason


def test_a_permanently_closed_place_is_refused():
    assert "permanently closed" in _reason(_candidate(status="CLOSED_PERMANENTLY"))


def test_a_place_with_no_status_is_an_address_not_a_business():
    assert "address or area" in _reason(_candidate(status=None, types=("street_address",)))


def test_a_park_is_refused_with_its_type():
    reason = check_eligible(_candidate(types=("park", "point_of_interest"),
                                       primary_type="national_park"))

    assert reason == ("Lilia is listed as a national park on Google, not a "
                      "restaurant or store.")


def test_a_generic_business_with_no_primary_type_is_refused():
    reason = _reason(_candidate(types=("point_of_interest", "establishment"),
                                primary_type=None))

    assert "isn't listed as a restaurant or store" in reason
