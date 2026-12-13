import json
import re
import unicodedata
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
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
PLATFORMS = {'bms': 'BookMyShow', 'district': 'District'}
HOSTS = {'bms': {'in.bookmyshow.com'}, 'district': {'www.district.in', 'district.in'}}
DISTRICT_SITE = 'https://www.district.in'
DISTRICT_MOVIE = re.compile(r'/movies/[a-z0-9-]+-movie-tickets-in-([a-z0-9-]+)-MV([0-9]+)/?', re.I | re.ASCII)
DISTRICT_VARIANT = re.compile(r'[a-zA-Z0-9]{1,40}')
COMMON_REGION_ALIASES = {'hyd': 'hyderabad', 'bangalore': 'bengaluru', 'bombay': 'mumbai', 'madras': 'chennai'}
RAJAHMUNDRY_NAMES = {'rajahmundry', 'rajamahendravaram', 'rajamahendravaramrajahmundry', 'rajahmundryrajamahendravaram'}
OPEN_OFFERS = tuple(f'https://schema.org/{name}' for name in ('InStock', 'LimitedAvailability', 'PreOrder', 'PreSale', 'OnlineOnly'))
MAX_BYTES = 12_000_000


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

    @property
    def listing_city(self):
        return self.booking_region or self.city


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


def stored_availability(serialized):
    fields = json.loads(serialized)
    fields['shows'] = tuple(ShowAvailability(**show) for show in fields.get('shows', ()))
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
    data = district_page_data(page)
    city, content_id = data.get('cityName'), data.get('contentId')
    if isinstance(city, str) and city and not same_region('district', city, selection.listing_city):
        return None
    if content_id is not None and str(content_id) != match[2]:
        return None

    movie_key = match_key(selection.movie)
    for movie in page.documents:
        name, url = movie.get('name'), movie.get('url')
        if (movie.get('@type') == 'Movie' and isinstance(name, str) and match_key(name) == movie_key
                and district_movie_link(url, selection.listing_city)
                and urlsplit(url).path.rstrip('/').casefold() == selection_path):
            return movie

    if content_id is not None and isinstance(city, str) and city:
        movie = json_field(data, 'serverState', 'movieContents', match[2])
        name = json_field(movie, 'name')
        if isinstance(name, str) and match_key(name) == movie_key:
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


def district_session_shows(selection, page, now, url):
    groups = json_field(district_page_data(page), 'serverState', 'movieSessions')
    theatre_key = match_key(selection.theatre)
    for group in groups.values() if isinstance(groups, dict) else ():
        cinemas = json_field(group, 'arrangedSessions')
        if not isinstance(cinemas, list):
            continue
        for cinema in cinemas:
            name = json_field(cinema, 'entityName')
            sessions = json_field(cinema, 'sessions')
            if not isinstance(name, str) or match_key(name) != theatre_key or not isinstance(sessions, list):
                continue
            for session in sessions:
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
                key = session_id or f'{clock}:{match_key(language)}:{match_key(show_format)}:{session.get("sid", "")}'
                link = page.seat_links.get(session_id, url)
                if booking == 'open' and link == url and isinstance(session.get('fid'), str):
                    link = district_session_url(selection, session, url)
                yield ShowAvailability(key, clock, booking, 'unavailable' if booking == 'sold_out' else 'unknown',
                                       url=link, language=language, format=show_format)


def district_session_url(selection, session, fallback):
    variant, session_id = session['fid'], session.get('encSessionId')
    match = DISTRICT_MOVIE.fullmatch(urlsplit(selection.url).path)
    if (not match or not DISTRICT_VARIANT.fullmatch(variant) or not isinstance(session_id, str)
            or not re.fullmatch(r'[a-zA-Z0-9-]{1,120}', session_id)
            or type(session.get('sType')) is not int or session['sType'] != 0):
        return fallback
    query = urlencode({'encsessionid': session_id, 'freeseating': 'false', 'fromsessions': 'true',
                       'type': 'MOVIES', 'contentid': match[2]})
    return f'{DISTRICT_SITE}/movies/seat-layout/{variant}?{query}'


