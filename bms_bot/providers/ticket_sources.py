import json
import re
import unicodedata
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from html.parser import HTMLParser
from math import ceil
from threading import Lock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


IST = timezone(timedelta(hours=5, minutes=30), 'IST')
ANY_ROW = '*'
PLATFORMS = {'bms': 'BookMyShow', 'district': 'District'}
HOSTS = {'bms': {'in.bookmyshow.com'}, 'district': {'www.district.in', 'district.in'}}
DISTRICT_SITE = 'https://www.district.in'
DISTRICT_LISTING_NOTE = 'Open the District seat map to check this row.'
DISTRICT_MOVIE = re.compile(r'/movies/[a-z0-9-]+-movie-tickets-in-([a-z0-9-]+)-MV([0-9]+)/?', re.I | re.ASCII)
DISTRICT_VARIANT = re.compile(r'[a-zA-Z0-9]{1,40}')
COMMON_REGION_ALIASES = {
    'hyd': 'hyderabad', 'bangalore': 'bengaluru', 'bombay': 'mumbai', 'madras': 'chennai', 'gurugram': 'gurgaon',
}
RAJAHMUNDRY_NAMES = {'rajahmundry', 'rajamahendravaram', 'rajamahendravaramrajahmundry', 'rajahmundryrajamahendravaram'}
VIZAG_NAMES = {'vizag', 'visakhapatnam', 'vizagvisakhapatnam', 'visakhapatnamvizag'}
OPEN_OFFERS = tuple(f'https://schema.org/{name}' for name in ('InStock', 'LimitedAvailability', 'PreOrder', 'PreSale', 'OnlineOnly'))
MAX_BYTES = 12_000_000
MAPS_PER_CHECK = 3


