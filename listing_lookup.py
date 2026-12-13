import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from bookmyshow import SEATS_SITE, PublishedData, bookmyshow_city_matches, cinema_link
from ticket_sources import DISTRICT_SITE, ListingData, SourceError, district_movie_link, json_field, match_key, official_link, read_url


BOOKMYSHOW_SHOW = re.compile(
    r'/movies/[a-z0-9-]+/seat-layout/ET[0-9]+/([a-z0-9]+)/[0-9]+/[0-9]{8}/?', re.I | re.ASCII,
)
BOOKMYSHOW_CINEMA = re.compile(r'/cinemas/[^/]+/[^/]+/buytickets/([a-z0-9]+)(?:/[0-9]{8})?/?', re.I | re.ASCII)
SEATS_SHOW = re.compile(r'/([a-z0-9-]+)/show/([a-z0-9]+)/[0-9]+/?', re.I | re.ASCII)
BOOKMYSHOW_THEATRE_ALIASES = {
    ('rajahmundry', 'gatr'): {'geethacinemas', 'geetacinemas', 'geethaapsara', 'geetaapsara',
                             'geethaapsaratheatre', 'geetaapsaratheatre'},
}


@dataclass(frozen=True)
class Listing:
    code: str
    name: str
    url: str
    city: str


class PageLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = set()

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            href = dict(attrs).get('href')
            if href:
                self.links.add(href)


def bookmyshow_listings(html, city):
    document = PublishedData()
    try:
        document.feed(html)
        entries = json_field(document.snapshot(f'/api/venues?city={city}'), 'data')
    except (TypeError, ValueError, RecursionError):
        raise SourceError('The cinema directory could not be read.') from None
    if not isinstance(entries, list):
        return ()
    names = {}
    for entry in entries:
        code = json_field(entry, 'codes', 'bookmyshow')
        if not code and json_field(entry, 'source') == 'bookmyshow':
            code = json_field(entry, 'venue_code')
        name = json_field(entry, 'name')
        if isinstance(code, str) and isinstance(name, str):
            names[code.casefold()] = name
    page = PageLinks()
    page.feed(html)
    listings = {}
    for href in sorted(page.links):
        url = urljoin(SEATS_SITE, href)
        cinema = cinema_link(url, city)
        if cinema:
            path, _, venue = cinema
            code = venue.casefold()
            if code in names:
                listings[code] = Listing(code, names[code], SEATS_SITE + path, city)
    return tuple(listings.values())


def district_listings(html, city):
    page = ListingData()
    page.feed(html)
    listings = {}
    for document in page.documents:
        entries = document.get('itemListElement')
        if document.get('@type') != 'ItemList' or not isinstance(entries, list):
            continue
        for entry in entries:
            item = json_field(entry, 'item')
            url, name = json_field(item, 'url'), json_field(item, 'name')
            if json_field(item, '@type') != 'Movie' or not isinstance(name, str) or not district_movie_link(url, city):
                continue
            path = urlsplit(url).path.rstrip('/')
            code = path.rsplit('-', 1)[1].lower()
            listings[code] = Listing(code, name, DISTRICT_SITE + path, city)
    return tuple(listings.values())


@lru_cache(maxsize=32)
def listing_directory(platform, city, _period):
    if not city:
        return ()
    region = quote(city, safe='')
    url = (f'{SEATS_SITE}/{region}/cinemas' if platform == 'bms'
           else f'{DISTRICT_SITE}/movies/{region}-movie-tickets')
    try:
        html = read_url(url, 'text/html').decode('utf-8', errors='replace')
    except SourceError as error:
        if error.status == 404 and not error.retry_after:
            return ()
        raise
    parse_listings = bookmyshow_listings if platform == 'bms' else district_listings
    return parse_listings(html, city)


def show_link_code(platform, city, url):
    if len(url) > 1200 or any(char.isspace() for char in url):
        return ''
    try:
        parts = urlsplit(url)
    except ValueError:
        return ''
    if platform == 'bms':
        cinema = cinema_link(url, city)
        if cinema:
            return cinema[2].lower()
        if official_link('bms', url):
            match = BOOKMYSHOW_SHOW.fullmatch(parts.path) or BOOKMYSHOW_CINEMA.fullmatch(parts.path)
            return match[1].lower() if match else ''
        if parts.scheme == 'https' and parts.netloc == 'seats.movie':
            match = SEATS_SHOW.fullmatch(parts.path)
            if match and bookmyshow_city_matches(city, match[1]):
                return match[2].lower()
    if platform == 'district' and official_link('district', url):
        if district_movie_link(url, city):
            return parts.path.rstrip('/').rsplit('-', 1)[1].lower()
        if parts.path.startswith('/movies/seat-layout/'):
            movie_id = parse_qs(parts.query).get('contentid', [''])[0]
            if re.fullmatch(r'[0-9]+', movie_id):
                return f'mv{movie_id}'
    return ''


def match_listings(listings, name, *, platform=None):
    key = match_key(name)
    if not key:
        return None, ()
    exact = tuple(listing for listing in listings if match_key(listing.name) == key)
    if len(exact) == 1:
        return exact[0], ()
    if exact:
        return None, exact[:6]
    suggestions = []
    for listing in listings:
        if platform == 'bms' and key in BOOKMYSHOW_THEATRE_ALIASES.get((listing.city, listing.code), ()):
            suggestions.append((2, listing))
            continue
        candidate = match_key(listing.name)
        words = re.findall(r'[^\W_]+', listing.name.casefold())
        partial = (len(key) >= 4 and key in candidate) or (len(key) >= 3 and key in words)
        score = 1 if partial else SequenceMatcher(None, key, candidate).ratio()
        if score >= 0.66:
            suggestions.append((score, listing))
    suggestions.sort(key=lambda item: (-item[0], item[1].name.casefold()))
    return None, tuple(listing for _, listing in suggestions[:6])
