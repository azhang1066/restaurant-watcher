"""Turn a pasted Google Maps link into something Places can look up, and
decide whether the place it names is worth watching.

Used only by the dashboard's add-by-link form (app.add_from_link). Nothing
here calls the Places API: `parse_link()` reads the link (expanding a short link
by following its redirects, which is free), and `check_eligible()` judges a
Places result once app.py has paid for one.

The links Maps hands out come in a few shapes:

    https://maps.app.goo.gl/AbC123                       share link (expanded)
    https://www.google.com/maps/place/Lilia/@40.71,-73.95,17z/data=!...
        !1s0x89c2...:0xe0d9e8a2ba2b0f3b!...!3d40.7175!4d-73.9522
    https://www.google.com/maps/place/?q=place_id:ChIJ...
    https://www.google.com/maps/search/?api=1&query=Lilia&query_place_id=ChIJ...
    https://maps.google.com/maps?q=Lilia&ftid=0x89c2...:0xe0d9...
    https://maps.google.com/?cid=16201197440128717627

A place id is used as-is. Otherwise the second half of the "feature id"
(`0x…:0x…`) is the place's CID, which Places reports back in `googleMapsUri`
(`?cid=…`): app.py searches by the link's name near its coordinates and keeps
only the result whose CID matches, so the match is the link's place rather
than a best guess.

Expanding a short link means the server fetches a URL someone typed, so every
hop is checked against a short allowlist of Google hosts, over HTTPS only,
with redirects followed by hand -- the request can't be steered at anything
else on the network.
"""
import logging
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote_plus, urljoin, urlsplit

from http_session import retrying_session
from statuses import ALL_STATUSES, CLOSED_PERMANENTLY

logger = logging.getLogger(__name__)

# Longest link the form accepts; real share links are well under this.
MAX_LINK_CHARS = 2000

MAX_REDIRECTS = 5
EXPAND_TIMEOUT_SECONDS = 10

_SHORT_HOSTS = frozenset({"maps.app.goo.gl", "goo.gl"})
# google.com, google.co.uk, google.de ... with an optional www./maps. prefix.
_GOOGLE_HOST = re.compile(r"^(?:(?:www|maps)\.)?google\.(?:com?\.)?[a-z]{2,3}$")
# The EU cookie wall a redirect can pass through; the real link is in `continue`.
_CONSENT_HOST = re.compile(r"^consent\.google\.(?:com?\.)?[a-z]{2,3}$")

_FEATURE_ID = re.compile(r"0x[0-9a-f]+:(0x[0-9a-f]+)", re.IGNORECASE)
_PLACE_ID = re.compile(r"^[A-Za-z0-9_-]{10,300}$")
_DATA_LAT = re.compile(r"!3d(-?\d+(?:\.\d+)?)")
_DATA_LNG = re.compile(r"!4d(-?\d+(?:\.\d+)?)")
_AT_COORDS = re.compile(r"@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")

_session = retrying_session(("GET",))


class BadLink(Exception):
    """The link can't be used. The message is the reason, written to be shown
    to the person who pasted it."""


@dataclass(frozen=True)
class MapsLink:
    place_id: str | None = None
    cid: int | None = None
    name: str | None = None
    lat: float | None = None
    lng: float | None = None


def parse_link(raw: str) -> MapsLink:
    """Read a pasted Maps link, expanding a short one. Raises BadLink."""
    url = (raw or "").strip()
    if not url:
        raise BadLink("Paste a Google Maps link to look up.")
    if len(url) > MAX_LINK_CHARS:
        raise BadLink("That link is too long to be a Google Maps link.")
    if "://" not in url:
        url = "https://" + url  # "maps.app.goo.gl/..." pasted without a scheme
    parts = _split(url)
    if _is_short(parts.hostname, parts.path):
        url = _expand(url)
    elif not _is_google(parts.hostname):
        raise BadLink("That isn't a Google Maps link.")
    return _read(url)


def _split(url: str):
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 -- raises on a malformed port
    except ValueError:
        raise BadLink("That doesn't look like a link.") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BadLink("That doesn't look like a link.")
    return parts


def _is_short(host: str | None, path: str) -> bool:
    if host == "maps.app.goo.gl":
        return True
    return host == "goo.gl" and path.startswith("/maps")


def _is_google(host: str | None) -> bool:
    return bool(host and _GOOGLE_HOST.match(host))


def _expand(url: str) -> str:
    """Follow a short link's redirects, one hop at a time, until it lands on a
    Google Maps page. Every hop must be HTTPS to an allowed host."""
    for _ in range(MAX_REDIRECTS):
        parts = _split(url)
        host = parts.hostname
        if parts.scheme != "https" or not (host in _SHORT_HOSTS or _is_google(host)
                                           or (host and _CONSENT_HOST.match(host))):
            logger.warning("Short link redirected off Google: %s", host)
            raise BadLink("That short link doesn't lead to Google Maps.")
        if host and _CONSENT_HOST.match(host):
            target = (parse_qs(parts.query).get("continue") or [""])[0]
            if not target:
                raise BadLink("The short link couldn't be opened. Open it in Maps and "
                              "copy the full address from the browser instead.")
            url = target
            continue
        if _is_google(host):
            return url
        try:
            resp = _session.get(url, allow_redirects=False, timeout=EXPAND_TIMEOUT_SECONDS)
        except Exception:
            logger.exception("Couldn't expand short link %s", url)
            raise BadLink("The short link couldn't be opened just now. Try again, or "
                          "paste the full link from the browser.") from None
        location = resp.headers.get("Location")
        if resp.status_code not in (301, 302, 303, 307, 308) or not location:
            raise BadLink("That short link didn't lead anywhere -- it may have expired.")
        url = urljoin(url, location)
    raise BadLink("That short link redirects too many times.")