def district_schema_shows(selection, page, movie, now, url, language_hint):
    theatre_key = match_key(selection.theatre)
    movie_path = urlsplit(movie['url']).path.rstrip('/').casefold()
    for item in page.documents:
        if item.get('@type') != 'ScreeningEvent':
            continue
        theatre = json_field(item, 'location', 'name')
        if not isinstance(theatre, str) or match_key(theatre) != theatre_key:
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
        language = language if isinstance(language, str) else ''
        show_format = show_format if isinstance(show_format, str) else ''
        key = session or f'{clock}:{match_key(language)}:{match_key(show_format)}:'
        booking = 'open' if json_field(offer, 'availability') in OPEN_OFFERS else 'unknown'
        yield ShowAvailability(key, clock, booking, url=link if official_link('district', link) else url,
                               language=language, format=show_format)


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
    first = next((show for show in shows if show.booking == 'open'), None)
    if first is not None:
        return Availability('open', show=first.show, url=first.url, language=first.language, format=first.format,
                            note='District confirms tickets for this show. Exact row inventory needs a seat data feed.',
                            shows=shows)
    if complete and shows and all(show.booking == 'sold_out' for show in shows):
        return Availability('sold_out', 'unavailable', show=shows[0].show, url=shows[0].url, shows=shows)
    return Availability('unconfirmed', url=url, shows=shows,
                        note='District has no confirmed bookable show matching this date, theatre and preferences.')


def district_page_url(selection, variant='', *, dated=True):
    path = urlsplit(selection.url).path.rstrip('/')
    params = {'fromdate': selection.date} if dated else {}
    if variant:
        params['frmtid'] = variant
    return DISTRICT_SITE + path + ('?' + urlencode(params) if params else '')


def district_checked_pages(selection, now, cache):
    # Each language group is advertised by the city movie page. It uses the same dated public route.
    url = district_page_url(selection)
    try:
        page = cache.read(url)
    except SourceError as error:
        if error.status not in (400, 404) or error.retry_after:
            raise
        page = cache.read(district_page_url(selection, dated=False))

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


def district_showtimes(selection, now, *, cache=None):
    if not district_movie_link(selection.url, selection.listing_city):
        return ()
    pages = district_checked_pages(selection, now, cache if cache is not None else DistrictPages())
    times = set()
    try:
        for page in pages:
            if page is not None:
                times.update(show.show for show in page)
    except SourceError:
        if not times:
            raise
    return tuple(sorted(times))


def check_district(selection, now, *, cache=None):
    if not district_movie_link(selection.url, selection.listing_city):
        return Availability('unknown', note='Add the District movie page for the chosen city to check its public listing.')
    pages = district_checked_pages(selection, now, cache if cache is not None else DistrictPages())
    shows = {}
    verified, complete = False, True
    for page in pages:
        if page is None:
            complete = False
            continue
        verified = True
        for show in page:
            shows[show.key] = show
        if any(show.booking == 'open' for show in page):
            break
    return district_result(selection, shows.values(), verified=verified, complete=complete)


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


def check_feed(selection, endpoint, token, now):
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
    query = urlencode(parameters)
    url = urlunsplit((parts.scheme, parts.netloc, parts.path, query, ''))
    payload = read_url(url, 'application/json', token)
    try:
        data = json.loads(payload)
        booking = data['booking']
        if booking not in ('waiting', 'open', 'sold_out', 'unknown'):
            raise ValueError
        show = data.get('show_time', '')
        if show and (not isinstance(show, str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', show)
                     or selection.time not in ('*', show)):
            raise ValueError
        if booking == 'open' and not show:
            raise ValueError
        if booking == 'open' and not matching_clock(selection, f'{selection.date}T{show}:00+05:30', now):
            raise ValueError
        language, show_format = data.get('language', ''), data.get('format', '')
        if not isinstance(language, str) or not isinstance(show_format, str):
            raise ValueError
        if booking in ('open', 'sold_out') and not matches_variant(selection, language, show_format):
            return Availability('unknown', url=selection.url, note='The feed did not confirm the requested language or format.')
        if booking == 'open':
            row, available, note = feed_row(selection, data)
        else:
            available = ()
            row = 'unavailable' if booking == 'sold_out' else 'unknown'
            note = ''
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SourceError('The availability feed returned an invalid response.') from None

    link = data.get('booking_url')
    link = link if official_link(selection.platform, link) else selection.url
    return Availability(booking, row, show, available, link, note, language, show_format)
