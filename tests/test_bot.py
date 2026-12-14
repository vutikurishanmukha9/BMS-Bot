import json
import re
import tempfile
import threading
import unittest
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from bms_bot import runtime, telegram_views
from bms_bot.providers import bookmyshow, district_seats, listing_lookup, ticket_sources
from bms_bot.providers.bookmyshow import PublicSnapshots, bookmyshow_showtime_options, bookmyshow_showtimes, check_bookmyshow
from bms_bot.providers.district_seats import DistrictSeatMaps, is_selected_show, parse_layout
from bms_bot.providers.listing_lookup import Listing, district_theatre_listings, listing_directory
from bms_bot.providers.seat_matching import categorized_row_inventory, nearby_seats, row_inventory
from bms_bot.providers.ticket_sources import (
    ANY_ROW, IST, Availability, DistrictPages, SeatGroup, Selection, ShowAvailability, ShowtimeOptions, ShowtimeSlot,
    SourceError, check_district, check_feed, city_slug, district_availability, district_showtimes, match_key,
)
from bms_bot.runtime import (
    Monitor, Telegram, TelegramError, clear_chat_messages, database, handle_command, handle_manage_callback,
    handle_update, handle_watch_callback, initialize, main, parse_watch, receive, remember_chat_message, run_supervised,
    save_result, watch_status,
)
from bms_bot.telegram_views import ListingRequest, availability_message, watch_question


NOW = datetime(2026, 12, 13, 10, tzinfo=IST)
DATE = '2026-12-17'
DISTRICT_URL = 'https://www.district.in/movies/example-movie-tickets-in-hyderabad-MV1234'
SELECTION = Selection('district', 'Example', 'Hyderabad', 'Example Cinema', DATE, '19:30', 'J', 2, DISTRICT_URL)
THEATRE = {'name': 'Example Cinema'}


def district_script(*, start=f'{DATE}T19:30:00+05:30', theatre=THEATRE, inventory='InStock'):
    movie = {'@type': 'Movie', 'name': 'Example', 'url': DISTRICT_URL}
    show = {'@type': 'ScreeningEvent', 'eventStatus': 'https://schema.org/EventScheduled',
            'location': theatre, 'workPresented': movie, 'startDate': start,
            'offers': {'availability': f'https://schema.org/{inventory}', 'url': DISTRICT_URL}}
    return ''.join(f'<script type="application/ld+json">{json.dumps(data)}</script>' for data in (movie, show))


def district_page(*, active, sessions, city='hyderabad', schema=()):
    movie = {'@type': 'Movie', 'name': 'Example', 'url': DISTRICT_URL, 'inLanguage': ['English', 'Hindi']}
    groups = [{'fmtGrpId': 'Eng1', 'language': 'English'}, {'fmtGrpId': 'Hin2', 'language': 'Hindi'}]
    cinema = {'entityName': THEATRE['name'], 'sessions': sessions}
    state = {'movieContents': {'1234': {'name': movie['name'], 'languageFormatGroups': groups}},
             'movieSessions': {active.casefold() + DATE: {'searchDate': DATE, 'arrangedSessions': [cinema]}},
             'mdpV2MovieData': {'1234': {'frmtid': active}}}
    data = {'cityName': city, 'contentId': '1234', 'serverState': state}
    page = {'props': {'pageProps': {'data': data}}}
    return (f'<script type="application/ld+json">{json.dumps([movie, *schema])}</script>'
            f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(page)}</script>').encode()


def seats_page(key, data, city='hyderabad', date_code='20261217'):
    records = []

    def encode(value):
        index = len(records)
        records.append(None)
        if isinstance(value, dict):
            value = {field: encode(item) for field, item in value.items()}
        elif isinstance(value, list):
            value = [encode(item) for item in value]
        records[index] = value
        return index

    meta = {'sources': {'bookmyshow': 'ok'}, 'city': city, 'date': date_code, 'fetched_at': NOW.isoformat()}
    encode({'data': {key: {'meta': meta, 'data': data}}})
    return f'<script id="__NUXT_DATA__" type="application/json">{json.dumps(records)}</script>'.encode()


