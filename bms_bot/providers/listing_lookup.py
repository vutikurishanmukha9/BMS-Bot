import json
import re
from dataclasses import dataclass
from datetime import date
from difflib import SequenceMatcher
from functools import lru_cache
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit
from xml.etree import ElementTree

from .bookmyshow import SEATS_SITE, PublishedData, bookmyshow_city_matches, cinema_link
from .ticket_sources import (DISTRICT_MOVIE, DISTRICT_SITE, DISTRICT_VARIANT, ListingData, SourceError,
                            city_slug, district_movie_link, district_page_data, json_field, match_key,
                            official_link, read_url, same_region)


BOOKMYSHOW_SHOW = re.compile(
    r'/movies/(?P<city>[a-z0-9-]+)/seat-layout/(?P<movie>ET[0-9]+)/(?P<cinema>[a-z0-9]+)/'
    r'(?P<session>[0-9]+)/(?P<day>[0-9]{8})/?', re.I | re.ASCII,
)
BOOKMYSHOW_CINEMA = re.compile(r'/cinemas/[^/]+/[^/]+/buytickets/([a-z0-9]+)(?:/[0-9]{8})?/?', re.I | re.ASCII)
SEATS_SHOW = re.compile(r'/([a-z0-9-]+)/show/([a-z0-9]+)/[0-9]+/?', re.I | re.ASCII)
REGION_SLUG = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*', re.ASCII)
DISTRICT_REGION_PAGE = re.compile(r'/movies/([a-z0-9-]+)-movie-tickets/?', re.ASCII)
DISTRICT_REGION_SITEMAP = 'https://cdn.district.in/sitemap/sitemap-movies-city.xml'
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
    movies: tuple[str, ...] = ()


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


def bookmyshow_movies(html, city):
    document = PublishedData()
    try:
        document.feed(html)
        key = '/api/movies?' + urlencode({'city': city})
        catalog = document.snapshot(key) if isinstance(document.payload, list) else None
    except (TypeError, ValueError, RecursionError):
        raise SourceError('The BookMyShow movie catalog could not be read.') from None
    published_city = json_field(catalog, 'meta', 'city')
    if not isinstance(published_city, str) or not bookmyshow_city_matches(city, published_city):
        return ()
    if json_field(catalog, 'meta', 'sources', 'bookmyshow') != 'ok':
        raise SourceError('BookMyShow did not publish a movie catalog for this locality.')
    entries = json_field(catalog, 'data')
    movies = {}
    for entry in entries if isinstance(entries, list) else ():
        code = json_field(entry, 'codes', 'bookmyshow')
        if not code and json_field(entry, 'source') == 'bookmyshow':
            code = json_field(entry, 'event_code')
        title = json_field(entry, 'title')
        if not isinstance(code, str) or not re.fullmatch(r'ET[0-9]+', code, re.I | re.ASCII):
            continue
        name = ' '.join(title.split()) if isinstance(title, str) else ''
        if name and len(name) <= 150:
            movies[code.lower()] = Listing(code.lower(), name, '', city)
    return tuple(movies.values())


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


def district_theatre_listings(html, city):
    page = ListingData()
    page.feed(html)
    data = district_page_data(page)
    published_city = data.get('cityName')
    if not isinstance(published_city, str) or not same_region('district', city, published_city):
        return ()
    rails = json_field(data, 'serverState', 'EDSResponse', 'rails')
    theatres = {}
    for rail in rails if isinstance(rails, list) else ():
        if json_field(rail, 'snippet_type') not in ('rail_type_theatre_listing_v2', 'rail_type_cinema_listing_v1'):
            continue
        items = json_field(rail, 'items')
        for entry in items if isinstance(items, list) else ():
            if json_field(entry, 'entity_type') != 'cinema':
                continue
            cinema = json_field(entry, 'ItemDetails', 'CinemaData')
            name, code = json_field(cinema, 'cinema_name'), str(json_field(cinema, 'cinema_id'))
            if not isinstance(name, str) or not name.strip() or not re.fullmatch(r'[0-9]+', code, re.ASCII):
                continue
            children = json_field(entry, 'children')
            movies = set(theatres[code].movies) if code in theatres else set()
            for item in children if isinstance(children, list) else ():
                title = json_field(item, 'ItemDetails', 'MovieData', 'name')
                if isinstance(title, str) and title.strip():
                    movies.add(title.strip())
            theatres[code] = Listing(code, name.strip(), '', city, tuple(sorted(movies)))
    return tuple(theatres.values())


@lru_cache(maxsize=32)
def district_theatre_directory(city, _period):
    if not city:
        return ()
    url = f'{DISTRICT_SITE}/movies/cinemas-in-{quote(city, safe="")}'
    try:
        html = read_url(url, 'text/html').decode('utf-8', errors='replace')
    except SourceError as error:
        if error.status == 404 and not error.retry_after:
            return ()
        raise
    return district_theatre_listings(html, city)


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


