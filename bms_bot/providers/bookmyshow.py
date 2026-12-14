import json
import re
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit

from .ticket_sources import (
    Availability, SeatGroup, ShowAvailability, ShowtimeOptions, ShowtimeSlot, SourceError, json_field, match_key,
    matches_variant, matching_clock, official_link, read_url, same_region, screen_matches, seat_price,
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
    def screen(self):
        name = self.data.get('screen_name')
        return name.strip() if isinstance(name, str) and len(name) <= 100 else ''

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


def event_ids(event):
    return {code for variant in json_field(event, 'variants') or ()
            if isinstance(code := json_field(variant, 'event_code'), str) and re.fullmatch(r'ET[0-9]+', code)}


def matching_events(selection, listing):
    events = json_field(listing, 'events')
    movie_key = match_key(selection.movie)
    if not isinstance(events, list):
        return ()

    titled = [event for event in events if isinstance(json_field(event, 'title'), str)]
    if selection.movie_ids:
        return tuple(event for event in titled if event_ids(event).intersection(selection.movie_ids))
    if not movie_key:
        return ()
    matches = [event for event in titled if match_key(event['title']) == movie_key]
    if not matches:
        # A user may enter a full subtitle such as Doomsday. Require one published title at this cinema.
        matches = [event for event in titled if match_key(event['title'].rpartition(':')[2]) == movie_key]
        if len({match_key(event['title']) for event in matches}) != 1:
            return ()
    return tuple(matches)


def matching_shows(selection, listing, now):
    for event in matching_events(selection, listing):
        for variant in json_field(event, 'variants') or []:
            event_code = json_field(variant, 'event_code')
            if not isinstance(event_code, str) or not re.fullmatch(r'ET[0-9]+', event_code):
                continue
            if selection.session_id and selection.movie_ids and event_code not in selection.movie_ids:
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
                if (clock and isinstance(session, str) and re.fullmatch(r'[0-9]+', session)
                        and (not selection.session_id or selection.session_id == session)
                        and screen_matches(selection, json_field(show, 'screen_name'))):
                    yield CinemaShow(clock, session, event_code, show, language, show_format)


def row_inventory(rows, selection):
    labels = []
    longest_group = []
    geometry_missing = False
    incomplete = False
    incomplete_note = 'The seat map is incomplete.' if selection.any_row else 'The seat map is incomplete for this row.'
    for row in rows:
        label = json_field(row, 'label')
        if (json_field(row, 'is_spacer') is True or not isinstance(label, str)
                or (not selection.any_row and label.strip().upper() != selection.row)):
            continue
        seats = json_field(row, 'seats')
        if not isinstance(seats, list):
            if not selection.any_row:
                return 'unknown', (), incomplete_note
            incomplete = True
            continue
        positions = []
        row_labels = []
        row_geometry_missing = False
        for seat in seats:
            label = json_field(seat, 'label')
            if json_field(seat, 'is_aisle') is True:
                continue
            if json_field(seat, 'sellable') is True and json_field(seat, 'status') == 'available':
                if not isinstance(label, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,16}', label):
                    if not selection.any_row:
                        return 'unknown', (), incomplete_note
                    incomplete = True
                    continue
                row_labels.append(label.upper())
                if selection.adjacent:
                    column = json_field(seat, 'column')
                    if type(column) is int and column >= 0:
                        positions.append((column, json_field(seat, 'area_id'), label.upper()))
                    else:
                        row_geometry_missing = True
        labels.extend(row_labels)
        if selection.adjacent:
            if row_geometry_missing and (not selection.any_row or len(set(row_labels)) >= selection.count):
                geometry_missing = True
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
    if incomplete and len(seats) < selection.count:
        return 'unknown', (), incomplete_note
    row_status = 'available' if len(seats) >= selection.count else 'unavailable'
    return row_status, seats, ''


def seat_areas(layout):
    areas = json_field(layout, 'areas')
    published = {}
    for item in areas if isinstance(areas, list) else ():
        area, name = json_field(item, 'area_id'), json_field(item, 'name')
        if isinstance(area, (str, int)) and isinstance(name, str) and match_key(name):
            published[str(area)] = (name.strip(), json_field(item, 'price'))
    return published


def rows_by_area(rows, areas):
    for row in rows:
        label = json_field(row, 'label')
        if json_field(row, 'is_spacer') is True or not isinstance(label, str):
            continue
        if not isinstance(row.get('seats'), list):
            yield {**row, 'area_id': '', 'category': ''}
            continue
        groups = {}
        for seat in row['seats']:
            if not isinstance(seat, dict) or seat.get('is_aisle') is True:
                continue
            area = seat.get('area_id')
            key = str(area) if isinstance(area, (str, int)) else ''
            groups.setdefault(key, []).append(seat)
        aisles = [seat for seat in row['seats'] if json_field(seat, 'is_aisle') is True]
        for key, seats in groups.items():
            name, price = areas.get(key, ('', None))
            yield {**row, 'area_id': key, 'category': name, 'category_price': price, 'seats': seats + aisles}


def layout_seat_price(row, seat):
    published = json_field(seat, 'price')
    return seat_price(published if published is not None else json_field(row, 'category_price'))


def rows_within_budget(rows, selection):
    limit = selection.max_seat_price
    if limit is None:
        return row_inventory(rows, selection)

    def priced_rows(include_unpriced):
        for row in rows:
            if not isinstance(row.get('seats'), list):
                yield row
                continue
            seats = []
            for seat in row['seats']:
                if seat.get('is_aisle') is not True and seat.get('status') == 'available':
                    price = layout_seat_price(row, seat)
                    if (price is None and not include_unpriced) or (price is not None and price > limit):
                        seat = {**seat, 'status': 'outside_budget'}
                seats.append(seat)
            yield {**row, 'seats': seats}

    result = row_inventory(priced_rows(False), selection)
    if result[0] != 'available' and row_inventory(priced_rows(True), selection)[0] == 'available':
        scope = '' if selection.any_row else ' in this row'
        return 'unknown', (), f'The source has not verified prices for enough seats{scope}.'
    if result[0] == 'unavailable':
        return result[0], result[1], 'Not enough seats meet the price ceiling.'
    return result


def categorized_row_inventory(layout, selection):
    areas = seat_areas(layout)
    rows = tuple({**row, 'category_unverified': True} if len(areas) > 1 and not row.get('area_id') else row
                 for row in rows_by_area(layout['rows'], areas))
    category = match_key(selection.seat_category)
    if category:
        if not any(match_key(name) == category for name, _ in areas.values()):
            return 'unknown', (), f'This seat map does not verify the category “{selection.seat_category}”.', '', ()
        filtered = tuple(row for row in rows if match_key(row.get('category', '')) == category)
    else:
        filtered = rows

    if selection.any_row:
        if not filtered:
            return 'unknown', (), 'No matching rows could be verified on this seat map.', '', ()
        status, seats, note = rows_within_budget(filtered, selection)
        if category and status == 'unavailable' and any(not row.get('category') for row in rows):
            return 'unknown', (), 'Some seats have no verified category.', '', ()
        return status, seats, note, filtered[0]['category'] if category else '', filtered

    matches = [row for row in filtered if row['label'].strip().upper() == selection.row]
    if not matches:
        label = f' in {selection.seat_category}' if category else ''
        return 'unknown', (), f'Row {selection.row}{label} could not be found on this seat map.', '', ()
    checked = [(('unknown', (), 'Some seats in this row have no verified category.') if row.get('category_unverified')
                else rows_within_budget((row,), selection), row.get('category', '')) for row in matches]
    rank = {'available': 2, 'unknown': 1, 'unavailable': 0}
    (status, seats, note), name = max(checked, key=lambda result: (rank[result[0][0]], len(result[0][1])))
    if category and status == 'unavailable' and any(
        not row.get('category') and row['label'].strip().upper() == selection.row for row in rows
    ):
        return 'unknown', (), 'Some seats in this row have no verified category.', '', ()
    return status, seats, note, name, filtered


def nearby_seats(rows, selection):
    labels = [str(json_field(row, 'label') or '').strip().upper() for row in rows]
    preferred = {}
    for index, (label, row) in enumerate(zip(labels, rows)):
        if label == selection.row:
            preferred.setdefault(json_field(row, 'area_id'), []).append(index)
    choices = {}
    checked = True
    for index, (label, row) in enumerate(zip(labels, rows)):
        if label == selection.row or label not in selection.nearby_rows or json_field(row, 'is_spacer') is True:
            continue
        if json_field(row, 'category_unverified') is True:
            checked = False
            continue
        seats = json_field(row, 'seats')
        if not isinstance(seats, list):
            checked = False
            continue
        columns = {}
        for seat in seats:
            column = json_field(seat, 'column')
            if type(column) is not int or column < 0:
                checked = False
                continue
            columns.setdefault(column, []).append(seat)
        if not columns:
            continue
        geometry = [column for column, entries in columns.items()
                    if any(json_field(seat, 'is_aisle') is not True for seat in entries)]
        if not geometry:
            continue
        centre = (min(geometry) + max(geometry)) / 2
        references = preferred.get(json_field(row, 'area_id'), ())
        distance = min((abs(index - reference) for reference in references), default=selection.nearby_rows.index(label))
        category = json_field(row, 'category') or ''
        run = []
        previous_column, previous_area = -2, None
        for column, entries in sorted(columns.items()):
            seat = entries[0]
            number = json_field(seat, 'label')
            area = json_field(seat, 'area_id')
            area = area if isinstance(area, (str, int)) else None
            price = layout_seat_price(row, seat)
            if (len(entries) != 1 or json_field(seat, 'is_aisle') is True
                    or json_field(seat, 'sellable') is not True or json_field(seat, 'status') != 'available'
                    or not isinstance(number, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,16}', number)):
                run = []
                continue
            if selection.max_seat_price is not None and (price is None or price > selection.max_seat_price):
                if price is None:
                    checked = False
                run = []
                continue
            if column != previous_column + 1 or area != previous_area:
                run = []
            previous_column, previous_area = column, area
            run.append((column, number.upper(), price))
            run = run[-selection.count:]
            if len(run) < selection.count:
                continue
            names = tuple(seat[1] for seat in run)
            if len(set(names)) != len(names):
                continue
            total = sum(seat[2] for seat in run) if all(seat[2] is not None for seat in run) else None
            score = (distance, abs((run[0][0] + column) / 2 - centre), total if total is not None else float('inf'), names)
            if (index, area) not in choices or score < choices[index, area][0]:
                choices[index, area] = score, SeatGroup(label, names, total, category)
    return tuple(group for _, group in sorted(choices.values(), key=lambda item: item[0])[:3]), checked


def show_links(show, city, venue, date_code):
    params = urlencode({'date': date_code, 'event': show.event_code})
    url = f'{SEATS_SITE}/{city}/show/{venue}/{show.session}?{params}'
    link = show.data.get('booking_url')
    return url, link if official_link('bms', link) else url


def show_layout(show, city, venue, date_code, now, cache):
    url, _ = show_links(show, city, venue, date_code)
    key = f'/api/layout/{venue}/{show.session}?city={city}&date={date_code}'
    layout, checked = cache.read(url, key, city, date_code, now)
    if (json_field(layout, 'source') != 'bookmyshow' or json_field(layout, 'grid_available') is not True
            or json_field(layout, 'venue_code') != venue or json_field(layout, 'session_id') != show.session
            or json_field(layout, 'event_code') != show.event_code
            or json_field(layout, 'show_datetime') != show.data.get('show_datetime')):
        return None, checked
    rows = json_field(layout, 'rows')
    if not isinstance(rows, list) or not rows:
        return None, checked
    return layout, checked


def available_row(selection, show, base, city, venue, date_code, now, cache):
    if show.data.get('free_seating') is True:
        return replace(base, note='This show uses free seating.')
    try:
        layout, checked = show_layout(show, city, venue, date_code, now, cache)
    except SourceError as error:
        if error.retry_after:
            raise
        layout = None
    if layout is None:
        return replace(base, note='Seat map pending or unavailable for this show.')
    status, seats, note, category, rows = categorized_row_inventory(layout, selection)
    alternatives, alternatives_checked = (), False
    if selection.nearby_rows and status != 'unknown':
        alternatives, alternatives_checked = nearby_seats(rows, selection) if status == 'unavailable' else ((), True)
    return replace(base, row=status, seats=seats, note=note, checked_at=checked.isoformat(), seat_category=category,
                   category_checked=True,
                   alternatives=alternatives, alternatives_checked=alternatives_checked)


def cinema_listing(selection, cinema, now, cache=None):
    path, city, venue = cinema
    date_code = selection.date.replace('-', '')
    key = f'/api/venues/{venue}/showtimes?city={city}&date={date_code}'
    cache = cache if cache is not None else PublicSnapshots()
    listing, _ = cache.read(f'{SEATS_SITE}{path}?date={date_code}', key, city, date_code, now)
    name = json_field(listing, 'venue', 'name')
    if (json_field(listing, 'venue', 'source') != 'bookmyshow' or json_field(listing, 'venue', 'venue_code') != venue
            or json_field(listing, 'date_code') != date_code
            or not isinstance(name, str) or (selection.cinema_id.upper() != venue if selection.cinema_id
                                             else match_key(name) != match_key(selection.theatre))):
        return date_code, None
    return date_code, listing


def bookmyshow_showtime_options(selection, now):
    cinema = cinema_link(selection.url, selection.listing_city)
    if cinema is None:
        return ShowtimeOptions()
    _, listing = cinema_listing(selection, cinema, now)
    if listing is None:
        return ShowtimeOptions()
    titles = matching_events(selection, listing)
    ids = tuple(sorted(event_ids(titles[0]))) if len(titles) == 1 else ()
    sessions = tuple(sorted({ShowtimeSlot(show.clock, show.screen, show.language, show.format)
                             for show in matching_shows(selection, listing, now)},
                            key=lambda item: (item.clock, item.screen, item.language, item.format)))
    return ShowtimeOptions(tuple(sorted({item.clock for item in sessions})), ids, cinema[2], sessions)


def bookmyshow_showtimes(selection, now):
    return bookmyshow_showtime_options(selection, now).times


def bookmyshow_seat_options(selection, now):
    cinema = cinema_link(selection.url, selection.listing_city)
    if cinema is None:
        return (), ()
    _, city, venue = cinema
    cache = PublicSnapshots()
    date_code, listing = cinema_listing(selection, cinema, now, cache)
    shows = sorted(matching_shows(selection, listing, now), key=lambda show: (show.booking != 'open', show.clock))
    categories = {}
    rows = {}
    for show in shows[:MAPS_PER_CHECK]:
        if show.data.get('free_seating') is True:
            continue
        try:
            layout, _ = show_layout(show, city, venue, date_code, now, cache)
        except SourceError as error:
            if error.retry_after:
                if not categories:
                    raise
                break
            continue
        areas = seat_areas(layout)
        for name, _ in areas.values():
            categories.setdefault(match_key(name), name)
        if layout is not None:
            for row in rows_by_area(layout['rows'], areas):
                label = row['label'].strip().upper()
                if (re.fullmatch(r'[A-Z0-9-]{1,16}', label) and
                        (not selection.seat_category or match_key(row.get('category', '')) == match_key(selection.seat_category))):
                    rows.setdefault(label, None)
    return tuple(sorted(categories.values(), key=str.casefold)), tuple(rows)


def bookmyshow_seat_categories(selection, now):
    return bookmyshow_seat_options(selection, now)[0]


def bookmyshow_link_details(selection, now):
    cinema = cinema_link(selection.url, selection.listing_city)
    if cinema is None:
        return {}
    _, listing = cinema_listing(selection, cinema, now)
    if listing is None:
        return {}
    details = {'theatre': listing['venue']['name'], 'cinema_id': cinema[2]}
    events = matching_events(selection, listing)
    if len(events) == 1:
        details['movie'] = events[0]['title']
    shows = tuple(matching_shows(selection, listing, now))
    if len(shows) == 1:
        details.update(time=shows[0].clock, language=shows[0].language, format=shows[0].format, screen=shows[0].screen)
    return details


def check_bookmyshow(selection, now, layout_offset, *, previous=(), poll_seconds=60, cache=None, include_seats=True):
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
    events = matching_events(selection, listing)
    ids = (selection.movie_ids if selection.session_id else tuple(sorted(event_ids(events[0])))) if len(events) == 1 else ()
    identity = {'movie_ids': ids, 'cinema_id': venue}
    open_shows = [show for show in matches if show.booking == 'open']
    rounds = (len(open_shows) + MAPS_PER_CHECK - 1) // MAPS_PER_CHECK
    cutoff = now - timedelta(seconds=min(20 * 60, max(120, (rounds + 1) * poll_seconds)))
    prior = {show.key: show for show in previous if show.checked_at and datetime.fromisoformat(show.checked_at) >= cutoff}
    checked = {}
    for show in matches:
        _, link = show_links(show, city, venue, date_code)
        pending_note = 'Seat map queued for a later check.' if show.booking == 'open' else ''
        base = ShowAvailability(show.key, show.clock, show.booking, url=link, language=show.language, format=show.format,
                                cinema_id=venue, screen=show.screen, note=pending_note)
        old = prior.get(show.key)
        if show.booking == 'sold_out':
            known_category = old.seat_category if old else ''
            verified = not selection.seat_category or match_key(known_category) == match_key(selection.seat_category)
            if verified:
                base = replace(base, row='unavailable', checked_at=now.isoformat(), seat_category=known_category,
                               category_checked=True,
                               alternatives_checked=bool(selection.nearby_rows))
        elif show.booking == 'open' and old and old.category_checked and old.booking == 'open' and old.show == show.clock:
            base = replace(base, row=old.row, seats=tuple(old.seats), note=old.note, checked_at=old.checked_at,
                           alternatives=old.alternatives, alternatives_checked=old.alternatives_checked,
                           seat_category=old.seat_category, category_checked=True)
        checked[show.key] = base

    retry_after = 0
    if include_seats and open_shows:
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
            row = 'unavailable' if all(show.row == 'unavailable' for show in statuses) else 'unknown'
            return Availability('sold_out', row, url=selection.url, shows=statuses, **identity), retry_after
        note = ('The listing could not verify a bookable show on the selected screen.' if selection.screen
                else 'The seats.movie listing has no confirmed bookable BookMyShow match.')
        return Availability('unconfirmed', url=selection.url, shows=statuses, note=note, **identity), retry_after
    best = next((show for show in statuses if show.row == 'available'), None)
    nearby = next((show for show in statuses if show.alternatives), None)
    if best is None and all(show.row == 'unavailable' for show in statuses):
        best = nearby or max((show for show in statuses if show.booking == 'open'), key=lambda show: len(show.seats))
    if best is not None:
        return Availability('open', best.row, best.show, best.seats, best.url, best.note,
                            best.language, best.format, statuses, alternatives=best.alternatives,
                            alternatives_checked=best.alternatives_checked, seat_category=best.seat_category, screen=best.screen,
                            **identity), retry_after
    first = nearby or checked[open_shows[0].key]
    note = first.note if len(open_shows) == 1 and first.note else 'The row has not been confirmed across all matching seat maps.'
    return Availability('open', show=first.show, url=first.url, note=note, language=first.language,
                        format=first.format, shows=statuses, alternatives=first.alternatives,
                        alternatives_checked=bool(nearby), seat_category=first.seat_category, screen=first.screen, **identity), retry_after