class SourceTests(unittest.TestCase):
    def test_movie_directory_scopes_movies_to_platform_and_booking_region(self):
        entries = [
            {'title': 'Shared Movie', 'source': 'district', 'codes': {'bookmyshow': 'ET101', 'district': '1'}},
            {'title': 'District Only', 'source': 'district', 'event_code': 'ET102', 'codes': {'district': '2'}},
            {'title': 'BookMyShow Only', 'source': 'bookmyshow', 'event_code': 'ET103'},
        ]
        bms_url = 'https://seats.movie/rajahmundry'
        bms_html = seats_page('/api/movies?city=rajahmundry', entries, 'rajamahendravaram-rajahmundry')
        district_url = 'https://www.district.in/movies/kakinada-movie-tickets'
        movie_url = DISTRICT_URL.replace('hyderabad', 'kakinada')
        items = [
            {'item': {'@type': 'Movie', 'name': 'Local Movie', 'url': movie_url}},
            {'item': {'@type': 'Movie', 'name': 'Different City', 'url': DISTRICT_URL}},
        ]
        document = json.dumps({'@type': 'ItemList', 'itemListElement': items})
        district_html = f'<script type="application/ld+json">{document}</script>'.encode()
        with patch.object(listing_lookup, 'read_url', side_effect=lambda url, _: {bms_url: bms_html, district_url: district_html}[url]) as read:
            movies = listing_lookup.movie_directory('bms', 'rajahmundry', -5)
            self.assertEqual([(movie.code, movie.name) for movie in movies],
                             [('et101', 'Shared Movie'), ('et103', 'BookMyShow Only')])
            self.assertEqual(listing_lookup.movie_directory('district', 'kakinada', -5),
                             (Listing('mv1234', 'Local Movie', movie_url, 'kakinada'),))
            self.assertEqual([call.args[0] for call in read.call_args_list], [bms_url, district_url])
        wrong_city = seats_page('/api/movies?city=rajahmundry', entries, 'hyderabad')
        self.assertEqual(listing_lookup.bookmyshow_movies(wrong_city.decode(), 'rajahmundry'), ())

    def test_movie_directory_resolves_city_aliases_without_guessing_ambiguous_regions(self):
        regions = [
            {'slug': 'vizag-visakhapatnam', 'name': 'Vizag (Visakhapatnam)', 'state': 'Andhra Pradesh'},
            {'slug': 'pithapuram', 'name': 'Pithapuram', 'state': 'Andhra Pradesh'},
            {'slug': 'bilaspur', 'name': 'Bilaspur', 'state': 'Chhattisgarh'},
            {'slug': 'bilaspur-himachal-pradesh', 'name': 'Bilaspur (Himachal Pradesh)', 'state': 'Himachal Pradesh'},
        ]
        sitemap = b'''<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
            <url><loc>https://www.district.in/movies/vizag-movie-tickets</loc></url>
            <url><loc>https://www.district.in/movies/bilaspur-movie-tickets</loc></url>
            <url><loc>https://example.com/movies/visakhapatnam-movie-tickets</loc></url>
        </urlset>'''
        sources = {listing_lookup.DISTRICT_REGION_SITEMAP: sitemap, 'https://seats.movie/api/cities': json.dumps(regions).encode()}
        pithapuram_movie = Listing('et1', 'Town Movie', '', 'pithapuram')
        vizag_movie = Listing('mv1', 'City Movie', DISTRICT_URL.replace('hyderabad', 'vizag'), 'vizag')
        catalogs = {('bms', 'pithapuram'): (pithapuram_movie,), ('district', 'vizag'): (vizag_movie,)}

        def lookup(platform, city, period):
            if city == 'visakhapatnam':
                raise SourceError('Redirected', status=301)
            return catalogs.get((platform, city), ())

        with patch.object(listing_lookup, 'read_url', side_effect=lambda url, _: sources[url]) as read, \
                patch.object(listing_lookup, 'movies_in_region', side_effect=lookup) as catalog:
            self.assertEqual(listing_lookup.movie_directory('bms', 'pithapuram-andhra-pradesh', -2881), (pithapuram_movie,))
            self.assertEqual(listing_lookup.movie_directory('district', 'visakhapatnam', -2881), (vizag_movie,))
            self.assertEqual(listing_lookup.movie_directory('district', 'bilaspur-himachal-pradesh', -2881), ())
        self.assertNotIn(('district', 'bilaspur', -2881), [call.args for call in catalog.call_args_list])
        self.assertCountEqual([call.args[0] for call in read.call_args_list], sources)

    def test_any_row_combines_seats_and_keeps_adjacent_groups_within_one_row(self):
        layout = parse_layout([
            ('available seat, class EXECUTIVE, row F, column 11, price 212', '10'),
            ('available seat, class EXECUTIVE, row G, column 11, price 200', '10'),
            ('available seat, class BALCONY, row H, column 12', '11'),
        ])
        selection = replace(SELECTION, row=ANY_ROW)
        self.assertEqual(categorized_row_inventory(layout, selection)[:2], ('available', ('F10', 'G10', 'H11')))
        self.assertEqual(categorized_row_inventory(layout, replace(selection, adjacent=True))[0], 'unavailable')
        self.assertEqual(categorized_row_inventory(layout, replace(selection, seat_category='EXECUTIVE'))[:2],
                         ('available', ('F10', 'G10')))
        self.assertEqual(categorized_row_inventory(layout, replace(selection, max_seat_price=200))[0], 'unknown')
        layout['rows'].append({'label': 'J', 'seats': None})
        self.assertEqual(categorized_row_inventory(layout, selection)[0], 'available')
        self.assertEqual(categorized_row_inventory(layout, replace(selection, count=4))[0], 'unknown')

    def test_feed_confirms_any_row_scope_before_using_its_seat_inventory(self):
        selection = replace(SELECTION, row=ANY_ROW)
        response = {'booking': 'open', 'show_time': selection.time, 'available_seats': ['F10', 'G10']}
        with patch.object(ticket_sources, 'read_url', side_effect=lambda *_: json.dumps(response).encode()) as read:
            limited = check_feed(selection, 'https://example.com/check', '', NOW)
            self.assertEqual((limited.booking, limited.row), ('open', 'unknown'))
            self.assertEqual(parse_qs(urlsplit(read.call_args.args[0]).query)['row'], [ANY_ROW])
            response['row'] = ANY_ROW
            verified = check_feed(selection, 'https://example.com/check', '', NOW)
            self.assertEqual((verified.row, verified.seats), ('available', ('F10', 'G10')))

    def test_district_seat_labels_use_printed_numbers_and_keep_grid_positions(self):
        layout = parse_layout([
            ('unavailable seat, class EXECUTIVE, row G, column 9', ''),
            ('available  seat, class EXECUTIVE, row G, column 11, price 212  ', '10'),
            ('available  seat, class EXECUTIVE, row G, column 13, price 212  ', 'G12'),
        ])
        selection = replace(SELECTION, row='G', count=2, max_seat_price=212)
        self.assertEqual(categorized_row_inventory(layout, selection)[:2], ('available', ('G10', 'G12')))
        self.assertEqual(categorized_row_inventory(layout, replace(selection, adjacent=True))[0], 'unavailable')
        self.assertIsNone(parse_layout([('available seat, class EXECUTIVE, row G, column 11', '')]))
        self.assertTrue(is_selected_show('selected 11:15 AM 3D English', '11:15'))
        self.assertFalse(is_selected_show('selected 11:15 PM 3D English', '11:15'))

    def test_district_theatre_directory_keeps_city_scoped_cinemas_and_movie_names(self):
        cinema = {'entity_type': 'cinema', 'ItemDetails': {'CinemaData': {'cinema_id': 42, 'cinema_name': 'Example Cinema'}},
                  'children': [{'ItemDetails': {'MovieData': {'name': 'Example'}}}]}
        rail = {'snippet_type': 'rail_type_theatre_listing_v2', 'items': [cinema, dict(cinema, entity_type='movie')]}
        page = {'cityName': 'guwahati', 'serverState': {'EDSResponse': {'rails': [rail, rail]}}}
        data = {'props': {'pageProps': {'data': page}}}
        html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
        self.assertEqual(district_theatre_listings(html, 'guwahati'),
                         (Listing('42', 'Example Cinema', '', 'guwahati', ('Example',)),))
        self.assertEqual(district_theatre_listings(html, 'vizag'), ())

    def test_screen_metadata_distinguishes_simultaneous_bookmyshow_sessions(self):
        selection = replace(SELECTION, platform='bms', city='Vizag', time='*',
                            url='https://seats.movie/vizag/cinemas/example-cinema-exam')
        event = {'title': selection.movie, 'variants': [
            {'event_code': 'ET101', 'language': 'English', 'dimension': '3D', 'shows': [
                {'session_id': '401', 'screen_name': 'Jagadamba', 'show_datetime': f'{DATE}T08:00:00+05:30',
                 'availability': 'available', 'free_seating': True}]},
            {'event_code': 'ET102', 'language': 'Telugu', 'dimension': '2D', 'shows': [
                {'session_id': '402', 'screen_name': 'Ramadevi 4K', 'show_datetime': f'{DATE}T08:00:00+05:30',
                 'availability': 'available', 'free_seating': True}]}]}
        listing = {'venue': {'venue_code': 'EXAM', 'name': selection.theatre, 'source': 'bookmyshow'},
                   'date_code': '20261217', 'events': [event]}
        key = '/api/venues/EXAM/showtimes?city=vizag&date=20261217'
        with patch.object(bookmyshow, 'read_url', return_value=seats_page(key, listing, 'vizag-visakhapatnam')):
            options = bookmyshow_showtime_options(selection, NOW)
            self.assertEqual(options.times, ('08:00',))
            self.assertEqual([(item.screen, item.language) for item in options.sessions],
                             [('Jagadamba', 'English'), ('Ramadevi 4K', 'Telugu')])
            result, _ = check_bookmyshow(replace(selection, screen='RAMADEVI 4K'), NOW, 0)
            self.assertEqual((result.screen, result.language, tuple(show.key for show in result.shows)),
                             ('Ramadevi 4K', 'Telugu', ('ET102:402',)))
            missing, _ = check_bookmyshow(replace(selection, screen='Different screen'), NOW, 0)
            self.assertEqual(missing.booking, 'unconfirmed')

    def test_price_ceiling_cannot_join_seats_across_an_expensive_middle_seat(self):
        area = {'area_id': 'A', 'name': 'Balcony'}
        seats = [dict(label=f'J{i}', column=i, area_id='A', sellable=True, status='available', price=price)
                 for i, price in enumerate((150, 280, 150), 1)]
        layout = {'areas': [area], 'rows': [{'label': 'J', 'seats': seats}]}
        scope = replace(SELECTION, seat_category='Balcony', adjacent=True, max_seat_price=200)
        self.assertEqual(categorized_row_inventory(layout, scope)[0], 'unavailable')
        seats[1]['price'] = None
        self.assertEqual(categorized_row_inventory(layout, scope)[0], 'unknown')
        seats[1]['price'] = 199
        self.assertEqual(categorized_row_inventory(layout, scope)[0], 'available')

        response = {'booking': 'open', 'show_time': '19:30', 'screen': 'Ramadevi 4K', 'seat_category': 'Balcony',
                    'available_seats': ['J1', 'J2', 'J3'], 'adjacent_groups': [['J1', 'J2', 'J3']],
                    'seat_prices': {'J1': 150, 'J2': 280, 'J3': 150}, 'seat_rows': ['J', 'K']}
        scope = replace(scope, screen='Ramadevi 4K')
        with patch.object(ticket_sources, 'read_url', return_value=json.dumps(response)) as read:
            result = check_feed(scope, 'https://example.com/check', '', NOW, include_rows=True)
            self.assertEqual((result.row, result.seat_rows), ('unavailable', ('J', 'K')))
            self.assertIn('max_seat_price=200', read.call_args.args[0])
            read.return_value = json.dumps(response | {'seat_prices': {'J1': 150, 'J3': 150}})
            self.assertEqual(check_feed(scope, 'https://example.com/check', '', NOW).row, 'unknown')
            read.return_value = json.dumps(response | {'screen': 'Jagadamba'})
            self.assertEqual(check_feed(scope, 'https://example.com/check', '', NOW).booking, 'unknown')

    def test_native_names_keep_vowel_signs_and_can_be_used_for_directory_lookup(self):
        self.assertNotEqual(match_key('কাল'), match_key('কুল'))
        locality = city_slug('district', 'ରେମୁଣା')
        self.assertEqual(locality, 'ରେମୁଣା')
        with patch.object(listing_lookup, 'read_url', side_effect=SourceError('Missing page', status=404)) as read:
            self.assertEqual(listing_directory('district', locality, -1), ())
        url, content_type = read.call_args.args
        self.assertIn('/movies/%E0%AC', url)
        self.assertEqual(content_type, 'text/html')

    def test_nearby_seats_rank_contiguous_groups_without_crossing_aisles_or_areas(self):
        def row(label, columns, price):
            return {'label': label, 'seats': [dict(label=f'{label}{column}', column=column, area_id=area,
                                                    is_aisle=aisle, status='available', sellable=True, price=price)
                                            for column, area, aisle in columns]}

        sections = [(1, 'left', False), (2, 'left', False), (3, 'left', True),
                    (4, 'right', False), (5, 'right', False), (6, 'separate', False)]
        rows = [row('H', sections, 200), row('I', sections, 100), row('J', [], 0), row('K', sections, 80)]
        selection = replace(SELECTION, nearby_rows=('H', 'I', 'K'))
        groups, checked = nearby_seats(rows, selection)
        self.assertTrue(checked)
        self.assertEqual(groups, (SeatGroup('K', ('K4', 'K5'), 160), SeatGroup('I', ('I4', 'I5'), 200),
                                  SeatGroup('K', ('K1', 'K2'), 160)))
        self.assertTrue(all('6' not in seat and '3' not in seat for group in groups for seat in group.seats))

    def test_category_inventory_keeps_repeated_rows_separate_and_scopes_fallback_seats(self):
        def make_seat(label, column, area):
            return dict(label=label, column=column, area_id=area, sellable=True, status='available')

        layout = {'areas': [{'area_id': 'A', 'name': 'Balcony', 'price': 200},
                            {'area_id': 'B', 'name': 'Lower Balcony', 'price': 125}],
                  'rows': [{'label': 'J', 'seats': [make_seat('J1', 1, 'A'), make_seat('J2', 2, 'B')]},
                           {'label': 'K', 'seats': [make_seat('K1', 1, 'A'), make_seat('K2', 2, 'A'),
                                                    make_seat('K3', 3, 'B'), make_seat('K4', 4, 'B')]}]}
        self.assertEqual(categorized_row_inventory(layout, SELECTION)[0], 'unavailable')
        self.assertEqual(categorized_row_inventory(layout, replace(SELECTION, seat_category='BALCONY'))[:4],
                         ('unavailable', ('J1',), '', 'Balcony'))
        lower = replace(SELECTION, seat_category='Lower Balcony', nearby_rows=('K',))
        status, seats, _, name, filtered = categorized_row_inventory(layout, lower)
        self.assertEqual((status, seats, name), ('unavailable', ('J2',), 'Lower Balcony'))
        self.assertEqual(nearby_seats(filtered, lower), ((SeatGroup('K', ('K3', 'K4'), 250, 'Lower Balcony'),), True))
        self.assertEqual(categorized_row_inventory(layout, replace(SELECTION, seat_category='Upper Balcony'))[0], 'unknown')
        layout['rows'][0]['seats'].append(make_seat('J3', 3, 'unlabelled'))
        self.assertEqual(categorized_row_inventory(layout, lower)[0], 'unknown')
        layout['rows'][0]['seats'] = [make_seat('J1', 1, None), make_seat('J2', 2, None)]
        self.assertEqual(categorized_row_inventory(layout, SELECTION)[0], 'unknown')

    def test_feed_requires_category_evidence_before_confirming_the_requested_row(self):
        selection = replace(SELECTION, seat_category='Balcony')
        payload = {'booking': 'open', 'show_time': '19:30', 'available_seats': ['J1', 'J2'],
                   'seat_categories': ['Balcony', 'Lower Balcony']}
        with patch.object(ticket_sources, 'read_url', return_value=json.dumps(payload)) as read:
            result = check_feed(selection, 'https://example.com/check', '', NOW, include_categories=True)
            self.assertEqual((result.booking, result.row, result.seat_categories), ('open', 'unknown', ('Balcony', 'Lower Balcony')))
            self.assertIn('seat_category=Balcony', read.call_args.args[0])
            self.assertIn('include_categories=true', read.call_args.args[0])
            read.return_value = json.dumps(payload | {'seat_category': 'Lower Balcony'})
            self.assertEqual(check_feed(selection, 'https://example.com/check', '', NOW).row, 'unknown')
            read.return_value = json.dumps(payload | {'seat_category': 'Balcony'})
            verified = check_feed(selection, 'https://example.com/check', '', NOW)
            self.assertEqual((verified.row, verified.seat_category), ('available', 'Balcony'))

    def test_feed_verifies_linked_session_and_accepts_nearby_inventory(self):
        selection = replace(SELECTION, session_id='linked-123', movie_ids=('mv1234',), cinema_id='42', nearby_rows=('I', 'K'))
        payload = {'booking': 'open', 'show_time': '19:30', 'session_id': 'linked-123', 'available_seats': [],
                   'nearby_groups': [{'row': 'I', 'seats': ['I3', 'I4'], 'price': 400, 'center_distance': 2},
                                     {'row': 'K', 'seats': ['K9', 'K10'], 'price': 250}]}
        with patch.object(ticket_sources, 'read_url', return_value=json.dumps(payload)) as read:
            result = check_feed(selection, 'https://example.com/check', '', NOW)
            self.assertEqual((result.row, result.alternatives[0]), ('unavailable', SeatGroup('I', ('I3', 'I4'), 400)))
            self.assertEqual(result.shows[0].key, 'linked-123')
            self.assertIn('nearby_rows=I%2CK', read.call_args.args[0])
            self.assertIn('movie_ids=mv1234', read.call_args.args[0])
            read.return_value = json.dumps(payload | {'session_id': 'other-show'})
            self.assertEqual(check_feed(selection, 'https://example.com/check', '', NOW).booking, 'unknown')

    def test_feed_keeps_different_formats_in_separate_sessions_at_one_time(self):
        first = {'booking': 'open', 'show_time': '19:30', 'session_id': 'flat', 'language': 'Hindi',
                 'format': '2D', 'available_seats': []}
        second = dict(first, session_id='imax', format='IMAX', available_seats=['J1', 'J2'])
        with patch.object(ticket_sources, 'read_url', return_value=json.dumps({'shows': [first, second]})) as read:
            result = check_feed(SELECTION, 'https://example.com/check', '', NOW)
            self.assertEqual((result.format, result.row), ('IMAX', 'available'))
            self.assertEqual({show.key for show in result.shows}, {'flat', 'imax'})
            pinned = check_feed(replace(SELECTION, session_id='flat'), 'https://example.com/check', '', NOW)
            self.assertEqual([(show.key, show.row) for show in pinned.shows], [('flat', 'unavailable')])
            read.return_value = json.dumps({'shows': [first, first]})
            with self.assertRaises(SourceError):
                check_feed(SELECTION, 'https://example.com/check', '', NOW)

    def test_adjacent_seats_stop_at_an_aisle_and_require_positions(self):
        seats = [dict(label=f'J{x}', column=column, area_id='A', status='available', sellable=True)
                 for x, column in enumerate((1, 2, 4, 5, 6), 1)]
        rows = [{'label': 'J', 'seats': seats}]
        selection = replace(SELECTION, count=4, adjacent=True)
        self.assertEqual(row_inventory(rows, selection)[:2], ('unavailable', ('J3', 'J4', 'J5')))
        self.assertEqual(row_inventory(rows, replace(selection, count=3))[:2], ('available', ('J3', 'J4', 'J5')))
        self.assertEqual(row_inventory(rows, replace(selection, adjacent=False))[0], 'available')
        seats[1].pop('column')
        self.assertEqual(row_inventory(rows, selection)[0], 'unknown')

    def test_any_showtime_combines_fresh_batches_and_shares_seat_maps(self):
        selection = replace(SELECTION, platform='bms', time='*', language='Telugu', format='3D',
                            url='https://seats.movie/hyderabad/cinemas/example-cinema-exam')
        hours = ('15:10', '16:20', '17:30', '18:40', '19:50')
        shows = [{'session_id': str(index), 'show_datetime': f'{DATE}T{clock}:00+05:30', 'availability': 'available'}
                 for index, clock in enumerate(hours, 1)]
        listing = {'venue': {'venue_code': 'EXAM', 'name': 'Example Cinema', 'source': 'bookmyshow'},
                   'date_code': '20261217', 'events': [{'title': 'Example', 'variants': [
                       {'event_code': 'ET1', 'language': 'Telugu', 'dimension': '3D', 'shows': shows},
                       {'event_code': 'ET2', 'language': 'English', 'dimension': '3D', 'shows': [
                           {'session_id': '6', 'show_datetime': f'{DATE}T20:00:00+05:30', 'availability': 'available'}]},
                   ]}]}
        layout_key = '/api/layout/EXAM/{session}?city=hyderabad&date=20261217'
        listing_key = '/api/venues/EXAM/showtimes?city=hyderabad&date=20261217'

        def public_page(url, accept):
            if '/cinemas/' in url:
                return seats_page(listing_key, listing)
            session = url.split('/show/EXAM/', 1)[1].split('?', 1)[0]
            layout = {'source': 'bookmyshow', 'grid_available': True, 'venue_code': 'EXAM', 'session_id': session,
                      'event_code': 'ET1', 'show_datetime': shows[int(session) - 1]['show_datetime'],
                      'rows': [{'label': 'J', 'seats': [{'label': 'J1', 'status': 'available', 'sellable': True, 'column': 3}]}]}
            return seats_page(layout_key.format(session=session), layout)

        with patch.object(bookmyshow, 'read_url', side_effect=public_page) as read:
            cache = PublicSnapshots()
            first, _ = check_bookmyshow(selection, NOW, 0, cache=cache)
            self.assertEqual(first.row, 'unknown')
            self.assertEqual(len(first.shows), 5)
            self.assertEqual(read.call_count, 4)
            second_user, _ = check_bookmyshow(replace(selection, count=1), NOW, 0, cache=cache)
            self.assertEqual((second_user.row, second_user.language, second_user.format), ('available', 'Telugu', '3D'))
            self.assertEqual(read.call_count, 4)
            combined, _ = check_bookmyshow(selection, NOW + timedelta(minutes=1), 3, previous=first.shows, cache=cache)
            self.assertEqual(combined.row, 'unavailable')
            self.assertTrue(all(show.checked_at for show in combined.shows))
            expired, _ = check_bookmyshow(selection, NOW + timedelta(minutes=5), 3, previous=combined.shows, cache=cache)
            self.assertEqual(expired.row, 'unknown')

    def test_feed_validates_requested_variant_and_adjacency(self):
        selection = replace(SELECTION, city='Village Example', booking_region='Hyderabad',
                            adjacent=True, language='Telugu', format='3D')
        result = {'booking': 'open', 'show_time': '19:30', 'available_seats': ['J1', 'J2'], 'language': 'Telugu', 'format': 'IMAX 3D'}
        with patch.object(ticket_sources, 'read_url') as read:
            read.return_value = json.dumps(result)
            self.assertEqual(check_feed(selection, 'https://example.com/check', '', NOW).row, 'unknown')
            read.return_value = json.dumps({**result, 'adjacent_groups': [['J1', 'J2']]})
            checked = check_feed(selection, 'https://example.com/check', '', NOW)
            self.assertEqual((checked.row, checked.seats, checked.language), ('available', ('J1', 'J2'), 'Telugu'))
            self.assertIn('adjacent=true', read.call_args.args[0])
            self.assertIn('city=Village+Example', read.call_args.args[0])
            self.assertIn('booking_region=Hyderabad', read.call_args.args[0])
            read.return_value = json.dumps({**result, 'language': 'English', 'adjacent_groups': [['J1', 'J2']]})
            self.assertEqual(check_feed(selection, 'https://example.com/check', '', NOW).booking, 'unknown')

    def test_bookmyshow_accepts_the_official_city_alias_without_accepting_a_different_city(self):
        self.assertEqual(city_slug('bms', 'Rajamahendravaram (Rajahmundry)'), 'rajahmundry')
        selection = replace(SELECTION, platform='bms', city='Rajahmundry',
                            url='https://seats.movie/rajahmundry/cinemas/example-cinema-exam')
        key = '/api/venues/EXAM/showtimes?city=rajahmundry&date=20261217'
        listing = {'venue': {'venue_code': 'EXAM', 'name': 'Example Cinema', 'source': 'bookmyshow'},
                   'date_code': '20261217', 'events': [{'title': 'Example', 'variants': [{'event_code': 'ET1', 'shows': [
                       {'session_id': '123', 'show_datetime': f'{DATE}T19:30:00+05:30'}]}]}]}
        with patch.object(bookmyshow, 'read_url', return_value=seats_page(key, listing, 'rajamahendravaram-rajahmundry')):
            self.assertEqual(bookmyshow_showtimes(selection, NOW), ('19:30',))
            village = replace(selection, city='Village Example', booking_region='Rajamahendravaram')
            self.assertEqual(bookmyshow_showtimes(village, NOW), ('19:30',))
        with patch.object(bookmyshow, 'read_url', return_value=seats_page(key, listing, 'kakinada')):
            with self.assertRaisesRegex(SourceError, 'different city or date'):
                bookmyshow_showtimes(selection, NOW)

    def test_bookmyshow_accepts_vizag_alias_on_existing_links_but_rejects_wrong_dates(self):
        self.assertEqual(city_slug('bms', 'Visakhapatnam'), 'vizag-visakhapatnam')
        selection = replace(SELECTION, platform='bms', city='Vizag',
                            url='https://seats.movie/vizag/cinemas/example-cinema-exam')
        key = '/api/venues/EXAM/showtimes?city=vizag&date=20261217'
        listing = {'venue': {'venue_code': 'EXAM', 'name': 'Example Cinema', 'source': 'bookmyshow'},
                   'date_code': '20261217', 'events': [{'title': 'Example', 'variants': [{'event_code': 'ET1', 'shows': [
                       {'session_id': '123', 'show_datetime': f'{DATE}T19:30:00+05:30'}]}]}]}
        with patch.object(bookmyshow, 'read_url', return_value=seats_page(key, listing, 'vizag-visakhapatnam')):
            self.assertEqual(bookmyshow_showtimes(selection, NOW), ('19:30',))
        with patch.object(bookmyshow, 'read_url', return_value=seats_page(key, listing, 'vizag-visakhapatnam', '20261218')):
            with self.assertRaisesRegex(SourceError, 'different city or date'):
                bookmyshow_showtimes(selection, NOW)

    def test_bookmyshow_can_match_a_unique_full_subtitle_and_prefers_an_exact_movie_title(self):
        selection = replace(SELECTION, platform='bms', movie='Doomsday', time='*',
                            url='https://seats.movie/hyderabad/cinemas/example-cinema-exam')
        listing_key = '/api/venues/EXAM/showtimes?city=hyderabad&date=20261217'

        def event(title, clock, event_number):
            show = {'session_id': str(event_number), 'show_datetime': f'{DATE}T{clock}:00+05:30',
                    'availability': 'available', 'free_seating': True}
            return {'title': title, 'variants': [{'event_code': f'ET{event_number}', 'shows': [show]}]}

        avengers = event('Avengers: Doomsday', '19:30', 1)
        listing = {'venue': {'venue_code': 'EXAM', 'name': 'Example Cinema', 'source': 'bookmyshow'},
                   'date_code': '20261217', 'events': [avengers]}
        with patch.object(bookmyshow, 'read_url', return_value=seats_page(listing_key, listing)) as read:
            self.assertEqual(bookmyshow_showtimes(selection, NOW), ('19:30',))
            availability, _ = check_bookmyshow(selection, NOW, 0)
            self.assertEqual((availability.booking, availability.show), ('open', '19:30'))
            self.assertEqual(bookmyshow_showtimes(replace(selection, movie='Doom'), NOW), ())

            listing['events'].append(event('Example: Doomsday', '20:00', 2))
            read.return_value = seats_page(listing_key, listing)
            self.assertEqual(bookmyshow_showtimes(selection, NOW), ())
            self.assertEqual(check_bookmyshow(selection, NOW, 0)[0].booking, 'unconfirmed')

            listing['events'].append(event('Doomsday', '21:00', 3))
            read.return_value = seats_page(listing_key, listing)
            self.assertEqual(bookmyshow_showtimes(selection, NOW), ('21:00',))

    def test_public_showtimes_match_the_movie_theatre_and_ist_date(self):
        district = replace(SELECTION, time='*')
        html = ''.join((district_script(), district_script(inventory='SoldOut'),
                        district_script(start=f'{DATE}T14:35:00Z'),
                        district_script(start='2026-12-18T19:30:00+05:30'),
                        district_script(start=f'{DATE}T21:00:00+05:30', theatre={'name': 'Another Cinema'})))
        with patch.object(ticket_sources, 'read_url', return_value=html.encode()):
            self.assertEqual(district_showtimes(district, NOW), ('19:30', '20:05'))
            self.assertEqual(district_showtimes(replace(district, movie='Another Movie'), NOW), ())

        bms_selection = replace(district, platform='bms', url='https://seats.movie/hyderabad/cinemas/example-cinema-exam')
        dates = (f'{DATE}T19:30:00+05:30', f'{DATE}T14:35:00Z', '2026-12-18T19:30:00+05:30')
        shows = [{'session_id': str(index), 'show_datetime': starts} for index, starts in enumerate(dates)]
        listing = {'venue': {'venue_code': 'EXAM', 'name': 'Example Cinema', 'source': 'bookmyshow'},
                   'date_code': '20261217', 'events': [{'title': 'Example', 'variants': [{'event_code': 'ET1', 'shows': shows}]}]}
        payload = seats_page('/api/venues/EXAM/showtimes?city=hyderabad&date=20261217', listing)
        with patch.object(bookmyshow, 'read_url', return_value=payload) as read:
            self.assertEqual(bookmyshow_showtimes(bms_selection, NOW), ('19:30', '20:05'))
            self.assertEqual(read.call_count, 1)
            self.assertEqual(bookmyshow_showtimes(replace(bms_selection, theatre='Another Cinema'), NOW), ())

    def test_bookmyshow_only_counts_sellable_seats_in_the_matched_row(self):
        selection = replace(SELECTION, platform='bms', url='https://seats.movie/hyderabad/cinemas/example-cinema-exam')
        show_time = f'{DATE}T19:30:00+05:30'
        listing_key = '/api/venues/EXAM/showtimes?city=hyderabad&date=20261217'
        layout_key = '/api/layout/EXAM/123?city=hyderabad&date=20261217'
        listing = {'venue': {'venue_code': 'EXAM', 'name': 'Example Cinema', 'source': 'bookmyshow'}, 'date_code': '20261217',
                   'events': [{'title': 'Example', 'variants': [{'event_code': 'ET1', 'shows': [
                       {'availability': 'available', 'session_id': '123', 'show_datetime': show_time,
                        'booking_url': 'https://in.bookmyshow.com/movies/example'}]}]}]}
        layout = {'source': 'bookmyshow', 'grid_available': True, 'venue_code': 'EXAM', 'session_id': '123',
                  'event_code': 'ET1', 'show_datetime': show_time, 'rows': [
                      {'label': 'J', 'seats': [{'label': 'J1', 'sellable': True, 'status': 'available'},
                                               {'label': 'J2', 'sellable': False, 'status': 'sold'},
                                               {'label': 'J3', 'sellable': True, 'status': 'available'}]},
                      {'label': 'K', 'seats': [{'label': 'K1', 'sellable': True, 'status': 'available'}]},
                  ]}
        with patch.object(bookmyshow, 'read_url') as read:
            read.side_effect = [seats_page(listing_key, listing), seats_page(layout_key, layout)]
            result, _ = check_bookmyshow(selection, NOW, 0)
            self.assertEqual((result.booking, result.row, result.seats), ('open', 'available', ('J1', 'J3')))
            layout['event_code'] = 'ET2'
            read.side_effect = [seats_page(listing_key, listing), seats_page(layout_key, layout)]
            result, _ = check_bookmyshow(selection, NOW, 0)
            self.assertEqual((result.booking, result.row), ('open', 'unknown'))
            layout['event_code'] = 'ET1'
            shows = listing['events'][0]['variants'][0]['shows']
            shows.append({'availability': 'unknown', 'session_id': '124', 'show_datetime': f'{DATE}T20:30:00+05:30'})
            any_show = replace(selection, time='*', count=3)
            read.side_effect = [seats_page(listing_key, listing), seats_page(layout_key, layout)]
            result, _ = check_bookmyshow(any_show, NOW, 0)
            self.assertEqual((result.booking, result.row), ('open', 'unknown'))
            shows[-1]['availability'] = 'sold_out'
            read.side_effect = [seats_page(listing_key, listing), seats_page(layout_key, layout)]
            result, _ = check_bookmyshow(any_show, NOW, 0)
            self.assertEqual((result.booking, result.row), ('open', 'unavailable'))
            listing['events'] = []
            read.side_effect = [seats_page(listing_key, listing)]
            result, _ = check_bookmyshow(selection, NOW, 0)
            self.assertEqual(result.booking, 'unconfirmed')

    def test_district_confirms_only_a_matching_bookable_show(self):
        result = district_availability(SELECTION, district_script(), NOW)
        self.assertEqual((result.booking, result.row, result.show), ('open', 'unknown', '19:30'))
        for html in (district_script(inventory='SoldOut'), district_script(theatre={'name': 'Another Cinema'}),
                     district_script(start='2026-12-18T19:30:00+05:30'), district_script(start='2026-12-17T19:31:00+05:30')):
            self.assertEqual(district_availability(SELECTION, html, NOW).booking, 'unconfirmed')
        self.assertEqual(district_availability(SELECTION, '<h1>Service unavailable</h1>', NOW).booking, 'unknown')

    def test_district_checks_shows_outside_the_search_engine_metadata(self):
        session = {'avail': 12, 'disableClick': False, 'showTimeISO': f'{DATE}T19:30:00+05:30'}
        cinema = {'entityName': 'Example Cinema', 'sessions': [session]}
        server = {'movieSessions': {'3d': {'arrangedSessions': [cinema]}}}
        page = {'props': {'pageProps': {'data': {'serverState': server}}}}
        schema = district_script(theatre={'name': 'Another Cinema'})
        html = f'{schema}<script id="__NEXT_DATA__" type="application/json">{json.dumps(page)}</script>'
        self.assertEqual(district_availability(SELECTION, html, NOW).booking, 'open')

    def test_district_uses_the_watch_date_and_reuses_language_pages_for_other_watches(self):
        english = {'showTimeISO': f'{DATE}T18:00:00+05:30', 'lang': 'English', 'scrnFmt': '2D',
                   'avail': 12, 'disableClick': False}
        hindi = {**english, 'showTimeISO': f'{DATE}T19:30:00+05:30', 'lang': 'Hindi', 'scrnFmt': 'IMAX 3D',
                 'fid': 'Hin2', 'encSessionId': '42-54-hin-42', 'sType': 0}
        dated = f'{DISTRICT_URL}?fromdate={DATE}'
        pages = {dated: district_page(active='Eng1', sessions=[english]),
                 dated + '&frmtid=Hin2': district_page(active='Hin2', sessions=[hindi])}
        cache = DistrictPages()
        opening = Mock()

        def public_page(url, accept):
            if url != dated:
                opening.assert_called_once()
                self.assertEqual(opening.call_args.args[0].language, 'English')
            return pages[url]

        with patch.object(ticket_sources, 'read_url', side_effect=public_page) as read:
            any_show = replace(SELECTION, time='*')
            open_english = check_district(any_show, NOW, cache=cache, on_opening=opening)
            self.assertEqual((open_english.booking, open_english.language), ('open', 'English'))
            self.assertEqual([show.language for show in open_english.shows], ['English', 'Hindi'])
            self.assertEqual([call.args[0] for call in read.call_args_list], [dated, dated + '&frmtid=Hin2'])

            hindi_watch = replace(SELECTION, language='Hindi', format='IMAX')
            open_hindi = check_district(hindi_watch, NOW, cache=cache)
            self.assertEqual((open_hindi.booking, open_hindi.show, open_hindi.language, open_hindi.row),
                             ('open', '19:30', 'Hindi', 'unknown'))
            self.assertIn('/movies/seat-layout/Hin2?encsessionid=42-54-hin-42&', open_hindi.url)
            self.assertIn(f'&fromdate={DATE}&', open_hindi.url)
            self.assertIn('contentid=1234', open_hindi.url)
            self.assertEqual(district_showtimes(any_show, NOW, cache=cache), ('18:00', '19:30'))
            self.assertEqual(district_showtimes(replace(any_show, theatre='Different Cinema'), NOW, cache=cache), ())
            self.assertEqual(read.call_count, 2)

    def test_district_does_not_report_sold_out_when_an_alternate_language_is_unverified(self):
        session = {'showTimeISO': f'{DATE}T19:30:00+05:30', 'lang': 'English', 'scrnFmt': '2D',
                   'avail': 0, 'seatStatus': 'Sold Out', 'disableClick': True, 'encSessionId': 'a-42'}
        movie = {'@type': 'Movie', 'url': DISTRICT_URL}
        stale = {'@type': 'ScreeningEvent', 'eventStatus': 'https://schema.org/EventScheduled', 'location': THEATRE,
                 'workPresented': movie, 'startDate': session['showTimeISO'], 'videoFormat': '2D',
                 'offers': {'availability': 'https://schema.org/InStock',
                            'url': 'https://www.district.in/movies/seat-layout/Eng1?encsessionid=a-42'}}
        english = district_page(active='Eng1', sessions=[session], schema=[stale])
        wrong_city = district_page(active='Hin2', sessions=[session], city='mumbai')
        with patch.object(ticket_sources, 'read_url', side_effect=[english, wrong_city]) as read:
            result = check_district(SELECTION, NOW)
            self.assertEqual(result.booking, 'unconfirmed')
            self.assertEqual([show.booking for show in result.shows], ['sold_out'])
            self.assertEqual(read.call_count, 2)
        with patch.object(ticket_sources, 'read_url', return_value=english) as read:
            result = check_district(replace(SELECTION, language='English'), NOW)
            self.assertEqual(result.booking, 'sold_out')
            read.assert_called_once()

    def test_district_falls_back_for_a_missing_date_route_and_respects_throttling(self):
        dated = f'{DISTRICT_URL}?fromdate={DATE}'
        missing = SourceError('Missing dated listing', status=404)
        with patch.object(ticket_sources, 'read_url', side_effect=[missing, district_script().encode()]) as read:
            self.assertEqual(check_district(SELECTION, NOW).booking, 'open')
            self.assertEqual([call.args[0] for call in read.call_args_list], [dated, DISTRICT_URL])

        throttled = SourceError('Rate limited', 300, status=429)
        cache = DistrictPages()
        with patch.object(ticket_sources, 'read_url', side_effect=throttled) as read:
            with self.assertRaisesRegex(SourceError, 'Rate limited'):
                check_district(SELECTION, NOW, cache=cache)
            with self.assertRaisesRegex(SourceError, 'asked the bot to wait'):
                district_showtimes(SELECTION, NOW, cache=cache)
            read.assert_called_once_with(dated, 'text/html')

    def test_feed_distinguishes_missing_row_from_an_empty_row(self):
        with patch.object(ticket_sources, 'read_url') as read:
            for inventory, expected in ((None, 'unknown'), ([], 'unavailable'), (['J1', 'j1'], 'unavailable'), (['J1', 'J2'], 'available')):
                read.return_value = json.dumps({'booking': 'open', 'show_time': '19:30', 'available_seats': inventory})
                result = check_feed(SELECTION, 'https://example.com/check', 'feed-key', NOW)
                self.assertEqual(result.row, expected)
                self.assertIn('theatre=Example+Cinema', read.call_args.args[0])
            read.return_value = '{"booking":"open","show_time":"18:30","available_seats":["J1","J2"]}'
            with self.assertRaises(SourceError):
                check_feed(SELECTION, 'https://example.com/check', '', NOW)

    def test_watch_input_rejects_past_date(self):
        with self.assertRaisesRegex(ValueError, 'future date'):
            parse_watch('bms | Example | Hyderabad | Example Cinema | 2026-12-12 | * | J | 2', NOW.date())


