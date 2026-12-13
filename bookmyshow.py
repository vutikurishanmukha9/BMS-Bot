import json
import re
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit

from ticket_sources import (
    Availability, ShowAvailability, SourceError, json_field, match_key, matches_variant, matching_clock, official_link,
    read_url, same_region,
)


SEATS_SITE = 'https://seats.movie'
CINEMA_PATH = re.compile(r'/([a-z0-9-]+)/cinemas/[a-z0-9-]+-([a-z0-9]+)/?', re.I | re.ASCII)
OPEN_STATUSES = ('available', 'filling_fast', 'almost_full', 'fast_filling', 'limited')
MAPS_PER_CHECK = 3


@dataclass(frozen=True)
class CinemaShow:
    clock: str
    session: str
    event_code: str
    data: dict
    language: str
    format: str

    @property
    def key(self):
        return f'{self.event_code}:{self.session}'

    @property
    def booking(self):
        status = self.data.get('availability')
        if status in OPEN_STATUSES:
            return 'open'
        return 'sold_out' if status == 'sold_out' else 'unknown'


class PublicSnapshots:
    def __init__(self):
        self.entries = OrderedDict()

    def read(self, url, key, city, date_code, now):
        entry_key = (url, key, city, date_code)
        cached = self.entries.get(entry_key)
        if cached is not None and now - cached[1] < timedelta(seconds=45):
            self.entries.move_to_end(entry_key)
            return cached
        data = snapshot(url, key, city, date_code, now)
        self.entries[entry_key] = data, now
        self.entries.move_to_end(entry_key)
        if len(self.entries) > 96:
            self.entries.popitem(last=False)
        return data, now


def bookmyshow_city_matches(expected, actual):
    return isinstance(actual, str) and same_region('bms', expected, actual)