class SourceError(Exception):
    def __init__(self, message, retry_after=0, *, status=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Selection:
    platform: str
    movie: str
    city: str
    theatre: str
    date: str
    time: str
    row: str
    count: int
    url: str = ''
    adjacent: bool = False
    language: str = ''
    format: str = ''
    booking_region: str = ''
    movie_ids: tuple[str, ...] = ()
    cinema_id: str = ''
    session_id: str = ''
    source_link: str = ''
    link_verified: bool = False
    nearby_rows: tuple[str, ...] = ()
    seat_category: str = ''
    screen: str = ''
    alert_mode: str = 'both'
    max_seat_price: int | None = None

    def __post_init__(self):
        object.__setattr__(self, 'movie_ids', tuple(self.movie_ids))
        object.__setattr__(self, 'nearby_rows', () if self.any_row else tuple(self.nearby_rows))

    @property
    def any_row(self):
        return self.row == ANY_ROW

    @property
    def listing_city(self):
        return self.booking_region or self.city


@dataclass(frozen=True)
class SeatGroup:
    row: str
    seats: tuple[str, ...]
    price: float | None = None
    category: str = ''


@dataclass(frozen=True)
class ShowAvailability:
    key: str
    show: str
    booking: str
    row: str = 'unknown'
    seats: tuple[str, ...] = ()
    url: str = ''
    note: str = ''
    language: str = ''
    format: str = ''
    checked_at: str = ''
    cinema_id: str = ''
    theatre: str = ''
    alternatives: tuple[SeatGroup, ...] = ()
    alternatives_checked: bool = False
    seat_category: str = ''
    category_checked: bool = False
    screen: str = ''


@dataclass(frozen=True)
class Availability:
    booking: str
    row: str = 'unknown'
    show: str = ''
    seats: tuple[str, ...] = ()
    url: str = ''
    note: str = ''
    language: str = ''
    format: str = ''
    shows: tuple[ShowAvailability, ...] = ()
    alternatives: tuple[SeatGroup, ...] = ()
    alternatives_checked: bool = False
    movie_ids: tuple[str, ...] = ()
    cinema_id: str = ''
    source: str = ''
    found: bool | None = None
    verified_at: str = ''
    previous_booking: str = ''
    booking_opens_at: str = ''
    seat_category: str = ''
    seat_categories: tuple[str, ...] = ()
    screen: str = ''
    seat_rows: tuple[str, ...] = ()


@dataclass(frozen=True)
class ShowtimeSlot:
    clock: str
    screen: str = ''
    language: str = ''
    format: str = ''


@dataclass(frozen=True)
class ShowtimeOptions:
    times: tuple[str, ...] = ()
    movie_ids: tuple[str, ...] = ()
    cinema_id: str = ''
    sessions: tuple[ShowtimeSlot, ...] = ()


def stored_availability(serialized):
    fields = json.loads(serialized)
    def seat_groups(value):
        return tuple(SeatGroup(group['row'], tuple(group['seats']), group.get('price'), group.get('category', '')) for group in value)

    fields['shows'] = tuple(ShowAvailability(**{**show, 'alternatives': seat_groups(show.get('alternatives', ()))})
                            for show in fields.get('shows', ()))
    fields['alternatives'] = seat_groups(fields.get('alternatives', ()))
    fields['movie_ids'] = tuple(fields.get('movie_ids', ()))
    fields['seat_categories'] = tuple(fields.get('seat_categories', ()))
    fields['seat_rows'] = tuple(fields.get('seat_rows', ()))
    return Availability(**fields)


def match_key(value):
    return ''.join(char for char in normalized_name(value) if name_char(char))


def normalized_name(value):
    return unicodedata.normalize('NFKC', unicodedata.normalize('NFKC', value).casefold())


def name_char(char):
    return char.isalnum() or unicodedata.category(char).startswith('M')


def city_slug(platform, city):
    slug = '-'.join(''.join(char if name_char(char) else ' ' for char in normalized_name(city)).split())
    slug = COMMON_REGION_ALIASES.get(slug, slug)
    key = match_key(slug)
    if key in RAJAHMUNDRY_NAMES and platform == 'bms':
        return 'rajahmundry'
    if key in VIZAG_NAMES and platform == 'bms':
        return 'vizag-visakhapatnam'
    if key in ('delhi', 'delhincr', 'ncr', 'newdelhi', 'nationalcapitalregionncr'):
        return 'national-capital-region-ncr' if platform == 'bms' else 'delhi-ncr'
    return slug


def same_region(platform, first, second):
    first_key = match_key(city_slug(platform, first))
    return bool(first_key and first_key == match_key(city_slug(platform, second)))


def matches_variant(selection, language, show_format):
    if selection.language and (not isinstance(language, str) or match_key(language) != match_key(selection.language)):
        return False
    if selection.format and (not isinstance(show_format, str) or match_key(selection.format) not in match_key(show_format)):
        return False
    return True


def screen_matches(selection, screen):
    return not selection.screen or isinstance(screen, str) and match_key(screen) == match_key(selection.screen)


def seat_price(value):
    return value if type(value) in (int, float) and 0 <= value <= 1_000_000 else None


def official_link(platform, url):
    if not isinstance(url, str) or len(url) > 1200 or any(char.isspace() for char in url):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme == 'https' and parts.netloc.lower() in HOSTS[platform]
    except ValueError:
        return False


def district_movie_link(url, city):
    if not official_link('district', url):
        return False
    parts = urlsplit(url)
    match = DISTRICT_MOVIE.fullmatch(parts.path)
    return bool(match and same_region('district', match[1], city))


def read_url(url, accept, token=''):
    headers = {'Accept': accept, 'User-Agent': 'MovieTicketWatch/1.0'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    try:
        with build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=12) as response:
            payload = response.read(MAX_BYTES + 1)
    except HTTPError as error:
        cooldown = 300 if error.code in (403, 429) else 0
        retry_after = error.headers.get('Retry-After', '')
        if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 9:
            cooldown = max(cooldown, int(retry_after))
        raise SourceError(f'Source returned HTTP {error.code}.', cooldown, status=error.code) from None
    except (URLError, OSError, HTTPException):
        raise SourceError('Source connection failed.') from None
    if len(payload) > MAX_BYTES:
        raise SourceError('Source response exceeded the size limit.')
    return payload


class ListingData(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.reading = ''
        self.documents = []
        self.page_data = {}
        self.seat_links = {}

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            attributes = dict(attrs)
            if attributes.get('type') == 'application/ld+json':
                self.reading = 'schema'
            elif attributes.get('id') == '__NEXT_DATA__' and attributes.get('type') == 'application/json':
                self.reading = 'page'
        elif tag == 'a':
            href = dict(attrs).get('href') or ''
            if '/movies/seat-layout/' in href:
                self.add_seat_link(href)

    def handle_endtag(self, tag):
        if tag == 'script':
            self.reading = ''

    def handle_data(self, data):
        if self.reading:
            try:
                document = json.loads(data)
            except ValueError:
                return
            if self.reading == 'schema':
                pending = document if isinstance(document, list) else [document]
                while pending:
                    item = pending.pop()
                    if isinstance(item, dict):
                        self.documents.append(item)
                        graph = item.get('@graph')
                        if isinstance(graph, list):
                            pending.extend(graph)
            elif isinstance(document, dict):
                self.page_data = document

    def add_seat_link(self, href):
        try:
            url = urljoin(DISTRICT_SITE, href)
        except ValueError:
            return
        session = district_seat_session(url)
        if session:
            self.seat_links[session] = url


def district_seat_session(url):
    if not official_link('district', url):
        return ''
    parts = urlsplit(url)
    if not parts.path.startswith('/movies/seat-layout/'):
        return ''
    return parse_qs(parts.query).get('encsessionid', [''])[0]


def district_seat_link(url, date):
    if not district_seat_session(url):
        return ''
    parts = urlsplit(url)
    params = parse_qs(parts.query, keep_blank_values=True)
    if params.get('fromdate', [''])[0]:
        return url
    params['fromdate'] = [date]
    return urlunsplit(parts._replace(query=urlencode(params, doseq=True)))


class DistrictPages:
    def __init__(self):
        self.entries = OrderedDict()
        self.inflight = {}
        self.lock = Lock()
        self.retry_at = 0

    def read(self, url):
        with self.lock:
            now = monotonic()
            cached = self.entries.get(url)
            if cached is not None and now - cached[0] < 45:
                self.entries.move_to_end(url)
                return cached[1]
            if now < self.retry_at:
                raise SourceError('District asked the bot to wait before checking again.', ceil(self.retry_at - now))
            pending = self.inflight.get(url)
            if pending is None:
                future = self.inflight[url] = Future()
        if pending is not None:
            return pending.result()

        try:
            page = ListingData()
            page.feed(read_url(url, 'text/html').decode('utf-8', errors='replace'))
        except Exception as error:
            if isinstance(error, SourceError) and error.retry_after:
                with self.lock:
                    self.retry_at = max(self.retry_at, monotonic() + error.retry_after)
            future.set_exception(error)
            raise
        else:
            with self.lock:
                self.entries[url] = monotonic(), page
                self.entries.move_to_end(url)
                if len(self.entries) > 96:
                    self.entries.popitem(last=False)
            future.set_result(page)
            return page
        finally:
            with self.lock:
                del self.inflight[url]


def matching_clock(selection, start_date, now):
    try:
        starts = datetime.fromisoformat(start_date)
    except (TypeError, ValueError):
        return ''
    if starts.utcoffset() is None or starts <= now:
        return ''
    local = starts.astimezone(IST)
    clock = local.strftime('%H:%M')
    if local.date().isoformat() == selection.date and selection.time in ('*', clock):
        return clock
    return ''


def json_field(data, *keys):
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def district_page_data(page):
    data = json_field(page.page_data, 'props', 'pageProps', 'data')
    return data if isinstance(data, dict) else {}


def district_movie(selection, page):
    selection_path = urlsplit(selection.url).path.rstrip('/').casefold()
    match = DISTRICT_MOVIE.fullmatch(selection_path)
    if not match:
        return None
    if selection.movie_ids and f'mv{match[2]}' not in selection.movie_ids:
        return None
    data = district_page_data(page)
    city, content_id = data.get('cityName'), data.get('contentId')
    if isinstance(city, str) and city and not same_region('district', city, selection.listing_city):
        return None
    if content_id is not None and str(content_id) != match[2]:
        return None

    movie_key = match_key(selection.movie)
    for movie in page.documents:
        name, url = movie.get('name'), movie.get('url')
        if (movie.get('@type') == 'Movie' and isinstance(name, str) and (selection.movie_ids or match_key(name) == movie_key)
                and district_movie_link(url, selection.listing_city)
                and urlsplit(url).path.rstrip('/').casefold() == selection_path):
            return movie

    if content_id is not None and isinstance(city, str) and city:
        movie = json_field(data, 'serverState', 'movieContents', match[2])
        name = json_field(movie, 'name')
        if isinstance(name, str) and (selection.movie_ids or match_key(name) == movie_key):
            return {'name': name, 'url': selection.url}
    return None


def district_variants(page, date):
    data = district_page_data(page)
    state, movie_id = data.get('serverState'), str(data.get('contentId'))
    groups = json_field(state, 'movieSessions')
    loaded = {key.removesuffix(date).casefold() for key in groups} if isinstance(groups, dict) else set()
    active = json_field(state, 'mdpV2MovieData', movie_id, 'frmtid')
    if isinstance(active, str):
        loaded.add(active.casefold())
    variants = json_field(state, 'movieContents', movie_id, 'languageFormatGroups')
    published = {}
    for group in variants if isinstance(variants, list) else ():
        code, language = json_field(group, 'fmtGrpId'), json_field(group, 'language') or json_field(group, 'lang')
        if isinstance(code, str) and DISTRICT_VARIANT.fullmatch(code) and isinstance(language, str) and language.strip():
            published.setdefault(code.casefold(), (code, language))
    return published, loaded


def district_cinema_id(value):
    if isinstance(value, str) and not value.isdecimal():
        match = re.search(r'(?:-CD|-c/)([0-9]+)/?$', value, re.I | re.ASCII)
        return match[1] if match else ''
    return str(value) if type(value) is int and value > 0 or isinstance(value, str) and value.isdecimal() else ''


def district_theatre_matches(selection, name, cinema_id):
    if not isinstance(name, str):
        return False
    if selection.cinema_id:
        return selection.cinema_id == cinema_id
    return bool(selection.session_id) or match_key(selection.theatre) == match_key(name)


def district_session_shows(selection, page, now, url):
    groups = json_field(district_page_data(page), 'serverState', 'movieSessions')
    for group in groups.values() if isinstance(groups, dict) else ():
        cinemas = json_field(group, 'arrangedSessions')
        if not isinstance(cinemas, list):
            continue
        for cinema in cinemas:
            name = json_field(cinema, 'entityName')
            sessions = json_field(cinema, 'sessions')
            if not isinstance(name, str) or not isinstance(sessions, list):
                continue
            for session in sessions:
                screen = (json_field(session, 'screenName') or json_field(session, 'scrnName') or json_field(session, 'audi'))
                screen = screen.strip() if isinstance(screen, str) and len(screen) <= 100 else ''
                if not screen_matches(selection, screen):
                    continue
                cinema_id = (district_cinema_id(json_field(cinema, 'entityCode'))
                             or district_cinema_id(json_field(cinema, 'entityUrl'))
                             or district_cinema_id(json_field(session, 'cid')))
                if not district_theatre_matches(selection, name, cinema_id):
                    continue
                language, show_format = json_field(session, 'lang'), json_field(session, 'scrnFmt')
                if not matches_variant(selection, language, show_format):
                    continue
                clock = matching_clock(selection, json_field(session, 'showTimeISO'), now)
                if not clock:
                    continue
                free = session.get('avail')
                booking = 'unknown'
                if type(free) is int and free > 0 and session.get('disableClick') is False:
                    booking = 'open'
                elif type(free) is int and free == 0 and session.get('seatStatus') == 'Sold Out':
                    booking = 'sold_out'
                language = language if isinstance(language, str) else ''
                show_format = show_format if isinstance(show_format, str) else ''
                session_id = session.get('encSessionId')
                session_id = session_id if isinstance(session_id, str) else ''
                if selection.session_id and session_id != selection.session_id:
                    continue
                key = session_id or f'{clock}:{match_key(language)}:{match_key(show_format)}:{session.get("sid", "")}'
                link = district_seat_link(page.seat_links.get(session_id), selection.date)
                if booking == 'open' and not link and isinstance(session.get('fid'), str):
                    link = district_session_url(selection, session, url)
                yield ShowAvailability(key, clock, booking, 'unavailable' if booking == 'sold_out' else 'unknown',
                                       url=link or url, language=language, format=show_format, cinema_id=cinema_id, theatre=name,
                                       screen=screen)


def district_session_url(selection, session, fallback):
    variant, session_id = session['fid'], session.get('encSessionId')
    match = DISTRICT_MOVIE.fullmatch(urlsplit(selection.url).path)
    if (not match or not DISTRICT_VARIANT.fullmatch(variant) or not isinstance(session_id, str)
            or not re.fullmatch(r'[a-zA-Z0-9-]{1,120}', session_id)
            or type(session.get('sType')) is not int or session['sType'] != 0):
        return fallback
    query = urlencode({'encsessionid': session_id, 'fromdate': selection.date, 'freeseating': 'false', 'fromsessions': 'true',
                       'type': 'MOVIES', 'contentid': match[2]})
    return f'{DISTRICT_SITE}/movies/seat-layout/{variant}?{query}'


def district_schema_shows(selection, page, movie, now, url, language_hint):
    movie_path = urlsplit(movie['url']).path.rstrip('/').casefold()
    for item in page.documents:
        if item.get('@type') != 'ScreeningEvent':
            continue
        theatre = json_field(item, 'location', 'name')
        cinema_id = district_cinema_id(json_field(item, 'location', 'url'))
        if not district_theatre_matches(selection, theatre, cinema_id):
            continue
        if selection.screen:
            continue
        movie_url = json_field(item, 'workPresented', 'url')
        if (not district_movie_link(movie_url, selection.listing_city)
                or urlsplit(movie_url).path.rstrip('/').casefold() != movie_path
                or item.get('eventStatus') != 'https://schema.org/EventScheduled'):
            continue
        language = item.get('inLanguage') or language_hint
        show_format = item.get('videoFormat') or ''
        if not matches_variant(selection, language, show_format):
            continue
        clock = matching_clock(selection, item.get('startDate'), now)
        if not clock:
            continue
        offer = item.get('offers')
        link = json_field(offer, 'url')
        session = district_seat_session(link)
        if selection.session_id and session != selection.session_id:
            continue
        language = language if isinstance(language, str) else ''
        show_format = show_format if isinstance(show_format, str) else ''
        key = session or f'{clock}:{match_key(language)}:{match_key(show_format)}:'
        booking = 'open' if json_field(offer, 'availability') in OPEN_OFFERS else 'unknown'
        link = district_seat_link(link, selection.date) if session else link
        yield ShowAvailability(key, clock, booking, url=link if official_link('district', link) else url,
                               language=language, format=show_format, cinema_id=cinema_id, theatre=theatre)


def district_page_shows(selection, page, movie, now, url, variants, loaded):
    shows = {show.key: show for show in district_session_shows(selection, page, now, url)}
    languages = {variants[code][1] for code in loaded if code in variants}
    language_hint = next(iter(languages)) if len(languages) == 1 else ''
    if not languages and isinstance(movie.get('inLanguage'), str):
        language_hint = movie['inLanguage']
    for show in district_schema_shows(selection, page, movie, now, url, language_hint):
        if show.key not in shows:
            shows[show.key] = show
    return tuple(shows.values())


def district_result(selection, shows, *, verified, complete):
    url = district_page_url(selection)
    if not verified:
        return Availability('unknown', url=url, note='District could not verify the movie or city from this listing.')
    shows = tuple(sorted(shows, key=lambda show: (show.show, show.language, show.format, show.key)))
    theatre_ids = {show.cinema_id for show in shows if show.cinema_id}
    content = DISTRICT_MOVIE.fullmatch(urlsplit(selection.url).path)
    identity = {'movie_ids': (f'mv{content[2]}',) if content else (),
                'cinema_id': next(iter(theatre_ids)) if len(theatre_ids) == 1 else ''}
    first = next((show for show in shows if show.booking == 'open'), None)
    if first is not None:
        return Availability('open', show=first.show, url=first.url, language=first.language, format=first.format,
                            note=DISTRICT_LISTING_NOTE,
                            shows=shows, screen=first.screen, **identity)
    if complete and shows and all(show.booking == 'sold_out' for show in shows):
        return Availability('sold_out', 'unavailable', show=shows[0].show, url=shows[0].url, shows=shows, **identity)
    return Availability('unconfirmed', url=url, shows=shows,
                        note='District has no confirmed bookable show matching this date, theatre and preferences.', **identity)


def district_page_url(selection, variant='', *, dated=True):
    path = urlsplit(selection.url).path.rstrip('/')
    params = {'fromdate': selection.date} if dated else {}
    if variant:
        params['frmtid'] = variant
    return DISTRICT_SITE + path + ('?' + urlencode(params) if params else '')


def district_checked_pages(selection, now, cache):
    # Each language group is advertised by the city movie page. It uses the same dated public route.
    linked_variant = urlsplit(selection.source_link).path.rstrip('/').rsplit('/', 1)[-1]
    linked_variant = linked_variant if selection.session_id and DISTRICT_VARIANT.fullmatch(linked_variant) else ''
    url = district_page_url(selection, linked_variant)
    try:
        page = cache.read(url)
    except SourceError as error:
        if error.status not in (400, 404) or error.retry_after:
            raise
        url = district_page_url(selection, dated=bool(linked_variant))
        page = cache.read(url)

    movie = district_movie(selection, page)
    if movie is None:
        yield None
        return
    variants, loaded = district_variants(page, selection.date)
    yield district_page_shows(selection, page, movie, now, url, variants, loaded)
    for key, (code, language) in variants.items():
        if key in loaded or (selection.language and match_key(selection.language) != match_key(language)):
            continue
        variant_url = district_page_url(selection, code)
        try:
            page = cache.read(variant_url)
        except SourceError as error:
            if error.status not in (400, 404) or error.retry_after:
                raise
            yield None
            continue
        movie = district_movie(selection, page)
        alternate_variants, alternate_loaded = district_variants(page, selection.date)
        if movie is None or key not in alternate_loaded:
            yield None
            continue
        yield district_page_shows(selection, page, movie, now, variant_url, alternate_variants, alternate_loaded)


def district_availability(selection, html, now):
    page = ListingData()
    page.feed(html)
    movie = district_movie(selection, page)
    variants, loaded = district_variants(page, selection.date)
    url = district_page_url(selection)
    shows = district_page_shows(selection, page, movie, now, url, variants, loaded) if movie else ()
    return district_result(selection, shows, verified=movie is not None, complete=not (variants.keys() - loaded))


def district_showtime_options(selection, now, *, cache=None):
    if not district_movie_link(selection.url, selection.listing_city):
        return ShowtimeOptions()
    pages = district_checked_pages(selection, now, cache if cache is not None else DistrictPages())
    times = set()
    sessions = set()
    cinema_ids = set()
    verified = False
    try:
        for page in pages:
            if page is not None:
                verified = True
                times.update(show.show for show in page)
                sessions.update(ShowtimeSlot(show.show, show.screen, show.language, show.format) for show in page)
                cinema_ids.update(show.cinema_id for show in page if show.cinema_id)
    except SourceError:
        if not times:
            raise
    movie = DISTRICT_MOVIE.fullmatch(urlsplit(selection.url).path)
    return ShowtimeOptions(tuple(sorted(times)), (f'mv{movie[2]}',) if verified and movie else (),
                           next(iter(cinema_ids)) if len(cinema_ids) == 1 else '',
                           tuple(sorted(sessions, key=lambda item: (item.clock, item.screen, item.language, item.format))))


def district_showtimes(selection, now, *, cache=None):
    return district_showtime_options(selection, now, cache=cache).times


def check_district(selection, now, *, cache=None, on_opening=None):
    if not district_movie_link(selection.url, selection.listing_city):
        return Availability('unknown', note='Add the District movie page for the chosen city to check its public listing.')
    pages = district_checked_pages(selection, now, cache if cache is not None else DistrictPages())
    shows = {}
    verified, complete = False, True
    try:
        for page in pages:
            if page is None:
                complete = False
                continue
            verified = True
            for show in page:
                shows[show.key] = show
            if on_opening is not None and any(show.booking == 'open' for show in page):
                on_opening(district_result(selection, shows.values(), verified=True, complete=False))
                on_opening = None
            if selection.session_id and shows:
                break
    except SourceError:
        if not any(show.booking == 'open' for show in shows.values()):
            raise
        complete = False
    result = district_result(selection, shows.values(), verified=verified, complete=complete)
    if result.booking == 'open' and not complete:
        result = replace(result, note=result.note + ' Some language listings could not be verified.')
    return result


def district_link_details(selection, now, cache):
    result = check_district(selection, now, cache=cache)
    if result.booking == 'unknown':
        return {}
    if len(result.shows) != 1:
        return {}
    show = result.shows[0]
    return {'theatre': show.theatre, 'cinema_id': show.cinema_id, 'time': show.show,
            'language': show.language, 'format': show.format, 'screen': show.screen}


def feed_row(selection, data):
    seats = data.get('available_seats')
    if seats is None:
        return 'unknown', (), ''
    if not isinstance(seats, list) or any(not isinstance(seat, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,16}', seat) for seat in seats):
        raise ValueError
    available = tuple(dict.fromkeys(seat.upper() for seat in seats))
    if not selection.adjacent or len(available) < selection.count:
        return ('available' if len(available) >= selection.count else 'unavailable'), available, ''

    groups = data.get('adjacent_groups')
    if groups is None:
        return 'unknown', (), 'The feed has not confirmed which seats are adjacent.'
    if not isinstance(groups, list):
        raise ValueError
    longest = ()
    for group in groups:
        if not isinstance(group, list) or not all(isinstance(seat, str) and seat.upper() in available for seat in group):
            raise ValueError
        normalized = tuple(seat.upper() for seat in group)
        if len(set(normalized)) != len(normalized):
            raise ValueError
        if len(normalized) > len(longest):
            longest = normalized
    return ('available' if len(longest) >= selection.count else 'unavailable'), longest, ''


def feed_price(data, label):
    prices = data.get('seat_prices')
    if isinstance(prices, dict):
        return seat_price(prices.get(label, prices.get(label.upper(), data.get('seat_price'))))
    return seat_price(data.get('seat_price'))


def feed_budget_row(selection, data):
    unfiltered = feed_row(selection, data)
    if selection.max_seat_price is None or unfiltered[0] != 'available':
        return unfiltered
    seats = data['available_seats']
    prices = {label.upper(): feed_price(data, label) for label in seats}
    groups = data.get('adjacent_groups')

    def evaluate(include_unpriced):
        eligible = {label for label, price in prices.items() if price is None and include_unpriced
                    or price is not None and price <= selection.max_seat_price}
        filtered = {**data, 'available_seats': [label for label in seats if label.upper() in eligible]}
        if isinstance(groups, list):
            contiguous = []
            for group in groups:
                run = []
                for label in group:
                    if label.upper() in eligible:
                        run.append(label)
                    elif run:
                        contiguous.append(run)
                        run = []
                if run:
                    contiguous.append(run)
            filtered['adjacent_groups'] = contiguous
        return feed_row(selection, filtered)

    verified = evaluate(False)
    if verified[0] == 'available':
        return verified
    if evaluate(True)[0] == 'available':
        return 'unknown', (), 'The feed has not verified prices for enough seats in this row.'
    return 'unavailable', verified[1], 'Not enough seats meet the price ceiling.'


def feed_nearby(selection, data):
    groups = data.get('nearby_groups')
    if groups is None:
        return (), False
    if not isinstance(groups, list):
        raise ValueError
    ranked = []
    verified_prices = True
    for item in groups:
        row, labels = json_field(item, 'row'), json_field(item, 'seats')
        if not isinstance(row, str) or not isinstance(labels, list):
            raise ValueError
        row = row.upper()
        if row == selection.row or row not in selection.nearby_rows:
            continue
        category = item.get('seat_category') or data.get('seat_category') or ''
        if not isinstance(category, str) or len(category) > 100:
            raise ValueError
        if selection.seat_category and match_key(category) != match_key(selection.seat_category):
            continue
        if any(not isinstance(label, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,16}', label) for label in labels):
            raise ValueError
        labels = tuple(dict.fromkeys(label.upper() for label in labels))
        if len(labels) != selection.count:
            continue
        price, centre, distance = (item.get(key) for key in ('price', 'center_distance', 'row_distance'))
        if any(value is not None and (type(value) not in (int, float) or not 0 <= value <= 1_000_000)
               for value in (price, centre, distance)):
            raise ValueError
        if selection.max_seat_price is not None:
            prices = [feed_price(item, label) for label in labels]
            if any(value is None for value in prices):
                verified_prices = False
            if any(value is None or value > selection.max_seat_price for value in prices):
                continue
            price = sum(prices)
        score = (distance if distance is not None else selection.nearby_rows.index(row),
                 centre if centre is not None else float('inf'), price if price is not None else float('inf'), labels)
        ranked.append((score, SeatGroup(row, labels, price, category)))
    return tuple(dict.fromkeys(group for _, group in sorted(ranked, key=lambda item: item[0])))[:3], verified_prices


def check_feed(selection, endpoint, token, now, *, include_categories=False, include_rows=False):
    parts = urlsplit(endpoint)
    parameters = {
        'platform': selection.platform, 'movie': selection.movie, 'city': selection.city,
        'theatre': selection.theatre, 'date': selection.date, 'time': selection.time,
        'row': selection.row, 'count': selection.count,
    }
    if selection.adjacent:
        parameters['adjacent'] = 'true'
    if selection.booking_region:
        parameters['booking_region'] = selection.booking_region
    if selection.language:
        parameters['language'] = selection.language
    if selection.format:
        parameters['format'] = selection.format
    if selection.movie_ids:
        parameters['movie_ids'] = ','.join(selection.movie_ids)
    if selection.cinema_id:
        parameters['cinema_id'] = selection.cinema_id
    if selection.session_id:
        parameters['session_id'] = selection.session_id
    if selection.nearby_rows:
        parameters['nearby_rows'] = ','.join(selection.nearby_rows)
    if selection.seat_category:
        parameters['seat_category'] = selection.seat_category
    if selection.screen:
        parameters['screen'] = selection.screen
    if selection.max_seat_price is not None:
        parameters['max_seat_price'] = selection.max_seat_price
    if include_categories:
        parameters['include_categories'] = 'true'
    if include_rows:
        parameters['include_rows'] = 'true'
    query = urlencode(parameters)
    url = urlunsplit((parts.scheme, parts.netloc, parts.path, query, ''))
    payload = read_url(url, 'application/json', token)
    try:
        data = json.loads(payload)
        if 'shows' in data:
            return feed_sessions(selection, data, now)
        return feed_result(selection, data, now)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SourceError('The availability feed returned an invalid response.') from None


def feed_result(selection, data, now):
    booking = data['booking']
    if booking not in ('waiting', 'open', 'sold_out', 'unknown'):
        raise ValueError
    show = data.get('show_time', '')
    if show and (not isinstance(show, str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', show)
                 or selection.time not in ('*', show)):
        raise ValueError
    if booking == 'open' and (not show or not matching_clock(selection, f'{selection.date}T{show}:00+05:30', now)):
        raise ValueError
    language, show_format = data.get('language', ''), data.get('format', '')
    if not isinstance(language, str) or not isinstance(show_format, str):
        raise ValueError
    session = data.get('session_id', '')
    if not isinstance(session, str) or (session and not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', session)):
        raise ValueError
    if selection.session_id and (session or booking in ('open', 'sold_out')) and session != selection.session_id:
        return Availability('unknown', url=selection.url, note='The feed did not confirm the linked session.')
    if booking in ('open', 'sold_out') and not matches_variant(selection, language, show_format):
        return Availability('unknown', url=selection.url, note='The feed did not confirm the requested language or format.')
    screen = data.get('screen') or ''
    if not isinstance(screen, str) or len(screen) > 100:
        raise ValueError
    if booking in ('open', 'sold_out') and not screen_matches(selection, screen):
        return Availability('unknown', url=selection.url, note='The feed did not verify the requested screen.')
    category = data.get('seat_category') or ''
    if not isinstance(category, str) or len(category) > 100:
        raise ValueError
    categories = feed_categories(data)
    category_matches = (match_key(category) == match_key(selection.seat_category) if selection.seat_category
                        else selection.any_row or bool(category) or len({match_key(name) for name in categories}) < 2)
    if booking == 'open' and selection.any_row and data.get('row') != ANY_ROW:
        row, available, note = 'unknown', (), 'The feed did not verify seats across all rows.'
    elif booking == 'open' and category_matches:
        row, available, note = feed_budget_row(selection, data)
    else:
        available = ()
        row = 'unavailable' if booking == 'sold_out' and category_matches else 'unknown'
        note = 'The feed did not verify row inventory for the selected category.' if booking == 'open' else ''
    alternatives, alternatives_checked = (), False
    if selection.nearby_rows and row != 'unknown':
        if booking == 'open' and row == 'unavailable':
            alternatives, alternatives_checked = feed_nearby(selection, data)
        else:
            alternatives_checked = True
    link = data.get('booking_url')
    link = link if official_link(selection.platform, link) else selection.source_link or selection.url
    opens_at = data.get('booking_opens_at', '')
    if opens_at:
        timestamp = datetime.fromisoformat(opens_at)
        if timestamp.utcoffset() is None:
            raise ValueError
        opens_at = timestamp.astimezone(IST).isoformat()
    statuses = (ShowAvailability(session, show, booking, row, available, link, note, language, show_format,
                                 now.isoformat(), alternatives=alternatives, alternatives_checked=alternatives_checked,
                                 seat_category=category if category_matches else '', screen=screen),
                ) if session and show else ()
    return Availability(booking, row, show, available, link, note, language, show_format, statuses,
                        alternatives=alternatives, alternatives_checked=alternatives_checked,
                        booking_opens_at=opens_at if booking == 'waiting' else '',
                        seat_category=category if category_matches else '', seat_categories=categories, screen=screen,
                        seat_rows=feed_row_labels(data) if category_matches and screen_matches(selection, screen) else ())


def feed_categories(data):
    categories = data.get('seat_categories', ())
    if not isinstance(categories, (list, tuple)) or len(categories) > 100:
        raise ValueError
    if any(not isinstance(name, str) or not match_key(name) or len(name) > 100 for name in categories):
        raise ValueError
    return tuple(dict.fromkeys(name.strip() for name in categories))


def feed_row_labels(data):
    rows = data.get('seat_rows', ())
    if not isinstance(rows, (list, tuple)) or len(rows) > 200:
        raise ValueError
    if any(not isinstance(label, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,16}', label) for label in rows):
        raise ValueError
    return tuple(dict.fromkeys(label.upper() for label in rows))


def feed_sessions(selection, data, now):
    items = data['shows']
    if not isinstance(items, list) or len(items) > 200:
        raise ValueError
    sessions = {}
    for item in items:
        result = feed_result(selection, item, now)
        if not result.shows:
            if result.note:
                continue
            raise ValueError
        key = result.shows[0].key
        if key in sessions:
            raise ValueError
        sessions[key] = result
    if not sessions:
        status = data.get('booking', 'unknown') if not items else 'unknown'
        if status not in ('waiting', 'unknown'):
            raise ValueError
        return feed_result(selection, {'booking': status, 'booking_opens_at': data.get('booking_opens_at', ''),
                                       'seat_categories': feed_categories(data), 'seat_rows': feed_row_labels(data),
                                       'seat_category': data.get('seat_category'), 'screen': data.get('screen')}, now)
    results = sorted(sessions.values(), key=lambda result: (result.show, result.shows[0].key))
    shows = tuple(result.shows[0] for result in results)
    categories = tuple(dict.fromkeys((*feed_categories(data), *(name for result in results for name in result.seat_categories))))
    rows = tuple(dict.fromkeys(label for result in results for label in result.seat_rows))
    open_results = [result for result in results if result.booking == 'open']
    if open_results:
        best = next((result for result in open_results if result.row == 'available'), None)
        best = best or next((result for result in open_results if result.alternatives), open_results[0])
        if best.row != 'available' and any(result.row == 'unknown' for result in open_results):
            best = replace(best, row='unknown', seats=())
        return replace(best, shows=shows, seat_categories=categories, seat_rows=rows)
    if len(sessions) == len(items) and all(result.booking == 'sold_out' for result in results):
        row = 'unavailable' if all(result.row == 'unavailable' for result in results) else 'unknown'
        return replace(results[0], row=row, shows=shows, seat_categories=categories, seat_rows=rows)
    status = 'waiting' if len(sessions) == len(items) and all(result.booking == 'waiting' for result in results) else 'unconfirmed'
    opening = min((result.booking_opens_at for result in results if result.booking_opens_at), default='')
    return Availability(status, url=selection.source_link or selection.url, shows=shows, booking_opens_at=opening,
                        seat_categories=categories, seat_rows=rows)