class NotificationTests(unittest.TestCase):
    def test_delivery_failure_isolated_and_transient_retry_survives_restart(self):
        for error_code in (403, 'connection'):
            with self.subTest(error=error_code), tempfile.TemporaryDirectory() as folder, \
                    patch.object(runtime, 'datetime', wraps=datetime) as clock:
                path = Path(folder) / 'test.db'
                initialize(path)
                with database(path) as db:
                    db.executemany('INSERT INTO watches (chat, watch_number, selection) VALUES (?, 1, ?)',
                                   ((chat, json.dumps(asdict(SELECTION))) for chat in (42, 43)))
                for watch in (1, 2):
                    save_result(path, watch, SELECTION, Availability('open', show='19:30'), NOW)
                telegram = Mock()
                telegram.send.side_effect = [TelegramError(error_code), None]
                clock.now.return_value = NOW
                monitor = Monitor(path, telegram, {}, 60, threading.Event(), threading.Event())
                with self.assertLogs(level='WARNING'):
                    monitor.deliver()
                self.assertEqual([call.args[0] for call in telegram.send.call_args_list], [42, 43])
                with database(path) as db:
                    pending = db.execute('SELECT attempts, retry_at FROM alerts').fetchall()
                if error_code == 403:
                    self.assertEqual(pending, [])
                    continue
                self.assertEqual([tuple(row) for row in pending], [(1, NOW.timestamp() + 10)])
                initialize(path)
                monitor = Monitor(path, telegram, {}, 60, threading.Event(), threading.Event())
                telegram.send.reset_mock(side_effect=True)
                monitor.deliver()
                telegram.send.assert_not_called()
                clock.now.return_value = NOW + timedelta(seconds=10)
                monitor.deliver()
                telegram.send.assert_called_once()
                self.assertEqual(telegram.send.call_args.args[0], 42)

    def test_first_seats_in_other_sessions_are_grouped_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            selection = replace(SELECTION, time='*', alert_mode='seats')
            with database(path) as db:
                db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (42, 1, ?)',
                           (json.dumps(asdict(selection)),))
            early = ShowAvailability('early', '11:00', 'open', 'available', ('J1', 'J2'), checked_at=NOW.isoformat())
            late = ShowAvailability('late', '19:30', 'open', 'unavailable', checked_at=NOW.isoformat())
            night = replace(late, key='night', show='22:30')
            result = Availability('open', 'available', early.show, early.seats, shows=(early, late, night))
            save_result(path, 1, selection, result, NOW)
            now = NOW + timedelta(minutes=1)
            shows = (early, replace(late, row='available', seats=('J3', 'J4'), checked_at=now.isoformat()),
                     replace(night, row='available', seats=('J5', 'J6'), checked_at=now.isoformat()))
            update = replace(result, shows=shows)
            save_result(path, 1, selection, update, now)
            initialize(path)
            save_result(path, 1, selection, update, now + timedelta(minutes=1))
            with database(path) as db:
                alerts = db.execute('SELECT message, details FROM alerts ORDER BY id').fetchall()
            self.assertEqual(len(alerts), 2)
            self.assertIn('19:30 IST', alerts[1]['message'])
            self.assertIn('22:30 IST', alerts[1]['message'])
            self.assertEqual([show['key'] for show in json.loads(alerts[1]['details'])['shows']], ['late', 'night'])

    def test_delivery_removes_started_sessions_from_any_showtime_alerts(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'datetime', wraps=datetime) as clock:
            path = Path(folder) / 'test.db'
            initialize(path)
            selection = replace(SELECTION, date=NOW.date().isoformat(), time='*', alert_mode='booking')
            with database(path) as db:
                db.executemany('INSERT INTO watches (chat, watch_number, selection) VALUES (?, 1, ?)',
                               ((chat, json.dumps(asdict(selection))) for chat in (42, 43)))
            early = ShowAvailability('early', '11:00', 'open')
            late = ShowAvailability('late', '19:30', 'open')
            save_result(path, 1, selection, Availability('open', shows=(early,)), NOW)
            save_result(path, 2, selection, Availability('open', shows=(early, late)), NOW)
            clock.now.return_value = NOW.replace(hour=12)
            telegram = Mock()
            Monitor(path, telegram, {}, 60, threading.Event(), threading.Event()).deliver()
            telegram.send.assert_called_once()
            chat, message = telegram.send.call_args.args
            self.assertEqual(chat, 43)
            self.assertIn('19:30 IST', message.text)
            self.assertNotIn('11:00 IST', message.text)
            with database(path) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM alerts').fetchone()[0], 0)

    def test_delayed_seat_alert_waits_for_a_fresh_check_and_uses_current_seats(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'datetime', wraps=datetime) as clock:
            path = Path(folder) / 'test.db'
            initialize(path)
            selection = replace(SELECTION, alert_mode='seats')
            with database(path) as db:
                db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (42, 1, ?)',
                           (json.dumps(asdict(selection)),))
            first = ShowAvailability('show', '19:30', 'open', 'available', ('J1', 'J2'), checked_at=NOW.isoformat())
            save_result(path, 1, selection, Availability('open', 'available', first.show, first.seats, shows=(first,)), NOW)
            now = NOW + timedelta(minutes=3)
            clock.now.return_value = now
            telegram = Mock()
            wake = threading.Event()
            monitor = Monitor(path, telegram, {}, 60, wake, threading.Event())
            monitor.deliver()
            telegram.send.assert_not_called()
            self.assertTrue(wake.is_set())
            with database(path) as db:
                self.assertEqual(db.execute('SELECT refresh_needed FROM alerts').fetchone()[0], 1)
            fresh = replace(first, seats=('J5', 'J6'), checked_at=now.isoformat())
            save_result(path, 1, selection, Availability('open', 'available', fresh.show, fresh.seats, shows=(fresh,)), now)
            clock.now.return_value = now + timedelta(seconds=10)
            monitor.deliver()
            telegram.send.assert_called_once()
            self.assertIn('J5, J6', telegram.send.call_args.args[1].text)
            self.assertNotIn('J1, J2', telegram.send.call_args.args[1].text)

    def test_delayed_seat_alert_is_discarded_after_a_confirmed_shortage(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'datetime', wraps=datetime) as clock:
            path = Path(folder) / 'test.db'
            initialize(path)
            selection = replace(SELECTION, alert_mode='seats')
            with database(path) as db:
                db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (42, 1, ?)',
                           (json.dumps(asdict(selection)),))
            save_result(path, 1, selection, Availability('open', 'available', '19:30', ('J1', 'J2')), NOW)
            now = NOW + timedelta(minutes=3)
            save_result(path, 1, selection, Availability('open', 'unavailable', '19:30', ('J1',)), now)
            clock.now.return_value = now
            telegram = Mock()
            Monitor(path, telegram, {}, 60, threading.Event(), threading.Event()).deliver()
            telegram.send.assert_not_called()
            with database(path) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM alerts').fetchone()[0], 0)

    def test_booking_only_checks_never_read_public_seat_maps(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            district = replace(SELECTION, date='2099-01-01', alert_mode='booking')
            bms = replace(district, platform='bms', url='https://seats.movie/hyderabad/cinemas/example-cinema-exam')
            with database(path) as db:
                for number, selection in enumerate((district, bms), 1):
                    db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (42, ?, ?)',
                               (number, json.dumps(asdict(selection))))
            maps = Mock()
            monitor = Monitor(path, Mock(), {}, 60, threading.Event(), threading.Event(), district_seat_maps=maps)
            result = Availability('open', show='19:30', shows=(ShowAvailability('show', '19:30', 'open'),))
            with patch.object(runtime, 'check_district', return_value=result), \
                    patch.object(runtime, 'check_bookmyshow', return_value=(result, 0)) as cinema:
                self.assertFalse(monitor.check(1, district, defer_seats=True))
                self.assertFalse(monitor.check(2, bms, defer_seats=True))
            maps.check.assert_not_called()
            self.assertFalse(cinema.call_args.kwargs['include_seats'])

    def test_alert_modes_deliver_only_the_requested_kind(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            booking = replace(SELECTION, alert_mode='booking')
            seats = replace(SELECTION, alert_mode='seats')
            with database(path) as db:
                for number, watch in enumerate((booking, seats), 1):
                    db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (42, ?, ?)',
                               (number, json.dumps(asdict(watch))))
            open_without_seats = Availability('open', show='19:30')
            available = Availability('open', row='available', show='19:30', seats=('J1', 'J2'))
            save_result(path, 1, booking, available, NOW)
            save_result(path, 2, seats, open_without_seats, NOW)
            save_result(path, 2, seats, available, NOW + timedelta(minutes=1))
            with database(path) as db:
                alerts = [row['message'] for row in db.execute('SELECT message FROM alerts ORDER BY id')]
            self.assertEqual(len(alerts), 2)
            self.assertIn('Tickets available to book', alerts[0])
            self.assertIn('Seats available in your row', alerts[1])

    def test_new_sessions_and_nearby_alerts_survive_failed_checks(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            selection = replace(SELECTION, date='2099-01-01', time='*', nearby_rows=('I',))
            with database(path) as db:
                db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (42, 1, ?)',
                           (json.dumps(asdict(selection)),))

            early = ShowAvailability('session-A', '18:30', 'open', language='Telugu')
            late = ShowAvailability('session-B', '18:30', 'open', language='Hindi')
            options = (SeatGroup('I', ('I3', 'I4')),)
            save_result(path, 1, selection, Availability('open', shows=(early,), movie_ids=('mv1234',), cinema_id='42',
                                                         source='Configured availability feed'), NOW)
            save_result(path, 1, selection, Availability('unknown', source='Configured availability feed'), NOW + timedelta(minutes=1))
            with database(path) as db:
                watch = db.execute('SELECT latest, source_identity FROM watches').fetchone()
            failed = json.loads(watch['latest'])
            self.assertEqual((failed['previous_booking'], failed['verified_at']), ('open', NOW.isoformat()))
            self.assertEqual(json.loads(watch['source_identity']), {'movie_ids': ['mv1234'], 'cinema_id': '42'})

            known = Availability('open', shows=(early, late))
            save_result(path, 1, selection, known, NOW + timedelta(minutes=2))
            initialize(path)
            save_result(path, 1, selection, known, NOW + timedelta(minutes=3))
            close = replace(early, row='unavailable', alternatives=options, alternatives_checked=True)
            nearby = replace(known, shows=(close, late))
            save_result(path, 1, selection, nearby, NOW + timedelta(minutes=4))
            save_result(path, 1, selection, Availability('unknown'), NOW + timedelta(minutes=5))
            save_result(path, 1, selection, nearby, NOW + timedelta(minutes=6))
            with database(path) as db:
                alerts = [item[0] for item in db.execute('SELECT message FROM alerts ORDER BY id')]
            self.assertEqual(len(alerts), 3)
            self.assertIn('Hindi', alerts[1])
            self.assertIn('Seats available in nearby rows', alerts[2])
            self.assertIn('I3, I4', alerts[2])

    def test_monitor_groups_shared_pages_and_prioritizes_upcoming_shows(self):
        bms = replace(SELECTION, platform='bms', date=NOW.date().isoformat(), time='11:30',
                      url='https://seats.movie/hyderabad/cinemas/example-cinema-exam')
        same_page = replace(bms, time='17:30', row='K')
        future = replace(SELECTION, date=(NOW.date() + timedelta(days=8)).isoformat())
        monitor = Monitor(None, Mock(), {}, 40, threading.Event(), threading.Event())
        watches = [{'id': index, 'revision': 0, 'selection': json.dumps(asdict(selection)),
                    'source_identity': '{}', 'latest': None}
                   for index, selection in enumerate((future, same_page, bms), 1)]
        grouped = list(monitor.due_groups(watches, NOW))
        self.assertEqual([[item[1][0] for item in group] for group in grouped], [[3, 2], [1]])
        self.assertEqual(monitor.poll_delay(bms, NOW, Availability('unknown')), 60)
        self.assertEqual(monitor.poll_delay(future, NOW, Availability('unknown')), 60)
        self.assertEqual(monitor.poll_delay(future, NOW, Availability('open')), 900)
        self.assertEqual(monitor.poll_delay(replace(future, alert_mode='seats'), NOW, Availability('waiting')), 900)
        opens_soon = Availability('waiting', booking_opens_at=(NOW + timedelta(minutes=30)).isoformat())
        self.assertEqual(monitor.poll_delay(future, NOW, opens_soon), 60)
        watches[1]['latest'] = watches[2]['latest'] = json.dumps(asdict(Availability('open')))
        self.assertEqual([[item[1][0] for item in group] for group in monitor.due_groups(watches, NOW)], [[1], [3, 2]])
        monitor.cooldown['bms'] = float('inf')
        self.assertEqual([[item[1][0] for item in group] for group in monitor.due_groups(watches, NOW)], [[1]])

    def test_waiting_feed_watch_notifies_once_on_the_next_fast_check(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            selection = replace(SELECTION, date='2099-01-01')
            with database(path) as db:
                db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (42, 1, ?)',
                           (json.dumps(asdict(selection)),))
            telegram = Mock()
            monitor = Monitor(path, telegram, {'district': ('https://example.com/check', '')}, 60,
                              threading.Event(), threading.Event())
            opened = Availability('open', show='19:30', url=DISTRICT_URL)
            with patch.object(runtime, 'check_feed', side_effect=[Availability('waiting'), opened, opened]) as feed, \
                    patch.object(runtime, 'monotonic', return_value=100) as tick:
                monitor.check(1, selection)
                self.assertFalse(monitor.alert_ready.is_set())
                tick.return_value = 114
                monitor.check(1, selection)
                feed.assert_called_once()
                tick.return_value = 115
                monitor.check(1, selection)
                self.assertTrue(monitor.alert_ready.is_set())
                monitor.deliver()
                tick.return_value = 1015
                monitor.check(1, selection)
                monitor.deliver()
            telegram.send.assert_called_once()
            self.assertIn('Tickets available to book', telegram.send.call_args.args[1].text)

    def test_district_feed_shows_and_alerts_when_one_row_g_seat_opens(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            selection = replace(SELECTION, date='2099-01-01', row='G', count=1, screen='SCREEN 2')
            with database(path) as db:
                db.execute('INSERT INTO watches (chat, watch_number, selection, booking_alert) VALUES (42, 1, ?, 1)',
                           (json.dumps(asdict(selection)),))
            telegram = Mock()
            monitor = Monitor(path, telegram, {'district': ('https://example.com/check', '')}, 60,
                              threading.Event(), threading.Event())
            response = {'booking': 'open', 'show_time': selection.time, 'screen': selection.screen, 'available_seats': []}

            def read_feed(url, accept, token):
                params = parse_qs(urlsplit(url).query)
                self.assertEqual(params['row'], ['G'])
                self.assertEqual(params['count'], ['1'])
                self.assertEqual(params['screen'], ['SCREEN 2'])
                return json.dumps(response).encode()

            with patch.object(ticket_sources, 'read_url', side_effect=read_feed) as feed, \
                    patch.object(runtime, 'monotonic', return_value=100) as tick:
                monitor.check(1, selection)
                self.assertFalse(monitor.alert_ready.is_set())
                response['available_seats'] = ['G11']
                tick.return_value = 114
                monitor.check(1, selection)
                feed.assert_called_once()
                tick.return_value = 115
                monitor.check(1, selection)
                self.assertTrue(monitor.alert_ready.is_set())
                monitor.deliver()
                tick.return_value = 130
                monitor.check(1, selection)
                monitor.deliver()

            telegram.send.assert_called_once()
            alert = telegram.send.call_args.args[1].text
            self.assertIn('Seats available in your row', alert)
            self.assertIn('<code>G11</code>', alert)
            with database(path) as db:
                status = watch_status(db.execute('SELECT * FROM watches WHERE id = 1').fetchone(), NOW)
            self.assertIn('<b>Row G</b>  1 seat available', status.text)
            self.assertIn('<code>G11</code>', status.text)

    def test_public_district_watch_alerts_for_a_seat_that_reopens(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            selection = replace(SELECTION, date='2099-01-01', row='G', count=1)
            url = 'https://www.district.in/movies/seat-layout/Eng1?encsessionid=42-54-eng-42&fromdate=2099-01-01'
            session = ShowAvailability('42-54-eng-42', selection.time, 'open', url=url, language='English')
            listing = Availability('open', show=session.show, url=url, shows=(session,))
            with database(path) as db:
                db.execute('INSERT INTO watches (chat, watch_number, selection, booking_alert) VALUES (42, 1, ?, 1)',
                           (json.dumps(asdict(selection)),))

            unavailable = parse_layout([('unavailable seat, class EXECUTIVE, row G, column 11', '')])
            available = parse_layout([('available seat, class EXECUTIVE, row G, column 11, price 212', '10')])
            reader, telegram = DistrictSeatMaps(), Mock()
            monitor = Monitor(path, telegram, {}, 60, threading.Event(), threading.Event(), district_seat_maps=reader)
            check_time = datetime.now(IST)
            snapshots = [(unavailable, check_time), (available, check_time + timedelta(seconds=1))]
            with patch.object(runtime, 'check_district', return_value=listing), \
                    patch.object(reader, 'read_page', side_effect=snapshots) as browser, \
                    patch.object(runtime, 'monotonic', return_value=100) as tick, \
                    patch.object(district_seats, 'monotonic', side_effect=lambda: tick.return_value):
                monitor.check(1, selection)
                self.assertFalse(monitor.alert_ready.is_set())
                tick.return_value = 159
                monitor.check(1, selection)
                browser.assert_called_once()
                tick.return_value = 160
                monitor.check(1, selection)
                monitor.deliver()

            telegram.send.assert_called_once()
            self.assertIn('<code>G10</code>', telegram.send.call_args.args[1].text)
            with database(path) as db:
                status = watch_status(db.execute('SELECT * FROM watches WHERE id = 1').fetchone(), NOW)
            self.assertIn('Seat maps checked · 1 of 1', status.text)
            self.assertIn('<code>G10</code>', status.text)

    def test_bookmyshow_delivers_to_both_chats_while_seat_maps_are_pending(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            selection = replace(SELECTION, platform='bms', date='2099-01-01',
                                url='https://seats.movie/hyderabad/cinemas/example-cinema-exam')
            with database(path) as db:
                for chat in (42, 43):
                    db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (?, 1, ?)',
                               (chat, json.dumps(asdict(selection))))
            for watch_id in (1, 2):
                save_result(path, watch_id, selection, Availability('unconfirmed'), NOW)

            show = {'session_id': '1', 'show_datetime': f'{selection.date}T{selection.time}:00+05:30',
                    'availability': 'available'}
            listing = {'events': [{'title': selection.movie, 'variants': [{'event_code': 'ET1', 'shows': [show]}]}]}
            telegram, wake, shutdown = Mock(), Mock(), threading.Event()
            wake.wait.side_effect = lambda _: shutdown.set()
            sent_openings = set()
            both_notified = threading.Event()

            def send(chat, message):
                if 'Tickets available to book' in message.text:
                    sent_openings.add(chat)
                    if sent_openings == {42, 43}:
                        both_notified.set()

            def read_seats(selection, show, base, city, venue, date_code, now, cache):
                self.assertTrue(both_notified.wait(3))
                return replace(base, row='available', seats=('J1', 'J2'), checked_at=now.isoformat())

            telegram.send.side_effect = send
            monitor = Monitor(path, telegram, {}, 60, wake, shutdown)
            worker = threading.Thread(target=monitor.run_delivery, daemon=True)
            worker.start()
            try:
                with patch.object(bookmyshow, 'cinema_listing', return_value=('20990101', listing)), \
                        patch.object(bookmyshow, 'available_row', side_effect=read_seats) as layouts:
                    monitor.run()
                self.assertEqual(layouts.call_count, 2)
                with database(path) as db:
                    self.assertEqual([json.loads(watch['latest'])['row'] for watch in db.execute('SELECT latest FROM watches')],
                                     ['available', 'available'])
            finally:
                shutdown.set()
                monitor.alert_ready.set()
                worker.join(3)

    def test_linked_watch_learns_its_end_time_from_a_verified_session(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            selection = replace(SELECTION, date=NOW.date().isoformat(), time='*', session_id='exact-link')
            with database(path) as db:
                db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (42, 1, ?)',
                           (json.dumps(asdict(selection)),))
            result = Availability('open', show='10:20', shows=(ShowAvailability('exact-link', '10:20', 'open'),))
            save_result(path, 1, selection, result, NOW)
            monitor = Monitor(path, Mock(), {}, 60, threading.Event(), threading.Event())
            with database(path) as db:
                watches = db.execute('SELECT * FROM watches').fetchall()
            self.assertEqual(next(monitor.due_groups(watches, NOW))[0][2].time, '10:20')
            self.assertEqual(list(monitor.due_groups(watches, NOW + timedelta(minutes=21))), [])

    def test_any_showtime_alerts_when_one_show_restocks_while_another_stays_available(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            selection = replace(SELECTION, date='2099-01-01', time='*')
            with database(path) as db:
                db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (42, 1, ?)',
                           (json.dumps(asdict(selection)),))
            early = ShowAvailability('early', '18:30', 'open', 'available', ('J1', 'J2'), language='Telugu')
            late = replace(early, key='late', show='21:30', seats=('J5', 'J6'))

            def record(minutes, late_row):
                now = NOW + timedelta(minutes=minutes)
                shows = (replace(early, checked_at=now.isoformat()), replace(late_row, checked_at=now.isoformat()))
                save_result(path, 1, selection, Availability('open', 'available', early.show, early.seats, shows=shows), now)

            record(1, late)
            record(2, replace(late, row='unknown', seats=()))
            record(3, late)
            record(4, replace(late, row='unavailable', seats=()))
            initialize(path)
            record(5, replace(late, row='unknown', seats=()))
            record(6, late)
            record(7, late)
            with database(path) as db:
                messages = [row['message'] for row in db.execute('SELECT message FROM alerts ORDER BY id')]
            self.assertEqual(len(messages), 2)
            self.assertIn('Seats available again in your row', messages[1])
            self.assertIn('21:30 IST', messages[1])
            self.assertIn('<code>J5, J6</code>', messages[1])

    def test_row_restock_requires_a_confirmed_shortage_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            selection = replace(SELECTION, date='2099-01-01')
            sold_out = Availability('sold_out', 'unavailable', '19:30')
            available = Availability('open', 'available', '19:30', ('J1', 'J2'))
            shortage = Availability('open', 'unavailable', '19:30', ('J1',))
            unknown = Availability('unknown')
            with database(path) as db:
                db.execute('''CREATE TABLE watches (id INTEGER PRIMARY KEY, chat INTEGER NOT NULL,
                              selection TEXT NOT NULL, latest TEXT, checked_at TEXT,
                              booking_alert INTEGER NOT NULL, row_alert INTEGER NOT NULL)''')
                db.execute('INSERT INTO watches VALUES (1, 42, ?, ?, ?, 1, 1)', (
                    json.dumps(asdict(selection)), json.dumps(asdict(sold_out)), NOW.isoformat(),
                ))
            initialize(path)

            def record(minutes, result):
                save_result(path, 1, selection, result, NOW + timedelta(minutes=minutes))

            record(1, unknown)
            record(2, available)
            record(3, available)
            record(4, unknown)
            record(5, available)
            record(4, sold_out)
            record(6, available)
            record(7, shortage)
            record(8, unknown)
            initialize(path)
            record(9, available)
            record(10, sold_out)
            record(11, available)
            record(12, available)

            telegram = Mock()
            with patch.object(runtime, 'datetime', wraps=datetime) as clock:
                clock.now.return_value = NOW + timedelta(minutes=12)
                Monitor(path, telegram, {}, 60, threading.Event(), threading.Event()).deliver()
            sent = [call.args[1].text for call in telegram.send.call_args_list]
            self.assertEqual(len(sent), 3)
            for message in sent:
                self.assertIn('Seats available again in your row', message)
                self.assertIn('<code>J1, J2</code>', message)
            with database(path) as db:
                self.assertEqual(db.execute('SELECT last_known_row FROM watches').fetchone()[0], 'available')

    def test_telegram_formats_user_text_and_adds_native_buttons(self):
        client = Telegram('test-token')
        client.call = Mock()
        client.send(42, watch_question({}, '1234567890abcdef', {}))
        method, payload = client.call.call_args.args
        self.assertEqual(method, 'sendMessage')
        self.assertEqual(payload['parse_mode'], 'HTML')
        buttons = payload['reply_markup']['inline_keyboard']
        self.assertEqual([button['text'] for button in buttons[0]], ['BookMyShow', 'District'])
        self.assertTrue(all(len(button['callback_data'].encode()) <= 64 for row in buttons for button in row))

        selection = replace(SELECTION, movie='Something < Special & New')
        result = Availability('open', 'available', '19:30', ('J1', 'J2'), DISTRICT_URL, '<details>')
        client.send(42, availability_message('<b>Watch #1</b>', selection, result, NOW))
        _, payload = client.call.call_args.args
        self.assertIn('Something &lt; Special &amp; New', payload['text'])
        self.assertIn('&lt;details&gt;', payload['text'])
        self.assertNotIn(DISTRICT_URL, payload['text'])
        self.assertEqual(payload['reply_markup']['inline_keyboard'][0][0]['url'], DISTRICT_URL)
        client.send(42, 'Existing pending alert with a literal <')
        self.assertNotIn('parse_mode', client.call.call_args.args[1])

    def test_existing_district_watch_opens_the_seat_map_for_its_selected_date(self):
        old_url = 'https://www.district.in/movies/seat-layout/Eng1?encsessionid=42-54-eng-42&contentid=1234'
        result = Availability('open', show='19:30', url=old_url)
        message = availability_message('<b>Watch #1</b>', SELECTION, result, NOW)
        self.assertEqual(message.keyboard, [[{'text': 'Open District seat map', 'url': f'{old_url}&fromdate={DATE}'}]])
        dated = replace(result, url=f'{old_url}&fromdate={DATE}')
        self.assertEqual(availability_message('<b>Watch #1</b>', SELECTION, dated, NOW).keyboard, message.keyboard)

    def test_notifications_are_persisted_retried_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            wake, shutdown = threading.Event(), threading.Event()
            passphrase = 'test-passphrase-1234'
            telegram = Mock()
            now = datetime.now(IST)
            arg = 'district | Example | Hyderabad | Example Cinema | 2099-01-01 | * | J | 2'
            feeds = {'district': ('https://example.com/check', '')}
            self.assertIn('Movie Ticket Watch', handle_command(path, 42, f'/start {passphrase}', passphrase, feeds, wake).text)
            self.assertEqual(handle_command(path, 99, f'/watch {arg}', passphrase, feeds, wake), '')
            self.assertIn('Watch #1 saved', handle_command(path, 42, f'/watch {arg}', passphrase, feeds, wake).text)
            watch = replace(SELECTION, date='2099-01-01', time='*', url='')
            save_result(path, 1, watch, Availability('waiting'), now)
            self.assertIn('Waiting for bookings to open', handle_command(path, 42, '/status 1', passphrase, feeds, wake).text)
            sold = Availability('open', 'unavailable', '19:30')
            save_result(path, 1, watch, sold, now)
            save_result(path, 1, watch, sold, now)
            save_result(path, 1, watch, Availability('open', 'available', '19:30', ('J1', 'J2')), now)
            monitor = Monitor(path, telegram, feeds, 60, wake, shutdown)
            telegram.send.side_effect = TelegramError(429, 10)
            with self.assertLogs(level='WARNING'):
                monitor.deliver()
            with database(path) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM alerts').fetchone()[0], 2)
            telegram.send.reset_mock(side_effect=True)
            restarted = Monitor(path, telegram, feeds, 60, wake, shutdown)
            restarted.deliver()
            telegram.send.assert_not_called()
            with patch.object(runtime, 'datetime', wraps=datetime) as clock:
                clock.now.return_value = now + timedelta(seconds=30)
                restarted.deliver()
            sent = [call.args[1] for call in telegram.send.call_args_list]
            self.assertEqual(len(sent), 2)
            self.assertIn('Tickets available to book', sent[0].text)
            self.assertIn('<code>J1, J2</code>', sent[1].text)
            monitor.deliver()
            self.assertEqual(telegram.send.call_count, 2)
            self.assertIn('removed', handle_command(path, 42, '/stop 1', passphrase, feeds, wake).text)


class RuntimeTests(unittest.TestCase):
    def test_supervisor_restarts_a_failed_child_and_returns_its_final_exit_status(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'sleep') as wait, self.assertLogs(level='WARNING'):
            script = Path(folder) / 'bot.py'
            script.write_text(
                'from pathlib import Path\n'
                'marker = Path(__file__).with_suffix(".marker")\n'
                'if not marker.exists():\n'
                '    marker.touch()\n'
                '    raise SystemExit(75)\n'
                'raise SystemExit(7)\n', encoding='utf-8',
            )
            with patch.object(runtime, 'ROOT', script.parent):
                self.assertEqual(run_supervised(), 7)
            wait.assert_called_once_with(5)

    def test_slow_chat_does_not_block_new_updates_in_another_chat(self):
        telegram = Mock()
        shutdown = threading.Event()
        slow_started = threading.Event()
        release_slow = threading.Event()
        other_done = threading.Event()
        same_done = threading.Event()
        acknowledged = []
        errors = []
        updates = [{'update_id': index, 'message': {'chat': {'id': chat}}}
                   for index, chat in ((1, 42), (2, 42), (3, 43))]

        def poll(method, payload, timeout):
            offset = payload['offset']
            acknowledged.append(offset)
            if offset == 4:
                shutdown.set()
            batch = updates if slow_started.is_set() else updates[:2]
            return [update for update in batch if update['update_id'] >= offset]

        def process(telegram, path, update, *args, **kwargs):
            if update['update_id'] == 1:
                slow_started.set()
                release_slow.wait(5)
            elif update['update_id'] == 2:
                same_done.set()
            else:
                other_done.set()

        def run():
            try:
                receive(telegram, None, '', {}, threading.Event(), shutdown=shutdown)
            except Exception as error:
                errors.append(error)

        telegram.call.side_effect = poll
        with patch.object(runtime, 'handle_update', side_effect=process):
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(other_done.wait(3))
                self.assertFalse(same_done.is_set())
                self.assertEqual(set(acknowledged), {0})
                release_slow.set()
                self.assertTrue(same_done.wait(3))
                self.assertTrue(shutdown.wait(3))
            finally:
                shutdown.set()
                release_slow.set()
                worker.join(5)
        self.assertEqual(errors, [])
        self.assertIn(4, acknowledged)

    def test_failed_worker_shuts_down_the_bot_with_restart_exit_code(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'ROOT', Path(folder)), \
                patch.object(runtime, 'load_settings', return_value=('test', 'secret', 60, 15, 15, 'off', {}, '')), \
                patch.object(Monitor, 'run', side_effect=RuntimeError('worker failed')), \
                patch.object(runtime, 'receive') as receive_updates, self.assertLogs(level='ERROR') as logs:
            receive_updates.side_effect = lambda *args, shutdown, **kwargs: self.assertTrue(shutdown.wait(3))
            with self.assertRaises(SystemExit) as exit_status:
                main()
        self.assertEqual(exit_status.exception.code, 75)
        self.assertTrue(any('Monitoring worker failed' in message for message in logs.output))


class ClearChatTests(unittest.TestCase):
    def test_clear_requires_owner_confirmation_and_deletes_only_eligible_chat_messages(self):
        now = int(NOW.timestamp())
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'time', return_value=now):
            path = Path(folder) / 'test.db'
            initialize(path)
            wake = threading.Event()
            password = 'test-passphrase-1234'
            chat = {'id': 42, 'type': 'private'}
            handle_command(path, 42, f'/start {password}', password, {}, wake)
            handle_command(path, 42, f'/watch district | Example | Hyderabad | Example Cinema | 2099-01-01 | * | J | 2 | {DISTRICT_URL}',
                           password, {}, wake)
            self.assertEqual(handle_command(path, 99, '/clear', password, {}, wake), '')
            client = Telegram('test-token', path)
            client.call = Mock(return_value={'message_id': 10, 'date': now - 60})
            client.send(42, 'A bot reply')
            remember_chat_message(path, 42, {'message_id': 11, 'date': now - 49 * 3600})
            remember_chat_message(path, 42, {'message_id': 12, 'date': now - 60, 'dice': {}})
            remember_chat_message(path, 42, {'message_id': 13, 'date': now - 25 * 3600, 'dice': {}})
            remember_chat_message(path, 99, {'message_id': 14, 'date': now - 30})

            telegram = Mock()
            handle_update(telegram, path, {'message': {'chat': chat, 'message_id': 15, 'date': now, 'text': '/clear'}},
                          password, {}, wake)
            confirmation = telegram.send.call_args.args[1]
            self.assertFalse(telegram.call.called)
            confirm = confirmation.keyboard[0][0]['callback_data']
            cancel = confirmation.keyboard[0][1]['callback_data']

            def tap(data, *, sender=42, prompt_id=16):
                handle_update(telegram, path, {'callback_query': {
                    'id': 'test-clear', 'from': {'id': sender}, 'data': data,
                    'message': {'chat': chat, 'message_id': prompt_id, 'date': now},
                }}, password, {}, wake)

            tap(confirm, sender=99)
            tap(cancel)
            tap(confirm)
            self.assertFalse(any(call.args[0] == 'deleteMessages' for call in telegram.call.call_args_list))
            handle_update(telegram, path, {'message': {'chat': chat, 'message_id': 17, 'date': now, 'text': '/clear'}},
                          password, {}, wake)
            confirm = telegram.send.call_args.args[1].keyboard[0][0]['callback_data']
            tap(confirm, prompt_id=18)
            tap(confirm, prompt_id=18)
            deletions = [call.args[1] for call in telegram.call.call_args_list if call.args[0] == 'deleteMessages']
            self.assertEqual(deletions, [{'chat_id': 42, 'message_ids': [i for i in range(1, 19) if i != 12]}])
            with database(path) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM watches').fetchone()[0], 1)
                self.assertEqual([row['message_id'] for row in db.execute('SELECT * FROM chat_messages')], [12])

    def test_reply_clear_includes_untracked_messages_between_anchor_and_confirmation(self):
        now = int(NOW.timestamp())
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'time', return_value=now):
            path = Path(folder) / 'test.db'
            initialize(path)
            wake, telegram = threading.Event(), Mock()
            chat = {'id': 42, 'type': 'private'}
            password = 'test-passphrase-1234'
            handle_command(path, 42, f'/start {password}', password, {}, wake)
            remember_chat_message(path, 42, {'message_id': 149, 'date': now - 120})
            handle_update(telegram, path, {'message': {
                'chat': chat, 'message_id': 259, 'date': now, 'text': '/clear',
                'reply_to_message': {'chat': chat, 'message_id': 150, 'date': now - 60},
            }}, password, {}, wake)
            prompt = telegram.send.call_args.args[1]
            self.assertIn('message you replied to', prompt.text)
            handle_update(telegram, path, {'callback_query': {
                'id': 'clear-anchored', 'from': {'id': 42}, 'data': prompt.keyboard[0][0]['callback_data'],
                'message': {'chat': chat, 'message_id': 260, 'date': now},
            }}, password, {}, wake)
            deletions = [call.args[1] for call in telegram.call.call_args_list if call.args[0] == 'deleteMessages']
            self.assertEqual(deletions, [{'chat_id': 42, 'message_ids': list(range(150, 250))},
                                         {'chat_id': 42, 'message_ids': list(range(250, 261))}])
            with database(path) as db:
                self.assertEqual([row['message_id'] for row in db.execute('SELECT * FROM chat_messages')], [149])

    def test_clear_batches_messages_and_preserves_rejected_ids_for_retry(self):
        now = int(NOW.timestamp())
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            with database(path) as db:
                db.executemany('INSERT INTO chat_messages VALUES (42, ?, ?, 0)',
                               ((message_id, now) for message_id in range(1, 103)))

            def delete(method, payload):
                self.assertEqual(method, 'deleteMessages')
                self.assertLessEqual(len(payload['message_ids']), 100)
                if 101 in payload['message_ids']:
                    raise TelegramError(400)

            telegram = Mock()
            telegram.call.side_effect = delete
            clear_chat_messages(telegram, path, 42, list(range(1, 103)))
            with database(path) as db:
                self.assertEqual([row['message_id'] for row in db.execute('SELECT * FROM chat_messages')], [101])
            self.assertIn('could not be deleted', telegram.send.call_args.args[1])