def cinema_link(url, city):
    if not isinstance(url, str) or len(url) > 1200 or any(char.isspace() for char in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    matched = CINEMA_PATH.fullmatch(parts.path)
    if parts.scheme == 'https' and parts.netloc == 'seats.movie' and matched and bookmyshow_city_matches(city, matched[1]):
        return parts.path.rstrip('/'), matched[1], matched[2].upper()
    return None


class PublishedData(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.reading = False
        self.payload = []

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            self.reading = dict(attrs).get('id') == '__NUXT_DATA__'

    def handle_endtag(self, tag):
        if tag == 'script':
            self.reading = False

    def handle_data(self, data):
        if self.reading:
            self.payload = json.loads(data)

    def value(self, index):
        if type(index) is not int or not 0 <= index < len(self.payload):
            return None
        value = self.payload[index]
        if isinstance(value, list) and len(value) == 2 and value[0] in ('ShallowReactive', 'Reactive', 'Ref'):
            nested = value[1]
            return self.payload[nested] if type(nested) is int and 0 <= nested < len(self.payload) else None
        return value

    def decode(self, index, depth=0):
        if depth > 20:
            return None
        value = self.value(index)
        if isinstance(value, dict):
            return {key: self.decode(item, depth + 1) for key, item in value.items()}
        if isinstance(value, list):
            return [self.decode(item, depth + 1) for item in value]
        return value

    def snapshot(self, payload_key):
        root = self.value(0)
        data = self.value(json_field(root, 'data'))
        return self.decode(json_field(data, payload_key))


def snapshot(url, key, city, date_code, now):
    html = read_url(url, 'text/html').decode('utf-8', errors='replace')
    data = PublishedData()
    try:
        data.feed(html)
        parsed = data.snapshot(key) if isinstance(data.payload, list) else None
        meta = json_field(parsed, 'meta')
        fetched = datetime.fromisoformat(json_field(meta, 'fetched_at'))
    except (TypeError, ValueError, RecursionError):
        raise SourceError('seats.movie did not return a readable snapshot.') from None
    if json_field(meta, 'sources', 'bookmyshow') != 'ok':
        raise SourceError('seats.movie did not return BookMyShow data for this check.')
    if not bookmyshow_city_matches(city, json_field(meta, 'city')) or json_field(meta, 'date') != date_code:
        raise SourceError('seats.movie returned BookMyShow data for a different city or date.')
    if fetched.utcoffset() is None or not now - timedelta(minutes=20) <= fetched <= now + timedelta(minutes=2):
        raise SourceError('The BookMyShow snapshot from seats.movie is out of date.')
    return json_field(parsed, 'data')


def matching_shows(selection, listing, now):
    events = json_field(listing, 'events')
    movie_key = match_key(selection.movie)
    if not isinstance(events, list) or not movie_key:
        return

    titled = [event for event in events if isinstance(json_field(event, 'title'), str)]
    matches = [event for event in titled if match_key(event['title']) == movie_key]
    if not matches:
        # A user may enter a full subtitle such as Doomsday. Require one published title at this cinema.
        matches = [event for event in titled if match_key(event['title'].rpartition(':')[2]) == movie_key]
        if len({match_key(event['title']) for event in matches}) != 1:
            return

    for event in matches:
        for variant in json_field(event, 'variants') or []:
            event_code = json_field(variant, 'event_code')
            if not isinstance(event_code, str) or not re.fullmatch(r'ET[0-9]+', event_code):
                continue
            language = json_field(variant, 'language') or ''
            show_format = json_field(variant, 'dimension') or ''
            language = language if isinstance(language, str) else ''
            show_format = show_format if isinstance(show_format, str) else ''
            if not matches_variant(selection, language, show_format):
                continue
            for show in json_field(variant, 'shows') or []:
                clock = matching_clock(selection, json_field(show, 'show_datetime'), now)
                session = json_field(show, 'session_id')
                if clock and isinstance(session, str) and re.fullmatch(r'[0-9]+', session):
                    yield CinemaShow(clock, session, event_code, show, language, show_format)


def row_inventory(rows, selection):
    labels = []
    longest_group = []
    geometry_missing = False
    for row in rows:
        label = json_field(row, 'label')
        if json_field(row, 'is_spacer') is True or not isinstance(label, str) or label.strip().upper() != selection.row:
            continue
        seats = json_field(row, 'seats')
        if not isinstance(seats, list):
            return 'unknown', (), 'The seat map is incomplete for this row.'
        positions = []
        for seat in seats:
            label = json_field(seat, 'label')
            if json_field(seat, 'is_aisle') is True:
                continue
            if json_field(seat, 'sellable') is True and json_field(seat, 'status') == 'available':
                if not isinstance(label, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,16}', label):
                    return 'unknown', (), 'The seat map is incomplete for this row.'
                labels.append(label.upper())
                if selection.adjacent:
                    column = json_field(seat, 'column')
                    if type(column) is int and column >= 0:
                        positions.append((column, json_field(seat, 'area_id'), label.upper()))
                    else:
                        geometry_missing = True
        if selection.adjacent:
            group = []
            previous_column, previous_area = -2, None
            for column, area, label in sorted(positions, key=lambda seat: seat[0]):
                if column != previous_column + 1 or area != previous_area or label in group:
                    group = []
                group.append(label)
                if len(group) > len(longest_group):
                    longest_group = group.copy()
                previous_column, previous_area = column, area
    seats = tuple(dict.fromkeys(labels))
    if selection.adjacent:
        if len(longest_group) < selection.count <= len(seats) and geometry_missing:
            return 'unknown', (), 'The seat map does not give enough position data to check adjacent seats.'
        seats = tuple(longest_group)
    row_status = 'available' if len(seats) >= selection.count else 'unavailable'
    return row_status, seats, ''


def show_links(show, city, venue, date_code):
    params = urlencode({'date': date_code, 'event': show.event_code})
    url = f'{SEATS_SITE}/{city}/show/{venue}/{show.session}?{params}'
    link = show.data.get('booking_url')
    return url, link if official_link('bms', link) else url


def available_row(selection, show, base, city, venue, date_code, now, cache):
    if show.data.get('free_seating') is True:
        return replace(base, note='This show uses free seating.')
    url, _ = show_links(show, city, venue, date_code)
    key = f'/api/layout/{venue}/{show.session}?city={city}&date={date_code}'
    try:
        layout, checked = cache.read(url, key, city, date_code, now)
    except SourceError as error:
        if error.retry_after:
            raise
        return replace(base, note='The seat map is unavailable for this show.')
    if (json_field(layout, 'source') != 'bookmyshow' or json_field(layout, 'grid_available') is not True
            or json_field(layout, 'venue_code') != venue or json_field(layout, 'session_id') != show.session
            or json_field(layout, 'event_code') != show.event_code
            or json_field(layout, 'show_datetime') != show.data.get('show_datetime')):
        return replace(base, note='The seat map is unavailable for this show.')
    rows = json_field(layout, 'rows')
    if not isinstance(rows, list) or not rows:
        return replace(base, note='The seat map is unavailable for this show.')
    status, seats, note = row_inventory(rows, selection)
    return replace(base, row=status, seats=seats, note=note, checked_at=checked.isoformat())


def cinema_listing(selection, cinema, now, cache=None):
    path, city, venue = cinema
    date_code = selection.date.replace('-', '')
    key = f'/api/venues/{venue}/showtimes?city={city}&date={date_code}'
    cache = cache if cache is not None else PublicSnapshots()
    listing, _ = cache.read(f'{SEATS_SITE}{path}?date={date_code}', key, city, date_code, now)
    name = json_field(listing, 'venue', 'name')
    if (json_field(listing, 'venue', 'source') != 'bookmyshow' or json_field(listing, 'venue', 'venue_code') != venue
            or json_field(listing, 'date_code') != date_code
            or not isinstance(name, str) or match_key(name) != match_key(selection.theatre)):
        return date_code, None
    return date_code, listing


def bookmyshow_showtimes(selection, now):
    cinema = cinema_link(selection.url, selection.listing_city)
    if cinema is None:
        return ()
    _, listing = cinema_listing(selection, cinema, now)
    return tuple(sorted({show.clock for show in matching_shows(selection, listing, now)}))


def check_bookmyshow(selection, now, layout_offset, *, previous=(), poll_seconds=60, cache=None):
    cinema = cinema_link(selection.url, selection.listing_city)
    if cinema is None:
        return Availability('unknown', url=selection.url, note='Add the seats.movie cinema page for BookMyShow checks, or configure a feed.'), 0
    _, city, venue = cinema
    cache = cache if cache is not None else PublicSnapshots()
    date_code, listing = cinema_listing(selection, cinema, now, cache)
    if listing is None:
        return Availability('unknown', url=selection.url, note='Use the full cinema name as shown on seats.movie.'), 0

    matches = sorted({show.key: show for show in matching_shows(selection, listing, now)}.values(),
                     key=lambda show: (show.clock, show.key))
    open_shows = [show for show in matches if show.booking == 'open']
    rounds = (len(open_shows) + MAPS_PER_CHECK - 1) // MAPS_PER_CHECK
    cutoff = now - timedelta(seconds=min(20 * 60, max(120, (rounds + 1) * poll_seconds)))
    prior = {show.key: show for show in previous if show.checked_at and datetime.fromisoformat(show.checked_at) >= cutoff}
    checked = {}
    for show in matches:
        _, link = show_links(show, city, venue, date_code)
        base = ShowAvailability(show.key, show.clock, show.booking, url=link, language=show.language, format=show.format)
        old = prior.get(show.key)
        if show.booking == 'sold_out':
            base = replace(base, row='unavailable', checked_at=now.isoformat())
        elif show.booking == 'open' and old and old.booking == 'open' and old.show == show.clock:
            base = replace(base, row=old.row, seats=tuple(old.seats), note=old.note, checked_at=old.checked_at)
        checked[show.key] = base

    retry_after = 0
    if open_shows:
        start = layout_offset % len(open_shows)
        rotated = open_shows[start:] + open_shows[:start]
        for show in rotated[:MAPS_PER_CHECK]:
            try:
                checked[show.key] = available_row(selection, show, checked[show.key], city, venue, date_code, now, cache)
            except SourceError as error:
                retry_after = error.retry_after
                break

    statuses = tuple(checked.values())
    if not open_shows:
        if statuses and all(show.booking == 'sold_out' for show in statuses):
            return Availability('sold_out', 'unavailable', url=selection.url, shows=statuses), retry_after
        return Availability('unconfirmed', url=selection.url, shows=statuses,
                            note='The seats.movie listing has no confirmed bookable BookMyShow match.'), retry_after
    best = next((show for show in statuses if show.row == 'available'), None)
    if best is None and all(show.row == 'unavailable' for show in statuses):
        best = max((show for show in statuses if show.booking == 'open'), key=lambda show: len(show.seats))
    if best is not None:
        return Availability('open', best.row, best.show, best.seats, best.url, best.note,
                            best.language, best.format, statuses), retry_after
    first = checked[open_shows[0].key]
    note = first.note if len(open_shows) == 1 and first.note else 'The row has not been confirmed across all matching seat maps.'
    return Availability('open', show=first.show, url=first.url, note=note, language=first.language,
                        format=first.format, shows=statuses), retry_after