@lru_cache(maxsize=2)
def bookmyshow_region_names(_day):
    try:
        entries = json.loads(read_url(f'{SEATS_SITE}/api/cities', 'application/json'))
    except (UnicodeError, ValueError):
        raise SourceError('The BookMyShow region directory could not be read.') from None
    regions = {}
    for entry in entries if isinstance(entries, list) else ():
        slug, name, state = (json_field(entry, field) for field in ('slug', 'name', 'state'))
        if not isinstance(slug, str) or not REGION_SLUG.fullmatch(slug) or not isinstance(name, str):
            continue
        state = state if isinstance(state, str) else ''
        names = {slug, name, f'{name} {state}'}
        names.update(part.strip() for part in re.split(r'[()/]', name) if match_key(part) != match_key(state))
        regions[slug] = {match_key(value) for value in names} - {''}
    return regions


@lru_cache(maxsize=2)
def district_movie_regions(_day):
    try:
        sitemap = ElementTree.fromstring(read_url(DISTRICT_REGION_SITEMAP, 'application/xml'))
    except ElementTree.ParseError:
        raise SourceError('The District region directory could not be read.') from None
    regions = set()
    for location in sitemap.iterfind('.//{*}loc'):
        url = (location.text or '').strip()
        if not official_link('district', url):
            continue
        match = DISTRICT_REGION_PAGE.fullmatch(urlsplit(url).path)
        if match:
            regions.add(match[1])
    return frozenset(regions)


def catalog_region_alias(platform, city, day):
    key = match_key(city)
    if platform == 'district':
        district_regions = district_movie_regions(day)
        if city in district_regions:
            return ''
        literal = [slug for slug in district_regions if match_key(slug) == key]
        if len(literal) == 1:
            return literal[0]
    bms_regions = bookmyshow_region_names(day)
    candidates = [(slug, names) for slug, names in bms_regions.items() if key in names]
    if len(candidates) != 1:
        return ''
    slug, names = candidates[0]
    if platform == 'bms':
        return slug if slug != city else ''
    # A published alternate name can point to District's slug if it identifies only one city.
    other_names = set().union(*(aliases for other, aliases in bms_regions.items() if other != slug))
    unique_names = names - other_names
    district_matches = [region for region in district_regions if match_key(region) in unique_names]
    return district_matches[0] if len(district_matches) == 1 else ''


def movies_in_region(platform, city, period):
    if platform == 'district':
        return listing_directory(platform, city, period)
    try:
        html = read_url(f'{SEATS_SITE}/{quote(city, safe="")}', 'text/html').decode('utf-8', errors='replace')
    except SourceError as error:
        if error.status == 404 and not error.retry_after:
            return ()
        raise
    return bookmyshow_movies(html, city)


@lru_cache(maxsize=64)
def movie_directory(platform, city, period):
    if not city:
        return ()
    try:
        movies = movies_in_region(platform, city, period)
    except SourceError as error:
        if error.retry_after or error.status not in (301, 302, 303, 307, 308):
            raise
        # Resolve redirects through a published region name instead of following the location blindly.
        movies = ()
    if movies:
        return movies
    try:
        alias = catalog_region_alias(platform, city, period // (24 * 60))
    except SourceError:
        return ()
    return movies_in_region(platform, alias, period) if alias else ()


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
            show = BOOKMYSHOW_SHOW.fullmatch(parts.path)
            if show:
                return show['cinema'].lower()
            match = BOOKMYSHOW_CINEMA.fullmatch(parts.path)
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


def start_link_answers(url):
    if not (official_link('bms', url) or official_link('district', url)):
        return None
    parts = urlsplit(url)
    if official_link('bms', url):
        match = BOOKMYSHOW_SHOW.fullmatch(parts.path)
        if not match:
            return None
        day = match['day']
        try:
            day = date(int(day[:4]), int(day[4:6]), int(day[6:])).isoformat()
        except ValueError:
            return None
        answers = {'platform': 'bms', 'date': day, 'movie_ids': [match['movie'].upper()],
                   'cinema_id': match['cinema'].upper(), 'session_id': match['session'],
                   'source_link': 'https://in.bookmyshow.com' + parts.path.rstrip('/')}
        city = city_slug('bms', match['city'])
        if len(city) > 3:
            answers['city'] = city.replace('-', ' ').title()
        return answers

    movie = DISTRICT_MOVIE.fullmatch(parts.path)
    if movie:
        return {'platform': 'district', 'city': movie[1].replace('-', ' ').title(), 'movie_ids': [f'mv{movie[2]}'],
                'source_link': DISTRICT_SITE + parts.path.rstrip('/')}
    if not parts.path.startswith('/movies/seat-layout/'):
        return None
    variant = parts.path.rstrip('/').rsplit('/', 1)[-1]
    query = parse_qs(parts.query)
    session, movie_id = (query.get(field, [''])[0] for field in ('encsessionid', 'contentid'))
    if not (DISTRICT_VARIANT.fullmatch(variant) and re.fullmatch(r'[A-Za-z0-9-]{1,120}', session)
            and re.fullmatch(r'[0-9]{1,18}', movie_id)):
        return None
    booking_query = {'encsessionid': session, 'type': 'MOVIES', 'contentid': movie_id, 'fromsessions': 'true'}
    if query.get('freeseating', [''])[0] in ('true', 'false'):
        booking_query['freeseating'] = query['freeseating'][0]
    return {'platform': 'district', 'movie_ids': [f'mv{movie_id}'], 'session_id': session,
            'source_link': f'{DISTRICT_SITE}/movies/seat-layout/{variant}?{urlencode(booking_query)}'}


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