class WatchNumberTests(unittest.TestCase):
    def test_new_watch_starts_at_one_after_all_previous_watches_are_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            wake = threading.Event()
            password = 'test-passphrase-1234'

            def command(text, message_id=None):
                return handle_command(path, 42, text, password, {}, wake, message_id=message_id)

            command(f'/start {password}')
            for number in range(1, 4):
                self.assertIn(f'Watch #{number} saved', command(
                    f'/watch district | Example {number} | Hyderabad | Example Cinema | 2099-01-01 | * | J | 2 | {DISTRICT_URL}',
                ).text)
            self.assertIn('Watch #1 removed', command('/stop 1', message_id=101).text)
            self.assertIn('Watch #3', command('/status 3').text)
            self.assertIn('Watch #2 removed', command('/stop 2', message_id=102).text)
            self.assertIn('Watch #3 removed', command('/stop 3', message_id=103).text)
            self.assertIn('Watch #1 saved', command(
                f'/watch district | Fresh watch | Hyderabad | Example Cinema | 2099-01-01 | * | J | 2 | {DISTRICT_URL}',
            ).text)
            self.assertEqual(command('/stop 1', message_id=101), '')
            self.assertIn('#1 · Fresh watch', command('/list').text)
            self.assertIn('Watch #1', command('/status 1').text)
            self.assertIn('Watch not found', command('/status 4'))
            with database(path) as db:
                watch = db.execute('SELECT id, watch_number, selection FROM watches').fetchone()
                self.assertEqual((watch['id'], watch['watch_number']), (4, 1))
            saved = Selection(**json.loads(watch['selection']))
            save_result(path, 4, saved, Availability('open', 'available', '19:30', ('J1', 'J2')), NOW)
            with database(path) as db:
                alert = db.execute('SELECT watch, message FROM alerts').fetchone()
                self.assertEqual(alert['watch'], 4)
                self.assertIn(' · #1\n\n', alert['message'])
            self.assertIn('Watch #1 removed', command('/stop 1', message_id=104).text)

    def test_migration_numbers_remaining_watches_and_pending_alerts_per_chat(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            template = json.dumps(asdict(SELECTION))
            with database(path) as db:
                db.executescript('''
                    CREATE TABLE watches (id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, selection TEXT NOT NULL,
                                          latest TEXT, checked_at TEXT, booking_alert INTEGER, row_alert INTEGER,
                                          last_known_row TEXT);
                    CREATE TABLE alerts (id INTEGER PRIMARY KEY, watch INTEGER NOT NULL REFERENCES watches(id),
                                         message TEXT NOT NULL, keyboard TEXT);
                ''')
                db.executemany('INSERT INTO watches (id, chat, selection, row_alert) VALUES (?, ?, ?, 1)',
                               ((4, 42, template), (5, 77, template), (6, 42, template)))
                db.execute('INSERT INTO alerts (watch, message) VALUES (4, ?)', ('<b>Seats available</b> · #4\n\nDetails',))
                db.execute('INSERT INTO alerts (watch, message) VALUES (6, ?)', ('Seats available\n\n#6 · Details',))
            initialize(path)
            initialize(path)
            with database(path) as db:
                watches = [tuple(row) for row in db.execute('SELECT id, watch_number, row_alert FROM watches ORDER BY id')]
                self.assertEqual(watches, [(4, 1, 1), (5, 1, 1), (6, 2, 1)])
                messages = [row['message'] for row in db.execute('SELECT message FROM alerts ORDER BY id')]
                self.assertEqual(messages, ['<b>Seats available</b> · #1\n\nDetails', 'Seats available\n\n#2 · Details'])


class WatchManagementTests(unittest.TestCase):
    def test_watch_list_paginates_at_capacity_and_opens_status(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            secret = 'owner-secret-1234'
            wake = threading.Event()
            handle_command(path, 42, f'/start {secret}', secret, {}, wake)
            long_name = '<&' * 60
            selection = replace(SELECTION, date='2099-01-01', movie=long_name, theatre=long_name, row='R' * 16)
            with database(path) as db:
                db.executemany('INSERT INTO watches (chat, watch_number, selection, paused) VALUES (42, ?, ?, 1)',
                               ((number, json.dumps(asdict(replace(selection, movie=f'{number} {long_name}'))))
                                for number in range(1, 26)))
            page = handle_command(path, 42, '/list', secret, {}, wake)
            self.assertIn('Page 1 of 4', page.text)
            self.assertLess(len(unescape(re.sub(r'<[^>]+>', '', page.text))), 4096)
            more = next(button['callback_data'] for row in page.keyboard for button in row if 'More watches' in button['text'])
            second, _, edit = handle_manage_callback(path, 42, more, {}, wake)
            self.assertTrue(edit)
            self.assertIn('Page 2 of 4', second.text)
            status, _, edit = handle_manage_callback(path, 42, second.keyboard[0][0]['callback_data'], {}, wake)
            self.assertTrue(edit)
            self.assertIn('Watch #17 · Paused', status.text)

    def test_health_shows_worker_cycles_and_queue_age_to_owner_only(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'datetime', wraps=datetime) as clock:
            path = Path(folder) / 'test.db'
            initialize(path)
            clock.now.return_value = NOW
            monitor = Monitor(path, Mock(), {}, 60, threading.Event(), threading.Event())
            monitor.last_monitor_cycle = NOW - timedelta(seconds=5)
            monitor.last_delivery_cycle = NOW - timedelta(seconds=30)
            secret, invite = 'owner-secret-1234', 'beta-secret-1234'

            def command(chat, text):
                return handle_command(path, chat, text, secret, {}, monitor.wake, invite_code=invite, monitor=monitor)

            command(42, f'/start {secret}')
            command(43, f'/start {invite}')
            with database(path) as db:
                db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (42, 1, ?)',
                           (json.dumps(asdict(SELECTION)),))
            save_result(path, 1, SELECTION, Availability('open', show='19:30'), NOW - timedelta(minutes=4))
            status = command(42, '/health').text
            self.assertIn('Monitoring cycle · 13 Dec 2026 · 09:59:55 IST', status)
            self.assertIn('Delivery cycle · 13 Dec 2026 · 09:59:30 IST', status)
            self.assertIn('1 pending · oldest 4 min', status)
            self.assertEqual(command(43, '/health'), '')

    def test_health_reports_check_duration_lateness_and_last_usable_result(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'datetime', wraps=datetime) as clock:
            path = Path(folder) / 'test.db'
            initialize(path)
            feeds = {'district': ('https://example.com/check', '')}
            monitor = Monitor(path, Mock(), feeds, 60, threading.Event(), threading.Event())
            with database(path) as db:
                db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (42, 1, ?)',
                           (json.dumps(asdict(SELECTION)),))

            clock.now.return_value = NOW
            with patch.object(runtime, 'check_feed', return_value=Availability('waiting')), \
                    patch.object(runtime, 'monotonic', side_effect=(100, 102.5)):
                monitor.check(1, SELECTION)
            with database(path) as db:
                status = runtime.health_message(db, monitor, NOW).text
            self.assertIn('District feed · check 2.5s · last usable 13 Dec 2026 · 10:00:00 IST', status)

            monitor.cooldown['district-feed'] = 120
            clock.now.return_value = NOW + timedelta(seconds=27)
            with patch.object(runtime, 'check_feed', side_effect=SourceError('Unavailable')) as feed, \
                    patch.object(runtime, 'monotonic', side_effect=(117, 124, 127)):
                monitor.check(1, SELECTION)
                feed.assert_not_called()
                monitor.check(1, SELECTION)
                feed.assert_called_once()
            with database(path) as db:
                status = runtime.health_message(db, monitor, clock.now.return_value).text
            self.assertIn('District feed · check 3.0s · 4.0s past due · last usable 13 Dec 2026 · 10:00:00 IST', status)

    def test_beta_users_have_independent_watch_numbers_and_controls(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            wake = threading.Event()
            password = 'test-passphrase-1234'
            invite = 'test-beta-invite-123'

            def command(chat, text, *, invite_code=invite):
                return handle_command(path, chat, text, password, {}, wake, invite_code=invite_code)

            command(42, f'/start {password}')
            self.assertEqual(command(77, f'/start {invite}', invite_code=''), '')
            self.assertIn('beta invite code', command(77, f'/start {password}'))
            self.assertIn('Movie Ticket Watch', command(77, f'/start {invite}').text)
            for chat, movie in ((42, 'Owner Movie'), (77, 'Beta Movie')):
                self.assertIn('Watch #1 saved', command(chat,
                    f'/watch district | {movie} | Hyderabad | Example Cinema | 2099-01-01 | * | J | 2 | {DISTRICT_URL}',
                ).text)

            def button(message, label):
                return next(item['callback_data'] for row in message.keyboard for item in row if item['text'] == label)

            owner_status = command(42, '/status 1')
            self.assertIn('Owner Movie', owner_status.text)
            beta_list = command(77, '/list').text
            self.assertIn('#1 · Beta Movie', beta_list)
            self.assertNotIn('Owner Movie', beta_list)
            pause = button(owner_status, 'Pause')
            reply, notice, _ = handle_manage_callback(path, 77, pause, {}, wake)
            self.assertEqual(reply, '')
            self.assertIn('no longer available', notice)

            paused, _, _ = handle_manage_callback(path, 42, pause, {}, wake)
            self.assertIn('Watch #1 · Paused', paused.text)
            with database(path) as db:
                watch = db.execute('SELECT * FROM watches WHERE chat = 42').fetchone()
            selection = Selection(**json.loads(watch['selection']))
            save_result(path, watch['id'], selection, Availability('open', 'available', '19:30', ('J1', 'J2')), NOW, 0)
            with database(path) as db:
                self.assertIsNone(db.execute('SELECT latest FROM watches WHERE chat = 42').fetchone()[0])
            resumed, _, _ = handle_manage_callback(path, 42, button(paused, 'Resume'), {}, wake)

            shows = tuple(ShowAvailability(str(hour), f'{hour:02}:30', 'open') for hour in range(10, 22))
            save_result(path, watch['id'], selection, Availability('open', shows=shows), NOW, 2)
            status = command(42, '/status 1')
            self.assertIn('1–10 of 12', status.text)
            later, _, _ = handle_manage_callback(path, 42, button(status, 'Later shows ›'), {}, wake)
            self.assertIn('11–12 of 12', later.text)
            self.assertIn('21:30', later.text)

            options, _, _ = handle_manage_callback(path, 42, button(resumed, 'Edit'), {}, wake)
            row_button = button(options, 'Seat row')
            self.assertEqual(handle_watch_callback(path, 77, row_button, {}, wake)[0], '')

            def press(prompt, label):
                return handle_watch_callback(path, 42, button(prompt, label), {}, wake)[0]

            press(options, 'Seat row')
            review = command(42, 'K')
            language = press(press(review, 'Preferences'), 'Language')
            review = press(language, 'Telugu')
            show_format = press(press(review, 'Preferences'), 'Format')
            review = press(show_format, 'IMAX 3D')
            adjacent = press(press(review, 'Preferences'), 'Adjacent seats')
            review = press(adjacent, 'Seats together')
            self.assertIn('Watch #1 updated', press(review, 'Save watch').text)
            save_result(path, watch['id'], selection, Availability('open'), NOW + timedelta(minutes=1), 2)
            with database(path) as db:
                edited = db.execute('SELECT * FROM watches WHERE chat = 42').fetchone()
                self.assertEqual(edited['id'], watch['id'])
                self.assertEqual(edited['watch_number'], 1)
                self.assertIsNone(edited['latest'])
                self.assertEqual(db.execute('SELECT count(*) FROM alerts').fetchone()[0], 0)
                self.assertEqual(Selection(**json.loads(edited['selection'])),
                                 replace(selection, row='K', adjacent=True, language='Telugu', format='IMAX 3D'))


class WatchSetupTests(unittest.TestCase):
    def test_guided_showtime_picker_uses_configured_feed_without_a_public_link(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'district_theatre_directory', return_value=()), \
                patch.object(runtime, 'listing_directory', return_value=()), patch.object(runtime, 'lookup_showtimes') as public, \
                patch.object(runtime, 'movie_directory', return_value=()), \
                patch.object(runtime, 'check_feed') as feed:
            path = Path(folder) / 'test.db'
            initialize(path)
            telegram, wake = Mock(), threading.Event()
            feed_config = {'district': ('https://example.com/feed', '')}
            secret = 'owner-secret-1234'
            chat = {'id': 42, 'type': 'private'}
            feed.return_value = Availability('open', shows=(
                ShowAvailability('one', '16:45', 'open'), ShowAvailability('two', '21:30', 'open'),
            ))
            for index, value in enumerate((f'/start {secret}', '/watch', 'District', 'Hyderabad', 'Example',
                                           'Example Cinema', '2099-01-01', 'Skip'), 1):
                handle_update(telegram, path, {'message': {'chat': chat, 'message_id': index, 'text': value}},
                              secret, feed_config, wake)
            feed.assert_called_once()
            public.assert_not_called()
            message = telegram.send.call_args.args[1]
            labels = {button['text'] for row in message.keyboard for button in row}
            self.assertTrue({'16:45', '21:30', 'Pick a time'}.issubset(labels))

    def test_any_seat_button_saves_the_count_and_delivers_an_alert_for_either_platform(self):
        for platform, url in (('district', DISTRICT_URL),
                              ('bms', 'https://seats.movie/hyderabad/cinemas/example-cinema-exam')):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'test.db'
                initialize(path)
                wake, telegram = threading.Event(), Mock()
                password = 'test-passphrase-1234'
                settings = asdict(replace(SELECTION, date='2099-01-01', platform=platform, url=url, alert_mode='seats'))
                settings.pop('row')
                settings.pop('count')

                def send(text):
                    return handle_command(path, 42, text, password, {}, wake)

                def callback(prompt, label):
                    return next(button['callback_data'] for row in prompt.keyboard for button in row if button['text'] == label)

                def tap(prompt, label):
                    return handle_watch_callback(path, 42, callback(prompt, label), {}, wake)[0]

                send(f'/start {password}')
                with database(path) as db:
                    db.execute('INSERT INTO watch_drafts (chat, nonce, answers) VALUES (?, ?, ?)',
                               (42, '0123456789abcdef', json.dumps(settings)))
                count = tap(send('/watch'), 'Any row, any seat')
                self.assertIn('How many seats?', count.text)
                review = send('2')
                self.assertIn('Any row, any seat · 2 seats requested', review.text)
                self.assertIn('Watch #1 saved', tap(review, 'Save watch').text)
                with database(path) as db:
                    saved = db.execute('SELECT id, selection FROM watches').fetchone()
                selection = Selection(**json.loads(saved['selection']))
                self.assertEqual((selection.row, selection.count), (ANY_ROW, 2))
                save_result(path, saved['id'], selection, Availability('open', 'unavailable', '19:30'), NOW)
                result = Availability('open', 'available', '19:30', ('F10', 'G10'))
                save_result(path, saved['id'], selection, result, NOW + timedelta(minutes=1))
                with patch.object(runtime, 'datetime', wraps=datetime) as clock:
                    clock.now.return_value = NOW + timedelta(minutes=1)
                    Monitor(path, telegram, {}, 60, wake, threading.Event()).deliver()
                telegram.send.assert_called_once()
                alert = telegram.send.call_args.args[1].text
                self.assertIn('<b>Seats available</b>', alert)
                self.assertIn('<code>F10, G10</code>', alert)
                status = send('/status 1')
                self.assertIn('Any row, any seat', status.text)

                options, _, _ = handle_manage_callback(path, 42, callback(status, 'Change seats'), {}, wake)
                self.assertIn('Which seat row?', tap(options, 'Seat row').text)
                self.assertIn('Watch #1 updated', tap(send('J'), 'Save watch').text)
                options, _, _ = handle_manage_callback(path, 42, callback(send('/status 1'), 'Change seats'), {}, wake)
                review = tap(tap(options, 'Seat row'), 'Any row, any seat')
                self.assertIn('Any row, any seat · 2 seats requested', review.text)
                self.assertIn('Watch #1 updated', tap(review, 'Save watch').text)

    def test_city_opens_paginated_movie_picker_with_manual_entry_for_both_providers(self):
        for platform, slug, code_prefix in (('bms', 'vizag-visakhapatnam', 'et'), ('district', 'vizag', 'mv')):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as folder, \
                    patch.object(runtime, 'movie_directory') as catalog, patch.object(runtime, 'listing_directory', return_value=()), \
                    patch.object(runtime, 'district_theatre_directory', return_value=()):
                path = Path(folder) / 'test.db'
                initialize(path)
                wake, telegram = threading.Event(), Mock()
                secret = 'test-passphrase-1234'
                chat = {'id': 42, 'type': 'private'}
                movies = tuple(Listing(f'{code_prefix}{number}', f'Movie {number:02}',
                                       DISTRICT_URL.replace('hyderabad', slug).replace('1234', str(number))
                                       if platform == 'district' else '', slug)
                               for number in range(1, 11))
                catalog.return_value = tuple(reversed(movies))

                def send(text):
                    handle_update(telegram, path, {'message': {'chat': chat, 'text': text}}, secret, {}, wake)
                    return telegram.send.call_args.args[1]

                def tap(prompt, label):
                    data = next(button['callback_data'] for row in prompt.keyboard for button in row if button['text'] == label)
                    callback = {'id': 'movie', 'from': {'id': 42}, 'message': {'chat': chat, 'message_id': 25}, 'data': data}
                    handle_update(telegram, path, {'callback_query': callback}, secret, {}, wake)
                    return telegram.edit.call_args.args[2]

                send(f'/start {secret}')
                send('/watch')
                self.assertIn('2 of 8', send(platform).text)
                picker = send('Vizag')
                self.assertIn('3 of 8', picker.text)
                self.assertIn('Which movie in Vizag?', picker.text)
                self.assertIn('1–8 of 10', picker.text)
                self.assertEqual(picker.keyboard[0][0]['text'], 'Movie 01')
                self.assertEqual(catalog.call_args.args[:2], (platform, slug))
                second = tap(picker, 'Next ›')
                self.assertIn('9–10 of 10', second.text)
                self.assertEqual(tap(second, '‹ Previous'), picker)
                self.assertIn('Which theatre in Vizag?', tap(second, 'Movie 10').text)
                with database(path) as db:
                    answers = json.loads(db.execute('SELECT answers FROM watch_drafts').fetchone()[0])
                self.assertEqual(answers['movie'], 'Movie 10')
                if platform == 'district':
                    self.assertEqual((answers['movie_ids'], answers['url']), (['mv10'], movies[-1].url))

                picker = send('/back')
                self.assertIn('Which movie in Vizag?', picker.text)
                manual = tap(picker, 'Type movie name')
                self.assertIn('Type the movie title', manual.text)
                self.assertEqual(tap(manual, 'Browse movies'), send('/watch'))
                self.assertIn('Which theatre in Vizag?', send('Unlisted Movie').text)
                with database(path) as db:
                    answers = json.loads(db.execute('SELECT answers FROM watch_drafts').fetchone()[0])
                self.assertEqual(answers['movie'], 'Unlisted Movie')
                self.assertNotIn('movie_ids', answers)
                self.assertNotIn('url', answers)

                catalog.side_effect = SourceError('Catalog unavailable')
                self.assertIn('catalog could not be reached', send('/back').text)
                self.assertIn('Which theatre in Vizag?', send('Another Unlisted Movie').text)

    def test_movie_picker_preserves_locality_with_an_alternate_booking_region(self):
        for locality, region in (('Remuna', 'Balasore'), ('Visakhapatnam', 'Vizag')):
            with self.subTest(locality=locality), tempfile.TemporaryDirectory() as folder, \
                    patch.object(runtime, 'movie_directory') as catalog, \
                    patch.object(runtime, 'district_theatre_directory', return_value=()) as theatres:
                path = Path(folder) / 'test.db'
                initialize(path)
                telegram, wake = Mock(), threading.Event()
                secret = 'test-passphrase-1234'
                chat = {'id': 42, 'type': 'private'}
                movie_url = DISTRICT_URL.replace('hyderabad', region.lower())
                movie = Listing('mv1234', 'Regional Movie', movie_url, region.lower())
                catalog.side_effect = lambda platform, city, period: () if city == 'remuna' else (movie,)

                def send(text):
                    handle_update(telegram, path, {'message': {'chat': chat, 'text': text}}, secret, {}, wake)
                    return telegram.send.call_args.args[1]

                def tap(prompt, label):
                    data = next(button['callback_data'] for row in prompt.keyboard for button in row if button['text'] == label)
                    callback = {'id': 'region', 'from': {'id': 42}, 'message': {'chat': chat, 'message_id': 25}, 'data': data}
                    telegram.edit.reset_mock()
                    handle_update(telegram, path, {'callback_query': callback}, secret, {}, wake)
                    return telegram.edit.call_args.args[2] if telegram.edit.called else telegram.send.call_args.args[1]

                for text in (f'/start {secret}', '/watch', 'District'):
                    send(text)
                picker = send(locality)
                if locality == 'Remuna':
                    self.assertIn('No published movies', picker.text)
                    question = tap(picker, 'Search another booking region')
                    self.assertIn('Which booking region should I search for movies?', question.text)
                    self.assertIn('Which movie in Remuna?', tap(question, 'Back').text)
                    tap(send('/watch'), 'Search another booking region')
                    picker = send(region)
                self.assertIn(f'Which movie in {region}?', picker.text)
                self.assertIn(f'Your locality · {locality}', picker.text)
                self.assertIn(f'Which theatre in {region}?', tap(picker, 'Regional Movie').text)
                self.assertEqual(theatres.call_args.args[0], region.lower())
                with database(path) as db:
                    answers = json.loads(db.execute('SELECT answers FROM watch_drafts').fetchone()[0])
                self.assertEqual((answers['city'], answers['booking_region'], answers['url']), (locality, region, movie_url))

    def test_movie_opens_theatre_picker_with_pages_or_manual_entry_for_both_providers(self):
        for platform in ('bms', 'district'):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as folder, \
                    patch.object(runtime, 'movie_directory', return_value=()), \
                    patch.object(runtime, 'listing_directory') as listing, patch.object(runtime, 'district_theatre_directory') as district:
                path = Path(folder) / 'test.db'
                initialize(path)
                wake, telegram = threading.Event(), Mock()
                password = 'test-passphrase-1234'
                chat = {'id': 42, 'type': 'private'}
                cinemas = tuple(Listing(f't{number}' if platform == 'bms' else str(number), f'Theatre {number:02}',
                                         f'https://seats.movie/hyderabad/cinemas/theatre-t{number}' if platform == 'bms' else '',
                                         'hyderabad', ('Example',) if platform == 'district' and number == 10 else ())
                                for number in range(1, 11))
                listing.return_value = district.return_value = cinemas

                def send(text):
                    handle_update(telegram, path, {'message': {'chat': chat, 'text': text}}, password, {}, wake)
                    return telegram.send.call_args.args[1]

                def tap(prompt, label):
                    data = next(button['callback_data'] for row in prompt.keyboard for button in row if button['text'] == label)
                    callback = {'id': 'theatre', 'from': {'id': 42}, 'message': {'chat': chat, 'message_id': 25}, 'data': data}
                    handle_update(telegram, path, {'callback_query': callback}, password, {}, wake)
                    return telegram.edit.call_args.args[2]

                send(f'/start {password}')
                for text in ('/watch', platform, 'Hyderabad'):
                    send(text)
                picker = send('Example')
                self.assertIn('Which theatre in Hyderabad?', picker.text)
                self.assertIn('1–8 of 10', picker.text)
                self.assertEqual(picker.keyboard[0][0]['text'], 'Theatre 01' if platform == 'bms' else 'Theatre 10')
                second = tap(picker, 'Next ›')
                self.assertIn('9–10 of 10', second.text)
                tapped = 'Theatre 10' if platform == 'bms' else 'Theatre 09'
                self.assertIn('Which date', tap(second, tapped).text)
                with database(path) as db:
                    draft = json.loads(db.execute('SELECT answers FROM watch_drafts').fetchone()[0])
                self.assertEqual(draft['theatre'], tapped)
                self.assertEqual(draft['cinema_id'], 'T10' if platform == 'bms' else '9')
                if platform == 'bms':
                    self.assertEqual(draft['url'], cinemas[-1].url)
                else:
                    self.assertNotIn('url', draft)

                send('/cancel')
                for text in ('/watch', platform, 'Hyderabad'):
                    send(text)
                self.assertIn('Type the theatre name', tap(send('Example'), 'Type theatre name').text)
                self.assertIn('Which date', send('Unlisted Village Theatre').text)
                with database(path) as db:
                    draft = json.loads(db.execute('SELECT answers FROM watch_drafts').fetchone()[0])
                self.assertEqual(draft['theatre'], 'Unlisted Village Theatre')
                self.assertNotIn('cinema_id', draft)

                send('/cancel')
                listing.side_effect = district.side_effect = SourceError('Directory unavailable')
                for text in ('/watch', platform, 'Hyderabad'):
                    send(text)
                self.assertIn('directory could not be reached', send('Example').text)
                self.assertIn('Which date', send('Offline Theatre').text)

    def test_watch_picker_saves_screen_scoped_row_price_and_alert_mode(self):
        url = 'https://seats.movie/vizag-visakhapatnam/cinemas/example-cinema-exam'
        cinema = Listing('exam', 'Example Cinema', url, 'vizag-visakhapatnam')
        slots = (ShowtimeSlot('08:00', 'Jagadamba', 'English', '3D'),
                 ShowtimeSlot('08:00', 'Ramadevi 4K', 'Telugu', '2D'))

        def showtimes(selection, minute):
            return ShowtimeOptions(('08:00',), ('ET101', 'ET102'), 'EXAM',
                                   tuple(slot for slot in slots if not selection.screen or slot.screen == selection.screen))

        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'listing_directory', return_value=(cinema,)), \
                patch.object(runtime, 'movie_directory', return_value=()), \
                patch.object(runtime, 'lookup_showtimes', side_effect=showtimes), \
                patch.object(runtime, 'lookup_seat_categories', return_value=('Balcony',)), \
                patch.object(runtime, 'lookup_seat_rows', return_value=('F', 'G')) as rows:
            path = Path(folder) / 'test.db'
            initialize(path)
            wake, telegram = threading.Event(), Mock()
            secret = 'test-passphrase-1234'
            chat = {'id': 42, 'type': 'private'}

            def send(text):
                handle_update(telegram, path, {'message': {'chat': chat, 'text': text}}, secret, {}, wake)
                return telegram.send.call_args.args[1]

            def tap(message, label):
                data = next(button['callback_data'] for row in message.keyboard for button in row if button['text'] == label)
                callback = {'id': 'tap', 'from': {'id': 42}, 'message': {'chat': chat, 'message_id': 25}, 'data': data}
                telegram.send.reset_mock()
                telegram.edit.reset_mock()
                handle_update(telegram, path, {'callback_query': callback}, secret, {}, wake)
                return telegram.edit.call_args.args[2] if telegram.edit.called else telegram.send.call_args.args[1]

            for value in (f'/start {secret}', '/watch', 'bms', 'Vizag', 'Example', 'Example Cinema'):
                send(value)
            screens = tap(send('2099-01-01'), 'Choose screen')
            self.assertIn('08:00 IST · Jagadamba · English · 3D', screens.text)
            pick_time = tap(screens, 'Ramadevi 4K')
            self.assertIn('Screen · Ramadevi 4K', pick_time.text)
            row = tap(pick_time, '08:00')
            row = tap(tap(row, 'Choose seat category'), 'Balcony')
            choices = tap(row, 'Browse rows')
            self.assertIn('Category · Balcony', choices.text)
            self.assertEqual((rows.call_args.args[0].screen, rows.call_args.args[0].seat_category), ('Ramadevi 4K', 'Balcony'))
            self.assertIn('How many seats', tap(choices, 'F').text)
            review = send('2')
            self.assertIn('Booking region · Vizag (Visakhapatnam)', review.text)
            tap(tap(review, 'Preferences'), 'Price ceiling')
            review = send('250')
            review = tap(tap(tap(review, 'Preferences'), 'Alert types'), 'My seats are available')
            tap(review, 'Save watch')
            with database(path) as db:
                watch = Selection(**json.loads(db.execute('SELECT selection FROM watches').fetchone()[0]))
            self.assertEqual((watch.screen, watch.seat_category, watch.row, watch.alert_mode, watch.max_seat_price),
                             ('Ramadevi 4K', 'Balcony', 'F', 'seats', 250))

    def test_category_picker_saves_published_name_and_can_change_it_from_watch_card(self):
        cinema_url = 'https://seats.movie/hyderabad/cinemas/example-cinema-exam'
        provider_link = 'https://in.bookmyshow.com/movies/hyd/seat-layout/ET5678/EXAM/444/20990101'
        cinema = Listing('exam', 'Example Cinema', cinema_url, 'hyderabad')
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'listing_directory', return_value=(cinema,)), \
                patch.object(runtime, 'bookmyshow_link_details', return_value={'movie': 'Example', 'time': '20:31'}), \
                patch.object(runtime, 'lookup_seat_categories', return_value=('Balcony', 'Lower Balcony')) as categories:
            path = Path(folder) / 'test.db'
            initialize(path)
            wake, telegram = threading.Event(), Mock()
            secret = 'test-passphrase-1234'
            chat = {'id': 42, 'type': 'private'}

            def send(text):
                handle_update(telegram, path, {'message': {'chat': chat, 'text': text}}, secret, {}, wake)
                return telegram.send.call_args.args[1]

            def tap(message, label):
                data = next(button['callback_data'] for row in message.keyboard for button in row if button['text'] == label)
                callback = {'id': 'tap', 'from': {'id': 42}, 'message': {'chat': chat, 'message_id': 25}, 'data': data}
                telegram.send.reset_mock()
                telegram.edit.reset_mock()
                handle_update(telegram, path, {'callback_query': callback}, secret, {}, wake)
                return telegram.edit.call_args.args[2] if telegram.edit.called else telegram.send.call_args.args[1]

            send(f'/start {secret}')
            categories_prompt = tap(send(provider_link), 'Choose seat category')
            categories.assert_called_once()
            self.assertEqual(categories.call_args.args[0].session_id, '444')
            self.assertIn('Lower Balcony', tap(categories_prompt, 'Lower Balcony').text)
            send('J')
            self.assertIn('Lower Balcony', send('2').text)
            saved = send('Save watch')
            menu = tap(saved, 'Change seats')
            category_prompt = tap(menu, 'Seat category')
            editing = tap(category_prompt, 'Balcony')
            tap(editing, 'Save watch')
            with database(path) as db:
                selection = Selection(**json.loads(db.execute('SELECT selection FROM watches').fetchone()[0]))
            self.assertEqual((selection.seat_category, selection.row, selection.session_id), ('Balcony', 'J', '444'))

    def test_pasting_bookmyshow_seat_link_prefills_and_saves_its_exact_session(self):
        cinema_url = 'https://seats.movie/hyderabad/cinemas/example-cinema-exam'
        provider_link = 'https://in.bookmyshow.com/movies/hyd/seat-layout/ET5678/EXAM/444/20990101'
        cinema = Listing('exam', 'Example Cinema', cinema_url, 'hyderabad')
        cinema_payload = {'venue': {'name': cinema.name}, 'events': [{'title': 'Example', 'variants': [
            {'event_code': 'ET5678', 'language': 'Telugu', 'dimension': '3D', 'shows': [
                {'session_id': '444', 'show_datetime': '2099-01-01T20:31:00+05:30'},
                {'session_id': '555', 'show_datetime': '2099-01-01T20:31:00+05:30'},
            ]},
        ]}]}
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'listing_directory', return_value=(cinema,)), \
                patch.object(bookmyshow, 'cinema_listing', return_value=('20990101', cinema_payload)):
            path = Path(folder) / 'test.db'
            initialize(path)
            wake, telegram = threading.Event(), Mock()
            secret = 'test-passphrase-1234'
            chat = {'id': 42, 'type': 'private'}

            def send(text):
                handle_update(telegram, path, {'message': {'chat': chat, 'text': text}}, secret, {}, wake)
                return telegram.send.call_args.args[1]

            send(f'/start {secret}')
            send('/watch')
            self.assertIn('Which seat row', send(provider_link).text)
            send('J')
            review = send('2')
            self.assertIn('Showtime verified', review.text)
            self.assertIn('20:31 IST', review.text)
            self.assertIn('Watch #1 saved', send('Save watch').text)
            with database(path) as db:
                selection = Selection(**json.loads(db.execute('SELECT selection FROM watches').fetchone()[0]))
            self.assertEqual((selection.movie_ids, selection.cinema_id, selection.session_id), (('ET5678',), 'EXAM', '444'))
            self.assertEqual((selection.language, selection.format, selection.url), ('Telugu', '3D', cinema_url))

    def test_village_watch_can_wait_for_listing_in_a_different_booking_region(self):
        day = '2099-01-01'
        movie = 'କଳା'
        theatre = 'ସ୍ଥାନୀୟ ସିନେମା'
        village = 'ରେମୁଣା'
        region = 'Balasore'
        language = 'ଓଡ଼ିଆ'
        url = 'https://www.district.in/movies/example-movie-tickets-in-balasore-MV4321'
        listing = Listing('mv4321', movie, url, 'balasore')
        similar_movie = Listing('mv4322', 'କୁଳା', url.replace('4321', '4322'), 'balasore')
        movie_data = {'@type': 'Movie', 'name': movie, 'url': url}
        show = {'@type': 'ScreeningEvent', 'eventStatus': 'https://schema.org/EventScheduled',
                'location': {'name': theatre}, 'workPresented': movie_data, 'startDate': f'{day}T19:30:00+05:30',
                'inLanguage': language, 'offers': {'availability': 'https://schema.org/InStock', 'url': url}}
        html = ''.join(f'<script type="application/ld+json">{json.dumps(item)}</script>' for item in (movie_data, show))
        catalog = []
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(runtime, 'listing_directory', side_effect=lambda platform, city, period: tuple(catalog)) as directory, \
                patch.object(runtime, 'movie_directory', return_value=()), \
                patch.object(ticket_sources, 'read_url', return_value=html.encode()) as read:
            path = Path(folder) / 'test.db'
            initialize(path)
            wake, telegram = threading.Event(), Mock()
            password = 'test-passphrase-1234'
            chat = {'id': 42, 'type': 'private'}

            def send(text):
                handle_update(telegram, path, {'message': {'chat': chat, 'text': text}}, password, {}, wake)
                return telegram.send.call_args.args[1]

            def tap(message, label):
                data = next(button['callback_data'] for row in message.keyboard for button in row if button['text'] == label)
                callback = {'id': 'tap', 'from': {'id': 42}, 'message': {'chat': chat, 'message_id': 25}, 'data': data}
                telegram.send.reset_mock()
                telegram.edit.reset_mock()
                handle_update(telegram, path, {'callback_query': callback}, password, {}, wake)
                return telegram.edit.call_args.args[2] if telegram.edit.called else telegram.send.call_args.args[1]

            for answer in (f'/start {password}', '/watch', 'District', village, movie, theatre):
                send(answer)
            region_prompt = tap(send(day), 'Search another region')
            self.assertIn('Which booking region', region_prompt.text)
            time_prompt = tap(send(region), 'Watch by name')
            self.assertEqual(directory.call_args.args[:2], ('district', 'balasore'))
            tap(time_prompt, 'Any showtime')
            send('J')
            review = send('2')
            tap(tap(review, 'Preferences'), 'Language')
            saved = tap(send(language), 'Save watch')
            self.assertIn(village, saved.text)
            self.assertIn(region, saved.text)
            with database(path) as db:
                watch = db.execute('SELECT id, selection FROM watches').fetchone()
            selection = Selection(**json.loads(watch['selection']))
            self.assertEqual((selection.city, selection.booking_region, selection.url, selection.language),
                             (village, region, '', language))

            monitor = Monitor(path, telegram, {}, 60, wake, threading.Event())
            catalog.append(similar_movie)
            monitor.check(watch['id'], selection)
            with database(path) as db:
                self.assertEqual(json.loads(db.execute('SELECT latest FROM watches').fetchone()[0])['booking'], 'unconfirmed')
                self.assertEqual(db.execute('SELECT count(*) FROM alerts').fetchone()[0], 0)
            read.assert_not_called()

            catalog.append(listing)
            monitor.next_check.clear()
            monitor.check(watch['id'], selection)
            read.assert_called_once_with(f'{url}?fromdate={day}', 'text/html')
            with database(path) as db:
                latest = json.loads(db.execute('SELECT latest FROM watches').fetchone()[0])
                self.assertEqual((latest['booking'], latest['language'], latest['row']), ('open', language, 'unknown'))
                self.assertIn(village, db.execute('SELECT message FROM alerts').fetchone()[0])

    def test_existing_draft_keeps_its_showtime_when_the_link_moves_earlier(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            wake = threading.Event()
            passphrase = 'test-passphrase-1234'
            handle_command(path, 42, f'/start {passphrase}', passphrase, {}, wake)
            earlier_draft = {'platform': 'district', 'movie': 'Example', 'city': 'Hyderabad', 'theatre': 'Example Cinema',
                             'date': '2099-01-01', 'time': '19:35', 'row': 'J', 'count': 2}
            with database(path) as db:
                db.execute('INSERT INTO watch_drafts (chat, nonce, answers) VALUES (?, ?, ?)',
                           (42, '1234567890abcdef', json.dumps(earlier_draft)))
            prompt = handle_command(path, 42, '/watch', passphrase, {}, wake)
            self.assertIsInstance(prompt, ListingRequest)
            self.assertEqual(prompt.answers['time'], '19:35')
            review = handle_command(path, 42, DISTRICT_URL, passphrase, {}, wake)
            self.assertIn('Review your watch', review.text)
            self.assertIn('19:35 IST', review.text)

    def test_calendar_browses_months_and_selects_a_date_in_the_same_message(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'datetime', wraps=datetime) as clock, \
                patch.object(telegram_views, 'datetime', wraps=datetime) as view_clock, patch.object(runtime, 'listing_directory', return_value=()):
            path = Path(folder) / 'test.db'
            initialize(path)
            clock.now.return_value = NOW
            view_clock.now.return_value = NOW
            wake = threading.Event()
            telegram = Mock()
            passphrase = 'test-passphrase-1234'
            chat = {'id': 42, 'type': 'private'}
            for text in (f'/start {passphrase}', '/watch', 'District', 'Hyderabad', 'Example', 'Example Cinema'):
                prompt = handle_command(path, 42, text, passphrase, {}, wake)

            def tap(view, label):
                button = next(button for row in view.keyboard for button in row if button['text'] == label)
                update = {'callback_query': {
                    'id': 'test-date', 'from': {'id': 42}, 'message': {'chat': chat, 'message_id': 50},
                    'data': button['callback_data'],
                }}
                handle_update(telegram, path, update, passphrase, {}, wake)
                self.assertEqual(telegram.call.call_args.args[0], 'answerCallbackQuery')
                return telegram.edit.call_args.args[2]

            self.assertIn('December 2026', prompt.text)
            self.assertIn('Today', [button['text'] for row in prompt.keyboard for button in row])
            self.assertFalse(any(button['callback_data'].endswith('day-2026-12-12')
                                 for row in prompt.keyboard for button in row))
            january = tap(prompt, 'Jan ›')
            self.assertIn('January 2027', january.text)
            self.assertEqual(telegram.edit.call_args.args[:2], (42, 50))
            self.assertFalse(telegram.send.called)
            self.assertIn('December 2026', tap(january, '‹ Dec').text)
            self.assertIn('Help me find the listing', tap(january, '24').text)
            with database(path) as db:
                draft = json.loads(db.execute('SELECT answers FROM watch_drafts').fetchone()[0])
                self.assertEqual(draft['date'], '2027-01-24')
            edit_count = telegram.edit.call_count
            tap(january, '25')
            self.assertEqual(telegram.edit.call_count, edit_count)
            self.assertIn('has expired', telegram.call.call_args.args[1]['text'])

    def test_guided_setup_validates_and_saves_only_after_confirmation(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime, 'lookup_showtimes', return_value=ShowtimeOptions(('08:00', '19:35'))), \
                patch.object(runtime, 'movie_directory', return_value=()), \
                patch.object(runtime, 'listing_directory', return_value=()):
            path = Path(folder) / 'test.db'
            initialize(path)
            wake = threading.Event()
            telegram = Mock()
            chat = {'id': 42, 'type': 'private'}
            passphrase = 'test-passphrase-1234'
            next_message_id = 0

            def message(text, *, repeat=False):
                nonlocal next_message_id
                if not repeat:
                    next_message_id += 1
                handle_update(telegram, path, {'message': {
                    'chat': chat, 'text': text, 'message_id': next_message_id,
                }}, passphrase, {}, wake)
                return telegram.send.call_args.args[1]

            def press(prompt, label):
                button = next(button for row in prompt.keyboard for button in row if button['text'] == label)
                update = {'callback_query': {
                    'id': 'test-callback', 'from': {'id': 42}, 'message': {'chat': chat}, 'data': button['callback_data'],
                }}
                handle_update(telegram, path, update, passphrase, {}, wake)
                self.assertEqual(telegram.call.call_args.args[0], 'answerCallbackQuery')
                return telegram.send.call_args.args[1]

            self.assertIn('Answer one question at a time', message(f'/start {passphrase}').text)
            platform = message('/watch')
            self.assertIn('Which platform', platform.text)
            self.assertIn('Which city', press(platform, 'District').text)
            movie_prompt = message('Hyderabad')
            self.assertIn('Which movie', movie_prompt.text)
            self.assertEqual(message('/watch'), movie_prompt)
            self.assertIn('Which city', press(movie_prompt, 'Back').text)
            self.assertIn('Which movie', message('Hyderabad').text)
            replies = telegram.send.call_count
            message('Hyderabad', repeat=True)
            press(platform, 'BookMyShow')
            self.assertEqual(telegram.send.call_count, replies)
            self.assertIn('has expired', telegram.call.call_args.args[1]['text'])
            self.assertIn('Which theatre', message('Example').text)
            self.assertIn('Which date', message('Example Cinema').text)
            self.assertIn('Enter a valid show date', message('2099-02-31').text)
            self.assertIn('Help me find the listing', message('2099-01-01').text)
            self.assertIn('city you chose', message(DISTRICT_URL.replace('hyderabad', 'mumbai')).text)
            showtime = message(DISTRICT_URL)
            self.assertIn('Which showtime', showtime.text)
            labels = [button['text'] for row in showtime.keyboard for button in row]
            self.assertEqual(labels[:2], ['08:00', '19:35'])
            self.assertIn('Which seat row', press(showtime, 'Any showtime').text)
            self.assertIn('How many seats', message('j').text)
            self.assertIn('from 1 to 10', message('0').text)
            review = message('2')
            self.assertIn('Review your watch', review.text)
            self.assertIn('Row J · 2 seats', review.text)
            with database(path) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM watches').fetchone()[0], 0)
            self.assertFalse(wake.is_set())

            self.assertIn('Watch #1 saved', press(review, 'Save watch').text)
            self.assertTrue(wake.is_set())
            press(review, 'Save watch')
            with database(path) as db:
                rows = db.execute('SELECT selection FROM watches').fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(json.loads(rows[0]['selection'])['url'], DISTRICT_URL)
                self.assertEqual(json.loads(rows[0]['selection'])['time'], '*')
                self.assertEqual(db.execute('SELECT count(*) FROM watch_drafts').fetchone()[0], 0)

    def test_time_picker_accepts_published_and_custom_times_without_typing(self):
        for mode, expected in (('published', '19:35'), ('custom', '19:37')):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder, \
                    patch.object(runtime, 'lookup_showtimes', return_value=ShowtimeOptions(('19:35',) if mode == 'published' else ())) as lookup:
                path = Path(folder) / 'test.db'
                initialize(path)
                wake, telegram = threading.Event(), Mock()
                passphrase = 'test-passphrase-1234'
                chat = {'id': 42, 'type': 'private'}
                for text in (f'/start {passphrase}', '/watch', 'District', 'Hyderabad', 'Example', 'Example Cinema', '2099-01-01'):
                    handle_command(path, 42, text, passphrase, {}, wake)
                handle_update(telegram, path, {'message': {'chat': chat, 'text': DISTRICT_URL}}, passphrase, {}, wake)
                picker = telegram.send.call_args.args[1]

                def tap(view, label):
                    button = next(button for row in view.keyboard for button in row if button['text'] == label)
                    update = {'callback_query': {
                        'id': 'test-time', 'from': {'id': 42}, 'message': {'chat': chat, 'message_id': 50},
                        'data': button['callback_data'],
                    }}
                    handle_update(telegram, path, update, passphrase, {}, wake)
                    return telegram.edit.call_args.args[2]

                self.assertIn('Any showtime', [button['text'] for row in picker.keyboard for button in row])
                if mode == 'published':
                    next_question = tap(picker, '19:35')
                else:
                    self.assertIn('No showtimes found', picker.text)
                    hours = tap(picker, 'Pick a time')
                    minutes = tap(hours, '19')
                    expanded = tap(minutes, 'Show every minute')
                    next_question = tap(expanded, '37')
                self.assertIn('Which seat row', next_question.text)
                self.assertEqual(lookup.call_count, 1)
                with database(path) as db:
                    draft = json.loads(db.execute('SELECT answers FROM watch_drafts').fetchone()[0])
                    self.assertEqual(draft['time'], expected)

    def test_cancel_removes_a_draft_without_saving_a_watch(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            initialize(path)
            wake = threading.Event()
            passphrase = 'test-passphrase-1234'
            for text in (f'/start {passphrase}', '/watch', 'BookMyShow', 'Example'):
                handle_command(path, 42, text, passphrase, {}, wake)
            self.assertIn('Setup cancelled', handle_command(path, 42, '/cancel', passphrase, {}, wake).text)
            with database(path) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM watch_drafts').fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT count(*) FROM watches').fetchone()[0], 0)

    def test_automatic_listing_skips_paste_and_back_returns_to_date(self):
        art = Listing('acev', 'ART CINEMAS: Vanasthalipuram',
                      'https://seats.movie/hyderabad/cinemas/art-cinemas-vanasthalipuram-acev', 'hyderabad')
        district = Listing('mv1234', 'Example', DISTRICT_URL, 'hyderabad')
        for platform, theatre, item in (('BookMyShow', 'Art Cinemas Vanasthalipuram', art),
                                         ('District', 'Example Cinema', district)):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as folder, \
                    patch.object(runtime, 'listing_directory', return_value=(item,)), patch.object(runtime, 'lookup_showtimes', return_value=ShowtimeOptions(('19:35',))):
                path = Path(folder) / 'test.db'
                initialize(path)
                wake, telegram = threading.Event(), Mock()
                password = 'test-passphrase-1234'
                chat = {'id': 42, 'type': 'private'}
                for text in (f'/start {password}', '/watch', platform, 'Hyderabad', 'Example', theatre):
                    handle_command(path, 42, text, password, {}, wake)
                handle_update(telegram, path, {'message': {'chat': chat, 'text': '2099-01-01'}}, password, {}, wake)
                prompt = telegram.send.call_args.args[1]
                self.assertIn('Which showtime', prompt.text)
                with database(path) as db:
                    answers = json.loads(db.execute('SELECT answers FROM watch_drafts').fetchone()[0])
                    self.assertEqual(answers['url'], item.url)
                    self.assertEqual(answers['theatre'], item.name if platform == 'BookMyShow' else theatre)
                back = next(button['callback_data'] for row in prompt.keyboard for button in row if button['text'] == 'Back')
                callback = {'id': 'back', 'from': {'id': 42}, 'message': {'chat': chat, 'message_id': 25}, 'data': back}
                handle_update(telegram, path, {'callback_query': callback}, password, {}, wake)
                self.assertIn('Which date', telegram.edit.call_args.args[2].text)

    def test_both_art_cinemas_show_links_work_from_the_fallback_prompt(self):
        art = Listing('acev', 'ART CINEMAS: Vanasthalipuram',
                      'https://seats.movie/hyderabad/cinemas/art-cinemas-vanasthalipuram-acev', 'hyderabad')
        links = ('https://in.bookmyshow.com/movies/hyd/seat-layout/ET00526400/ACEV/27648/20261217',
                 'https://seats.movie/hyderabad/show/ACEV/27290?date=20261217&event=ET00439706&n=2')
        for url in links:
            with self.subTest(url=url), tempfile.TemporaryDirectory() as folder, \
                    patch.object(runtime, 'listing_directory', return_value=(art,)), patch.object(runtime, 'lookup_showtimes', return_value=ShowtimeOptions()):
                path = Path(folder) / 'test.db'
                initialize(path)
                wake, telegram = threading.Event(), Mock()
                password = 'test-passphrase-1234'
                chat = {'id': 42, 'type': 'private'}
                for text in (f'/start {password}', '/watch', 'BookMyShow', 'Hyderabad', 'Example', 'ART', '2099-01-01'):
                    handle_command(path, 42, text, password, {}, wake)
                handle_update(telegram, path, {'message': {'chat': chat, 'text': url}}, password, {}, wake)
                self.assertIn('Which showtime', telegram.send.call_args.args[1].text)
                with database(path) as db:
                    answers = json.loads(db.execute('SELECT answers FROM watch_drafts').fetchone()[0])
                    self.assertEqual((answers['theatre'], answers['url']), (art.name, art.url))

    def test_bookmyshow_suggests_the_local_theatre_name_and_allows_browsing(self):
        city = 'rajahmundry'
        apsara = Listing('gatr', 'Apsara Laser R.G.B 4K Dolby Atmos: Rajahmundry',
                         f'https://seats.movie/{city}/cinemas/apsara-gatr', city)
        others = tuple(Listing(f'cin{index}', f'Cinema {index}',
                               f'https://seats.movie/{city}/cinemas/example-cin{index}', city)
                       for index in range(1, 8))
        for theatre in ('Geetha Cinemas', 'Unknown local name'):
            with self.subTest(theatre=theatre), tempfile.TemporaryDirectory() as folder, \
                    patch.object(runtime, 'listing_directory', return_value=(apsara, *others)), \
                    patch.object(runtime, 'lookup_showtimes', return_value=ShowtimeOptions(('19:35',))):
                path = Path(folder) / 'test.db'
                initialize(path)
                wake, telegram = threading.Event(), Mock()
                password = 'test-passphrase-1234'
                chat = {'id': 42, 'type': 'private'}
                for text in (f'/start {password}', '/watch', 'BookMyShow', city, 'Example', theatre):
                    handle_command(path, 42, text, password, {}, wake)
                handle_update(telegram, path, {'message': {'chat': chat, 'text': '2099-01-01'}}, password, {}, wake)
                prompt = telegram.send.call_args.args[1]

                def tap(message, label):
                    data = next(button['callback_data'] for row in message.keyboard for button in row if button['text'] == label)
                    callback = {'id': 'tap', 'from': {'id': 42}, 'message': {'chat': chat, 'message_id': 25}, 'data': data}
                    handle_update(telegram, path, {'callback_query': callback}, password, {}, wake)
                    return telegram.edit.call_args.args[2]

                with database(path) as db:
                    answers = json.loads(db.execute('SELECT answers FROM watch_drafts').fetchone()[0])
                    self.assertNotIn('url', answers)
                if theatre == 'Geetha Cinemas':
                    self.assertIn('Which theatre matches?', prompt.text)
                    showtime = tap(prompt, apsara.name)
                    expected = apsara
                else:
                    self.assertIn('Browse the theatres', prompt.text)
                    first_page = tap(prompt, 'Browse theatres')
                    self.assertIn('1–6 of 8', first_page.text)
                    next_page = tap(first_page, 'Next ›')
                    self.assertIn('7–8 of 8', next_page.text)
                    expected = others[-1]
                    showtime = tap(next_page, expected.name)
                self.assertIn('Which showtime', showtime.text)
                self.assertIn('19:35', [button['text'] for row in showtime.keyboard for button in row])
                with database(path) as db:
                    answers = json.loads(db.execute('SELECT answers FROM watch_drafts').fetchone()[0])
                    self.assertEqual((answers['theatre'], answers['url']), (expected.name, expected.url))


if __name__ == '__main__':
    unittest.main()