def _read(url: str) -> MapsLink:
    parts = _split(url)
    path = unquote_plus(parts.path)
    query = {k: v[0] for k, v in parse_qs(parts.query).items() if v}

    place_id = query.get("query_place_id") or _place_id_from_q(query.get("q", ""))
    if place_id:
        return MapsLink(place_id=place_id)

    if path.startswith("/maps/dir"):
        raise BadLink("That's a directions link, not a place. Open the place itself in "
                      "Maps and share that.")

    name = None
    match = re.match(r"^/maps/place/([^/]+)", path)
    if match and not match.group(1).startswith("@"):
        name = match.group(1).strip() or None
    elif (q := query.get("q", "").strip()) and not q.startswith("place_id:") \
            and not _AT_COORDS.fullmatch("@" + q.replace(" ", "")):
        name = q  # maps?q=Lilia&ftid=...; a bare "lat,lng" is a dropped pin

    cid = _cid(query.get("cid")) or _cid_from_feature(query.get("ftid", "")) \
        or _cid_from_feature(path)
    lat, lng = _coords(path)

    if name is None and cid is None:
        raise BadLink("That link points at a spot on the map or a search, not a "
                      "particular place. Tap the place in Maps, then Share → Copy link.")
    if name is None:
        raise BadLink("That link has no place name in it. In Maps, open the place and "
                      "use Share → Copy link.")
    return MapsLink(cid=cid, name=name[:120], lat=lat, lng=lng)


def _place_id_from_q(q: str) -> str | None:
    if q.startswith("place_id:"):
        candidate = q.removeprefix("place_id:").strip()
        return candidate if _PLACE_ID.match(candidate) else None
    return None


def _cid(value: str | None) -> int | None:
    return int(value) if value and value.isdigit() else None


def _cid_from_feature(text: str) -> int | None:
    match = _FEATURE_ID.search(text)
    if not match:
        return None
    cid = int(match.group(1), 16)
    return cid or None


def _coords(path: str) -> tuple[float | None, float | None]:
    """The place's own pin (!3d/!4d in the data blob) if present, else the
    map's centre (@lat,lng), else nothing."""
    lat, lng = _DATA_LAT.search(path), _DATA_LNG.search(path)
    if lat and lng:
        pair = float(lat.group(1)), float(lng.group(1))
    elif at := _AT_COORDS.search(path):
        pair = float(at.group(1)), float(at.group(2))
    else:
        return None, None
    if -90 <= pair[0] <= 90 and -180 <= pair[1] <= 180:
        return pair
    return None, None


def cid_of(maps_uri: str | None) -> int | None:
    """The CID in a Places `googleMapsUri` ("https://maps.google.com/?cid=123")."""
    if not maps_uri:
        return None
    try:
        query = parse_qs(urlsplit(maps_uri).query)
    except ValueError:
        return None
    return _cid(next(iter(query.get("cid", [])), None))


# --- is it worth watching? -------------------------------------------

# Places types that count as "a restaurant or store", beyond the suffix rule.
_FOOD_AND_RETAIL = frozenset({
    "restaurant", "food", "cafe", "cafeteria", "bar", "pub", "bakery", "deli", "diner",
    "meal_takeaway", "meal_delivery", "food_court", "brewery", "winery", "brewpub",
    "store", "supermarket", "grocery_store", "shopping_mall", "market", "pharmacy",
    "bistro", "gastropub", "pizzeria", "steak_house", "tea_house",
})
_FOOD_AND_RETAIL_SUFFIXES = ("_restaurant", "_store", "_shop", "_bar")


def is_restaurant_or_store(types: list[str]) -> bool:
    return any(t in _FOOD_AND_RETAIL or t.endswith(_FOOD_AND_RETAIL_SUFFIXES)
               for t in types)


def check_eligible(candidate: dict) -> str | None:
    """Why this place can't be tracked, or None if it can.

    `candidate` is a places_client.place_summary() of a lookup that asked for
    businessStatus and types. A temporarily closed place passes: watching it
    is how you'd learn whether it reopens or closes for good.
    """
    name = candidate.get("name") or "That place"
    status = candidate.get("status")
    if status is None or status not in ALL_STATUSES:
        # Only businesses carry a status; a street address or a town doesn't.
        return f"{name} is an address or area on Google, not a business."
    if status == CLOSED_PERMANENTLY:
        return f"Google lists {name} as permanently closed, so there's nothing to watch."
    if not is_restaurant_or_store(candidate.get("types") or []):
        kind = (candidate.get("primary_type") or "").replace("_", " ")
        if kind:
            return f"{name} is listed as a {kind} on Google, not a restaurant or store."
        return f"{name} isn't listed as a restaurant or store on Google."
    return None
