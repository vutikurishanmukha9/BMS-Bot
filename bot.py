import hmac
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from http.client import HTTPException
from itertools import chain, groupby, islice
from pathlib import Path
from queue import SimpleQueue
from secrets import token_hex
from time import monotonic, sleep, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from bookmyshow import (MAPS_PER_CHECK, PublicSnapshots, bookmyshow_link_details, bookmyshow_seat_categories,
                        bookmyshow_seat_options, bookmyshow_showtime_options, check_bookmyshow)
from district_seats import DistrictSeatMaps
from listing_lookup import district_theatre_directory, listing_directory, match_listings, show_link_code, start_link_answers
from telegram_views import (
    HELP, SHOWS_PER_PAGE, ListingRequest, ShowtimeRequest, TelegramMessage, TheatreRequest, WatchPickerRequest, availability_message,
    category_choice, clear_confirmation, listing_question, manage_watch, watch_picker, watch_picker_request,
    showtime_request, theatre_picker, time_hours, time_minutes, time_picker, watch_calendar, watch_edit_prompt,
    watch_list, watch_question, watch_saved, watch_summary,
)
from ticket_sources import (
    ANY_ROW, IST, Availability, DistrictPages, NoRedirect, Selection, ShowAvailability, ShowtimeOptions, ShowtimeSlot, SourceError, check_district, check_feed, city_slug,
    district_showtime_options, district_link_details, district_movie_link, stored_availability,
    match_key,
)
from watch_setup import (
    check_watch_source, expiry, next_watch_field, parse_answer, parse_watch, time_in_future, watch_choices, watch_edit_choices,
    watch_fields,
)


ROOT = Path(__file__).resolve().parent
DISTRICT_PAGES = DistrictPages()
MAX_WATCHES = 25
BOOKING_POLL_SECONDS = 15
DISTRICT_SEAT_POLL_SECONDS = 15
PUBLIC_POLL_SECONDS = 60
KNOWN_ROW_STATES = ('available', 'unavailable')
CHAT_DELETE_WINDOW = 48 * 60 * 60
PRIVATE_DICE_MIN_AGE = 24 * 60 * 60
TELEGRAM_DELETE_BATCH = 100
SEAT_ALERT_FRESH_SECONDS = 120
WORKER_FAILURE_EXIT = 75
CHAT_WORKERS = 4


class TelegramError(Exception):
    def __init__(self, code, retry_after=0):
        super().__init__(f'Telegram request failed ({code})')
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token, history_path=None):
        self.base = f'https://api.telegram.org/bot{token}/'
        self.http = build_opener(NoRedirect())
        self.history_path = history_path

    def call(self, method, payload, timeout=12):
        request = Request(self.base + method, json.dumps(payload).encode(), {'Content-Type': 'application/json'})
        try:
            with self.http.open(request, timeout=timeout) as response:
                result = json.load(response)
        except HTTPError as error:
            try:
                retry_after = json.load(error).get('parameters', {}).get('retry_after', 0)
            except (ValueError, OSError, HTTPException):
                retry_after = 0
            raise TelegramError(error.code, retry_after) from None
        except (URLError, OSError, HTTPException, ValueError):
            raise TelegramError('connection') from None
        if not result.get('ok'):
            raise TelegramError(result.get('error_code', 'response'))
        return result['result']

    def message_payload(self, chat, message):
        payload = {'chat_id': chat, 'link_preview_options': {'is_disabled': True}}
        if isinstance(message, TelegramMessage):
            payload.update(text=message.text, parse_mode='HTML')
            if message.keyboard:
                payload['reply_markup'] = {'inline_keyboard': message.keyboard}
        else:
            payload['text'] = message
        return payload

    def send(self, chat, message):
        sent = self.call('sendMessage', self.message_payload(chat, message))
        if self.history_path is not None and isinstance(sent, dict):
            try:
                remember_chat_message(self.history_path, chat, sent)
            except sqlite3.Error:
                logging.exception('Could not record a sent Telegram message')

    def edit(self, chat, message_id, message):
        payload = self.message_payload(chat, message)
        payload['message_id'] = message_id
        payload.setdefault('reply_markup', {'inline_keyboard': []})
        edited = self.call('editMessageText', payload)
        if self.history_path is not None and isinstance(edited, dict):
            remember_chat_message(self.history_path, chat, edited)


@contextmanager
def database(path):
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA foreign_keys = ON')
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with database(path) as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS watches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat INTEGER NOT NULL,
                watch_number INTEGER NOT NULL CHECK (watch_number > 0),
                selection TEXT NOT NULL,
                latest TEXT,
                checked_at TEXT,
                booking_alert INTEGER NOT NULL DEFAULT 0,
                row_alert INTEGER NOT NULL DEFAULT 0,
                last_known_row TEXT,
                known_shows TEXT NOT NULL DEFAULT '{}',
                source_identity TEXT NOT NULL DEFAULT '{}',
                session_bookings TEXT NOT NULL DEFAULT '{}',
                nearby_history TEXT NOT NULL DEFAULT '{}',
                paused INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 0,
                UNIQUE (chat, selection)
            );
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                watch INTEGER NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
                message TEXT NOT NULL,
                keyboard TEXT,
                kind TEXT,
                details TEXT,
                created_at REAL,
                expires_at REAL,
                attempts INTEGER NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0,
                refresh_needed INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS owner (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                chat INTEGER NOT NULL,
                last_stop_message_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS bot_users (
                chat INTEGER PRIMARY KEY,
                last_stop_message_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS watch_drafts (
                chat INTEGER PRIMARY KEY,
                nonce TEXT NOT NULL,
                answers TEXT NOT NULL,
                last_message_id INTEGER,
                editing_watch INTEGER,
                edit_field TEXT
            );
            CREATE TABLE IF NOT EXISTS chat_messages (
                chat INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                sent_at INTEGER NOT NULL,
                is_dice INTEGER NOT NULL,
                PRIMARY KEY (chat, message_id)
            );
            CREATE TABLE IF NOT EXISTS chat_clear_requests (
                chat INTEGER PRIMARY KEY,
                nonce TEXT NOT NULL,
                anchor_id INTEGER,
                anchor_date INTEGER
            );
            CREATE TABLE IF NOT EXISTS bot_runtime (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                delivery_paused_until REAL NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO bot_runtime (singleton) VALUES (1);
        ''')
        db.execute('BEGIN IMMEDIATE')
        alert_columns = {column['name'] for column in db.execute('PRAGMA table_info(alerts)')}
        for column, definition in (
            ('keyboard', 'TEXT'), ('kind', 'TEXT'), ('details', 'TEXT'), ('created_at', 'REAL'),
            ('expires_at', 'REAL'), ('attempts', 'INTEGER NOT NULL DEFAULT 0'),
            ('retry_at', 'REAL NOT NULL DEFAULT 0'), ('refresh_needed', 'INTEGER NOT NULL DEFAULT 0'),
        ):
            if column not in alert_columns:
                db.execute(f'ALTER TABLE alerts ADD COLUMN {column} {definition}')
        db.execute('CREATE INDEX IF NOT EXISTS alerts_retry ON alerts (retry_at)')
        clear_columns = {column['name'] for column in db.execute('PRAGMA table_info(chat_clear_requests)')}
        if 'anchor_id' not in clear_columns:
            db.execute('ALTER TABLE chat_clear_requests ADD COLUMN anchor_id INTEGER')
        if 'anchor_date' not in clear_columns:
            db.execute('ALTER TABLE chat_clear_requests ADD COLUMN anchor_date INTEGER')
        owner_columns = {column['name'] for column in db.execute('PRAGMA table_info(owner)')}
        if 'last_stop_message_id' not in owner_columns:
            db.execute('ALTER TABLE owner ADD COLUMN last_stop_message_id INTEGER')
        db.execute('INSERT OR IGNORE INTO bot_users SELECT chat, last_stop_message_id FROM owner')
        draft_columns = {column['name'] for column in db.execute('PRAGMA table_info(watch_drafts)')}
        if 'editing_watch' not in draft_columns:
            db.execute('ALTER TABLE watch_drafts ADD COLUMN editing_watch INTEGER')
        if 'edit_field' not in draft_columns:
            db.execute('ALTER TABLE watch_drafts ADD COLUMN edit_field TEXT')
        watch_columns = {column['name'] for column in db.execute('PRAGMA table_info(watches)')}
        if 'paused' not in watch_columns:
            db.execute('ALTER TABLE watches ADD COLUMN paused INTEGER NOT NULL DEFAULT 0')
        if 'revision' not in watch_columns:
            db.execute('ALTER TABLE watches ADD COLUMN revision INTEGER NOT NULL DEFAULT 0')
        if 'known_shows' not in watch_columns:
            db.execute("ALTER TABLE watches ADD COLUMN known_shows TEXT NOT NULL DEFAULT '{}'")
        if 'source_identity' not in watch_columns:
            db.execute("ALTER TABLE watches ADD COLUMN source_identity TEXT NOT NULL DEFAULT '{}'")
        if 'session_bookings' not in watch_columns:
            db.execute("ALTER TABLE watches ADD COLUMN session_bookings TEXT NOT NULL DEFAULT '{}'")
        if 'nearby_history' not in watch_columns:
            db.execute("ALTER TABLE watches ADD COLUMN nearby_history TEXT NOT NULL DEFAULT '{}'")
        if 'watch_number' not in watch_columns:
            db.execute('ALTER TABLE watches ADD COLUMN watch_number INTEGER CHECK (watch_number > 0)')
            existing = db.execute('SELECT id, chat FROM watches ORDER BY chat, id').fetchall()
            for _, watches in groupby(existing, key=lambda watch: watch['chat']):
                for number, watch in enumerate(watches, 1):
                    watch_id = watch['id']
                    db.execute('UPDATE watches SET watch_number = ? WHERE id = ?', (number, watch_id))
                    if number != watch_id:
                        db.execute('''UPDATE alerts SET message = replace(replace(message, ?, ?), ?, ?)
                                      WHERE watch = ?''',
                                   (f' · #{watch_id}\n\n', f' · #{number}\n\n',
                                    f'\n\n#{watch_id} · ', f'\n\n#{number} · ', watch_id))
        db.execute('CREATE UNIQUE INDEX IF NOT EXISTS watches_chat_number ON watches (chat, watch_number)')
        if 'last_known_row' not in watch_columns:
            db.execute('ALTER TABLE watches ADD COLUMN last_known_row TEXT')
            for saved in db.execute('SELECT id, latest FROM watches WHERE latest IS NOT NULL').fetchall():
                try:
                    row = json.loads(saved['latest']).get('row')
                except (ValueError, AttributeError):
                    continue
                if row in KNOWN_ROW_STATES:
                    db.execute('UPDATE watches SET last_known_row = ? WHERE id = ?', (row, saved['id']))


def chat_message_record(message, cutoff):
    message_id, sent_at = message.get('message_id'), message.get('date')
    if type(message_id) is not int or type(sent_at) is not int or message_id <= 0 or sent_at <= cutoff:
        return None
    return message_id, sent_at, int('dice' in message)


def registered_chat(db, chat):
    return db.execute('SELECT 1 FROM bot_users WHERE chat = ?', (chat,)).fetchone() is not None


def remember_chat_message(path, chat, message):
    cutoff = int(time()) - CHAT_DELETE_WINDOW
    record = chat_message_record(message, cutoff)
    if record is None:
        return
    with database(path) as db:
        if not registered_chat(db, chat):
            return
        db.execute('DELETE FROM chat_messages WHERE sent_at <= ?', (cutoff,))
        db.execute('INSERT OR IGNORE INTO chat_messages VALUES (?, ?, ?, ?)', (chat, *record))


def claim_chat_clear(path, chat, data, confirmation):
    match = re.fullmatch(r'clear:([a-f0-9]{16}):(confirm|cancel)', data)
    if not match:
        return '', []
    with database(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if not registered_chat(db, chat):
            return '', []
        request = db.execute('SELECT anchor_id, anchor_date FROM chat_clear_requests WHERE chat = ? AND nonce = ?',
                             (chat, match[1])).fetchone()
        if request is None:
            return 'expired', []
        db.execute('DELETE FROM chat_clear_requests WHERE chat = ?', (chat,))
        if match[2] == 'cancel':
            return 'cancel', []
        now = int(time())
        cutoff = now - CHAT_DELETE_WINDOW
        anchor = request['anchor_id']
        if anchor is not None and request['anchor_date'] <= cutoff:
            return 'expired', []
        prompt = chat_message_record(confirmation, cutoff)
        if prompt is None:
            return 'expired', []
        end = prompt[0]
        start = anchor if anchor is not None else max(1, end - TELEGRAM_DELETE_BATCH + 1)
        rows = db.execute('''SELECT message_id, sent_at, is_dice FROM chat_messages
                             WHERE chat = ? AND message_id BETWEEN ? AND ? ORDER BY message_id''',
                          (chat, anchor or 1, end)).fetchall()
        tracked = []
        excluded = set()
        for row in rows:
            if row['sent_at'] <= cutoff or (row['is_dice'] and row['sent_at'] > now - PRIVATE_DICE_MIN_AGE):
                excluded.add(row['message_id'])
            elif row['message_id'] < start:
                tracked.append(row['message_id'])
        # Telegram validates each candidate against this chat and skips IDs it cannot find there.
        recent = (message_id for message_id in range(start, end + 1) if message_id not in excluded)
        return 'confirm', chain(tracked, recent)


def delete_message_batch(telegram, path, chat, message_ids):
    try:
        telegram.call('deleteMessages', {'chat_id': chat, 'message_ids': message_ids})
    except TelegramError as error:
        if error.code != 400:
            raise
        if len(message_ids) == 1:
            return False
        midpoint = len(message_ids) // 2
        left = delete_message_batch(telegram, path, chat, message_ids[:midpoint])
        right = delete_message_batch(telegram, path, chat, message_ids[midpoint:])
        return left and right
    with database(path) as db:
        db.executemany('DELETE FROM chat_messages WHERE chat = ? AND message_id = ?',
                       ((chat, message_id) for message_id in message_ids))
    return True


def clear_chat_messages(telegram, path, chat, message_ids):
    complete = True
    remaining = iter(message_ids)
    while batch := list(islice(remaining, TELEGRAM_DELETE_BATCH)):
        try:
            if not delete_message_batch(telegram, path, chat, batch):
                complete = False
        except TelegramError as error:
            logging.warning('Chat clear interrupted: %s', error)
            complete = False
            break
    if not complete:
        telegram.send(chat, 'Some messages could not be deleted. You can try /clear again or use Telegram’s Clear History option.')


def alert_target(selection, result, now):
    return ShowAvailability('', result.show or (selection.time if selection.time != '*' else ''),
                            result.booking, result.row, result.seats, result.url, result.note, result.language,
                            result.format, now.isoformat(), alternatives=result.alternatives,
                            alternatives_checked=result.alternatives_checked, seat_category=result.seat_category,
                            screen=result.screen)


def alert_expiry(selection, clock):
    if clock:
        return datetime.fromisoformat(f'{selection.date}T{clock}').replace(tzinfo=IST).timestamp()
    return datetime.fromisoformat(selection.date).replace(tzinfo=IST).timestamp() + 86400


def render_alert(kind, number, selection, details, checked):
    first, *other = details.shows
    scope = '' if selection.any_row else ' in your row'
    heading = {
        'booking': '🎟 <b>Tickets available to book</b>',
        'seats': f'💺 <b>Seats available{scope}</b>',
        'restock': f'💺 <b>Seats available again{scope}</b>',
        'nearby': '💺 <b>Seats available in nearby rows</b>',
    }[kind]
    note = first.note
    if other:
        slots = [' · '.join(value for value in (f'{show.show} IST', show.language[:40], show.format[:40], show.screen[:40])
                            if value) for show in other[:7]]
        if len(other) > len(slots):
            slots.append(f'and {len(other) - len(slots)} more')
        note = '\n'.join(filter(None, (note, 'Also available: ' + ', '.join(slots))))
    result = Availability(first.booking, first.row, first.show, first.seats, first.url, note,
                          first.language, first.format, source=details.source, seat_category=first.seat_category,
                          alternatives=first.alternatives if kind != 'booking' else (), screen=first.screen)
    return availability_message(f'{heading} · #{number}', selection, result, checked, show_booking=False)


def save_result(path, watch_id, selection, result, now, revision=None):
    with database(path) as db:
        # Take the write lock before reading the alert flags and queuing a message.
        db.execute('BEGIN IMMEDIATE')
        watch = db.execute('SELECT * FROM watches WHERE id = ?', (watch_id,)).fetchone()
        if watch is None or watch['paused'] or (revision is not None and watch['revision'] != revision):
            return
        if watch['checked_at'] and now < datetime.fromisoformat(watch['checked_at']):
            return
        previous = stored_availability(watch['latest']) if watch['latest'] else None
        bookings = json.loads(watch['session_bookings'])
        legacy_booking = not bookings and bool(watch['booking_alert'])
        if legacy_booking and previous:
            bookings = {show.key: show.booking for show in previous.shows if show.booking in ('open', 'sold_out')}
        new_bookings = []
        if result.booking != 'unknown':
            for show in result.shows:
                if show.booking not in ('open', 'sold_out'):
                    continue
                if show.booking == 'open' and bookings.get(show.key) != 'open' and (not legacy_booking or previous and previous.shows):
                    new_bookings.append(show)
                bookings[show.key] = show.booking
        booking_alert = result.booking == 'open' and (not watch['booking_alert'] or bool(new_bookings))
        row_restocked = (result.row == 'available' and watch['row_alert']
                         and watch['last_known_row'] == 'unavailable')
        row_alert = result.row == 'available' and (not watch['row_alert'] or row_restocked)
        last_known_row = result.row if result.row in KNOWN_ROW_STATES else watch['last_known_row']
        known_shows = json.loads(watch['known_shows'])
        legacy_seats = watch['row_alert'] and not known_shows and previous and not previous.shows
        nearby_history = json.loads(watch['nearby_history'])
        nearby_alerts = []
        first_seats = []
        restocked_shows = []
        if result.booking != 'unknown':
            for show in result.shows:
                if show.row not in KNOWN_ROW_STATES or not show.checked_at:
                    continue
                last_row, last_checked, was_available = known_shows.get(show.key, (None, '', False))
                if last_checked and datetime.fromisoformat(show.checked_at) <= datetime.fromisoformat(last_checked):
                    continue
                if show.booking == 'open' and show.row == 'available':
                    if was_available and last_row == 'unavailable':
                        restocked_shows.append(show)
                    elif not was_available and not (legacy_seats and previous.show == show.show and not row_restocked):
                        first_seats.append(show)
                known_shows[show.key] = (show.row, show.checked_at, was_available or show.row == 'available')
            candidates = [(show.key, show) for show in result.shows if show.alternatives or show.alternatives_checked]
            if not result.shows and (result.alternatives or result.alternatives_checked):
                candidates.append(('selection', alert_target(selection, result, now)))
            for key, show in candidates:
                available = bool(show.alternatives)
                if available and not nearby_history.get(key):
                    nearby_alerts.append(show)
                if available or show.alternatives_checked:
                    nearby_history[key] = available
        identity = json.loads(watch['source_identity'])
        if result.movie_ids:
            identity['movie_ids'] = result.movie_ids
        if result.cinema_id:
            identity['cinema_id'] = result.cinema_id
        if selection.session_id and selection.time == '*' and len(result.shows) == 1 and result.booking != 'unknown':
            identity['time'] = result.shows[0].show
        if result.booking != 'unknown':
            found = bool(result.shows or result.show)
            verified_at = now.isoformat() if found or result.booking in ('open', 'sold_out', 'waiting') else ''
            result = replace(result, found=found, verified_at=verified_at or (previous.verified_at if previous else ''))
        elif previous:
            known_booking = previous.booking if previous.booking in ('open', 'sold_out', 'waiting') else previous.previous_booking
            result = replace(result, shows=result.shows or previous.shows, verified_at=previous.verified_at,
                             previous_booking=known_booking, booking_opens_at=previous.booking_opens_at)
        db.execute('''UPDATE watches SET latest = ?, checked_at = ?, booking_alert = ?, row_alert = ?,
                      last_known_row = ?, known_shows = ?, source_identity = ?, session_bookings = ?, nearby_history = ?
                      WHERE id = ?''', (
            json.dumps(asdict(result)), now.isoformat(), watch['booking_alert'] or booking_alert,
            watch['row_alert'] or row_alert, last_known_row, json.dumps(known_shows), json.dumps(identity),
            json.dumps(bookings), json.dumps(nearby_history), watch_id,
        ))
        notifications = []
        seats = []
        if selection.alert_mode != 'booking':
            seats = first_seats + restocked_shows
            if row_alert and not seats and not result.shows:
                seats = [alert_target(selection, result, now)]
            if seats:
                kind = 'restock' if not first_seats and (restocked_shows or row_restocked) else 'seats'
                notifications.append((kind, seats))
        if booking_alert and selection.alert_mode != 'seats':
            seat_keys = {show.key for show in seats}
            bookings_only = [show for show in new_bookings if show.key not in seat_keys]
            if bookings_only or (not new_bookings and not seats):
                notifications.append(('booking', bookings_only or [alert_target(selection, result, now)]))
        if nearby_alerts and selection.alert_mode != 'booking':
            notifications.append(('nearby', nearby_alerts))
        queued = False
        for kind, targets in notifications:
            shows = tuple(show for show in targets if alert_expiry(selection, show.show) > now.timestamp())
            if not shows:
                continue
            details = Availability('open', shows=shows, source=result.source)
            message = render_alert(kind, watch['watch_number'], selection, details, now)
            db.execute('''INSERT INTO alerts (watch, message, keyboard, kind, details, created_at, expires_at)
                          VALUES (?, ?, ?, ?, ?, ?, ?)''',
                       (watch_id, message.text, json.dumps(message.keyboard), kind, json.dumps(asdict(details)), now.timestamp(),
                        max(alert_expiry(selection, show.show) for show in shows)))
            queued = True
        return queued


def watch_deadline(selection, now, result=None):
    day = datetime.fromisoformat(selection.date).replace(tzinfo=IST)
    clocks = [selection.time] if selection.time != '*' else [show.show for show in result.shows] if result else []
    upcoming = [datetime.fromisoformat(f'{selection.date}T{clock}').replace(tzinfo=IST) for clock in clocks
                if time_in_future(selection.date, clock, now)]
    deadline = min(upcoming) if upcoming else max(now, day)
    if result and result.booking_opens_at:
        deadline = min(deadline, max(now, datetime.fromisoformat(result.booking_opens_at)))
    return deadline


def awaiting_booking(selection, result):
    return (selection.alert_mode != 'seats' and
            (result is None or result.booking in ('waiting', 'unconfirmed', 'unknown')))


class Monitor:
    def __init__(self, path, telegram, feeds, interval, wake, shutdown, *, booking_interval=BOOKING_POLL_SECONDS,
                 district_seat_interval=DISTRICT_SEAT_POLL_SECONDS, district_seat_maps=None):
        self.path = path
        self.telegram = telegram
        self.feeds = feeds
        self.interval = interval
        self.booking_interval = booking_interval
        self.district_seat_interval = district_seat_interval
        self.district_seat_maps = district_seat_maps
        self.wake = wake
        self.shutdown = shutdown
        self.next_check = {}
        self.last_check_started = {}
        self.cooldown = {}
        self.layout_offset = {}
        self.resolved_listings = {}
        self.public_snapshots = PublicSnapshots()
        self.alert_ready = threading.Event()
        self.last_monitor_cycle = None
        self.last_delivery_cycle = None

    def record(self, key, selection, result, source_label, now):
        if expiry(selection, now):
            return
        if selection.source_link and (not result.url or selection.session_id and result.booking in ('unconfirmed', 'unknown')):
            result = replace(result, url=selection.source_link)
        watch_id, revision = key
        if save_result(self.path, watch_id, selection, replace(result, source=result.source or source_label), now, revision):
            self.alert_ready.set()

    def check(self, watch_id, selection, revision=0, latest=None, *, batch=None, defer_seats=False):
        now = datetime.now(IST)
        if expiry(selection, now):
            return
        feed = self.feeds.get(selection.platform)
        source = self.source_key(selection)
        source_label = 'Configured availability feed' if feed else ('seats.movie (BookMyShow)' if source == 'bms' else 'District public listing')
        key = (watch_id, revision)
        started = monotonic()
        due = max(self.next_check.get(key, 0), self.cooldown.get(source, 0))
        if started < due:
            return
        previous = stored_availability(latest) if latest else None
        waiting = awaiting_booking(selection, previous)
        public_seat_maps = selection.alert_mode != 'booking' and (
            source == 'bms' or (source == 'district' and self.district_seat_maps is not None))
        listing_only = defer_seats and waiting and public_seat_maps
        self.last_check_started[key] = started

        def record_opening(result):
            self.record(key, selection, result, source_label, datetime.now(IST))

        try:
            if feed:
                result = batch.get(selection) if batch is not None else None
                if result is None:
                    result = check_feed(selection, *feed, now)
                    if batch is not None:
                        batch[selection] = result
            else:
                result = self.check_public(selection, key, now, previous, include_seats=public_seat_maps and not listing_only,
                                           on_opening=record_opening if waiting else None)
        except SourceError as error:
            result = Availability('unknown', url=selection.source_link or selection.url, note=str(error))
            if error.retry_after:
                self.cooldown[source] = monotonic() + error.retry_after
        completed = datetime.now(IST)
        self.record(key, selection, result, source_label, completed)
        if listing_only and result.booking == 'open':
            return True
        delay = self.poll_delay(selection, completed, result)
        self.next_check[key] = started + delay
        return False

    def source_key(self, selection):
        platform = selection.platform
        return f'{platform}-feed' if platform in self.feeds else platform

    def poll_delay(self, selection, now, result):
        public = selection.platform not in self.feeds
        if awaiting_booking(selection, result):
            return max(self.booking_interval, PUBLIC_POLL_SECONDS) if public else self.booking_interval
        if selection.platform == 'district' and selection.alert_mode != 'booking':
            if not public:
                return self.district_seat_interval
            if self.district_seat_maps is not None:
                return max(self.district_seat_interval, PUBLIC_POLL_SECONDS)
        minimum = max(self.interval, PUBLIC_POLL_SECONDS) if public else self.interval
        if (public and selection.platform == 'bms' and selection.alert_mode != 'booking' and result is not None
                and result.booking in ('open', 'sold_out') and result.row != 'available'):
            return minimum
        hours = (watch_deadline(selection, now, result) - now).total_seconds() / 3600
        factor = 1 if hours <= 2 else 2 if hours <= 24 else 5 if hours <= 72 else 15
        return max(minimum, min(900, minimum * factor))

    def check_public(self, selection, key, now, previous, *, include_seats, on_opening):
        if not selection.url:
            resolved = self.resolved_listings.get(key)
            if resolved is None:
                platform = selection.platform
                field = 'theatre' if platform == 'bms' else 'movie'
                candidates = listing_directory(platform, city_slug(platform, selection.listing_city),
                                               int(monotonic()) // PUBLIC_POLL_SECONDS)
                code = selection.cinema_id.lower() if platform == 'bms' else next(iter(selection.movie_ids), '')
                if code:
                    listing = next((item for item in candidates if item.code == code), None)
                else:
                    listing, _ = match_listings(candidates, getattr(selection, field), platform=platform)
                if listing is None:
                    return Availability('unconfirmed', note='No unique public listing matches this watch yet.')
                resolved = replace(selection, url=listing.url, **{field: listing.name})
                self.resolved_listings[key] = resolved
            selection = resolved
        if selection.platform == 'district':
            result = check_district(selection, now, cache=DISTRICT_PAGES, on_opening=on_opening)
            if include_seats and self.district_seat_maps is not None and result.booking == 'open':
                offset = self.layout_offset.get(key, 0)
                result = self.district_seat_maps.check(selection, result, previous.shows if previous else (), offset,
                                                       self.poll_delay(selection, now, result))
                self.layout_offset[key] = offset + MAPS_PER_CHECK
            return result

        offset = self.layout_offset.get(key, 0)
        result, retry_after = check_bookmyshow(selection, now, offset, previous=previous.shows if previous else (),
                                              poll_seconds=self.poll_delay(selection, now, previous), cache=self.public_snapshots,
                                              include_seats=include_seats)
        if include_seats and result.booking == 'open':
            self.layout_offset[key] = offset + MAPS_PER_CHECK
        if retry_after:
            self.cooldown[selection.platform] = monotonic() + retry_after
        return result

    def due_groups(self, watches, now):
        pending = {}
        tick = monotonic()
        for watch in watches:
            key = (watch['id'], watch['revision'])
            selection = Selection(**(json.loads(watch['selection']) | json.loads(watch['source_identity'])))
            source = self.source_key(selection)
            if expiry(selection, now) or tick < max(self.next_check.get(key, 0), self.cooldown.get(source, 0)):
                continue
            resolved = self.resolved_listings.get(key, selection)
            path = urlsplit(resolved.url).path.rstrip('/') if resolved.url else city_slug(selection.platform, selection.listing_city)
            latest = stored_availability(watch['latest']) if watch['latest'] else None
            page = (source, selection.date, path) if selection.platform not in self.feeds else (source, selection)
            group = (not awaiting_booking(selection, latest), page)
            deadline = watch_deadline(selection, now, latest)
            pending.setdefault(group, []).append((deadline, key, selection, watch['latest']))
        for _, group in sorted(pending.items(), key=lambda entry: (entry[0][0], min(item[0] for item in entry[1]))):
            yield sorted(group, key=lambda item: item[:2])

    def deliver(self):
        now = datetime.now(IST)
        tick = now.timestamp()
        with database(self.path) as db:
            db.execute('DELETE FROM alerts WHERE expires_at <= ?', (tick,))
            paused_until = db.execute('SELECT delivery_paused_until FROM bot_runtime WHERE singleton = 1').fetchone()[0]
            if paused_until > tick:
                return paused_until - tick
            pending = db.execute('''SELECT alerts.id FROM alerts JOIN watches ON watches.id = alerts.watch
                                    WHERE watches.paused = 0 AND retry_at <= ? ORDER BY alerts.id''', (tick,)).fetchall()
        for pending_alert in pending:
            if self.shutdown.is_set():
                return
            with database(self.path) as db:
                alert = db.execute('''SELECT alerts.*, watches.chat, watches.watch_number, watches.selection,
                                             watches.source_identity, watches.latest
                                      FROM alerts JOIN watches ON watches.id = alerts.watch
                                      WHERE alerts.id = ? AND watches.paused = 0''', (pending_alert['id'],)).fetchone()
            if alert is None:
                continue
            selection = Selection(**(json.loads(alert['selection']) | json.loads(alert['source_identity'])))
            now = datetime.now(IST)
            message, remaining = self.delivery_message(alert, selection, now)
            if message:
                try:
                    self.telegram.send(alert['chat'], message)
                except TelegramError as error:
                    logging.warning('Alert #%s delivery failed: %s', alert['id'], error)
                    if error.code not in (400, 403):
                        attempts = alert['attempts'] + 1
                        delay = max(min(300, 10 * 2 ** min(attempts - 1, 5)), error.retry_after)
                        retry_at = datetime.now(IST).timestamp() + delay
                        with database(self.path) as db:
                            db.execute('UPDATE alerts SET attempts = ?, retry_at = ? WHERE id = ?',
                                       (attempts, retry_at, alert['id']))
                            if error.code == 429:
                                db.execute('UPDATE bot_runtime SET delivery_paused_until = ? WHERE singleton = 1',
                                           (retry_at,))
                        if error.code == 429:
                            return delay
                        continue
                    remaining = None
            with database(self.path) as db:
                if remaining:
                    kind, details = remaining
                    db.execute('''UPDATE alerts SET kind = ?, details = ?, expires_at = ?, retry_at = ?, attempts = 0,
                                  refresh_needed = 1 WHERE id = ?''',
                               (kind, json.dumps(asdict(details)), max(alert_expiry(selection, show.show) for show in details.shows),
                                now.timestamp() + 10, alert['id']))
                else:
                    db.execute('DELETE FROM alerts WHERE id = ?', (alert['id'],))
            if remaining and not alert['refresh_needed']:
                self.wake.set()
        with database(self.path) as db:
            next_retry = db.execute('''SELECT min(retry_at) FROM alerts JOIN watches ON watches.id = alerts.watch
                                       WHERE watches.paused = 0''').fetchone()[0]
        return max(0, next_retry - datetime.now(IST).timestamp()) if next_retry is not None else None

    def delivery_message(self, alert, selection, now):
        if expiry(selection, now):
            return None, None
        tick = now.timestamp()
        kind = alert['kind']
        created_at = alert['created_at'] or 0
        if alert['details']:
            details = stored_availability(alert['details'])
        else:
            # Older alerts only stored rendered text. Recover an identifiable seat alert for rechecking.
            match = re.search(r'(?m)^📅 [^\n]+ · ((?:[01][0-9]|2[0-3]):[0-5][0-9]) IST$', alert['message'])
            clock = match[1] if match else selection.time if selection.time != '*' else ''
            if alert_expiry(selection, clock) <= tick:
                return None, None
            heading = alert['message'].partition('\n')[0]
            kind = next((name for label, name in (('Seats available in nearby rows', 'nearby'),
                                                 ('Seats available again', 'restock'), ('Seats available', 'seats'))
                         if label in heading), None)
            keyboard = json.loads(alert['keyboard']) if alert['keyboard'] is not None else None
            if not kind or not clock:
                return TelegramMessage(alert['message'], keyboard) if keyboard is not None else alert['message'], None
            url = next((button['url'] for row in keyboard or () for button in row if 'url' in button), '')
            details = Availability('open', shows=(ShowAvailability('', clock, 'open', url=url),))
        targets = [show for show in details.shows if alert_expiry(selection, show.show) > tick]
        ready, waiting = [], []
        latest = stored_availability(alert['latest']) if alert['latest'] else None
        if latest and latest.booking != 'unknown':
            current = {(show.key, show.show): show for show in latest.shows}
            if not latest.shows:
                show = replace(alert_target(selection, latest, now), checked_at=latest.verified_at)
                current[('', show.show)] = show
        else:
            current = {}
        cutoff = tick - SEAT_ALERT_FRESH_SECONDS
        for target in targets:
            if kind == 'booking' or (not alert['refresh_needed'] and created_at >= cutoff):
                ready.append(target)
                continue
            show = current.get((target.key, target.show))
            if not show and not target.key:
                same_time = [show for show in current.values() if show.show == target.show]
                matches = [show for show in same_time if target.url and target.url == show.url] or same_time
                if len(matches) == 1:
                    show = matches[0]
            if not show or not show.checked_at or datetime.fromisoformat(show.checked_at).timestamp() < cutoff:
                waiting.append(target)
            elif show.booking == 'open':
                if kind == 'nearby':
                    available, verified = bool(show.alternatives), show.alternatives_checked
                else:
                    available, verified = show.row == 'available', show.row in KNOWN_ROW_STATES
                if available:
                    ready.append(show)
                elif not verified:
                    waiting.append(target)
            elif show.booking != 'sold_out':
                waiting.append(target)
        remaining = (kind, replace(details, shows=tuple(waiting))) if waiting else None
        if not ready:
            return None, remaining
        if kind != 'booking' and (alert['refresh_needed'] or created_at < cutoff):
            checked = min(datetime.fromisoformat(show.checked_at) for show in ready)
        else:
            checked = datetime.fromtimestamp(created_at, IST)
        message = render_alert(kind, alert['watch_number'], selection, replace(details, shows=tuple(ready)), checked)
        return message, remaining

    def run_delivery(self):
        while True:
            self.alert_ready.clear()
            if self.shutdown.is_set():
                return
            try:
                retry = self.deliver()
                self.last_delivery_cycle = datetime.now(IST)
            except sqlite3.Error:
                logging.exception('Could not read or update queued alerts')
                retry = 2
            self.alert_ready.wait(30 if retry is None else min(retry, 30))

    def run(self):
        try:
            self.run_checks()
        finally:
            if self.district_seat_maps is not None:
                self.district_seat_maps.close()

    def run_checks(self):
        while not self.shutdown.is_set():
            self.wake.clear()
            try:
                with database(self.path) as db:
                    watches = db.execute('SELECT id, selection, revision, latest, source_identity FROM watches '
                                         'WHERE paused = 0 ORDER BY id').fetchall()
                    refresh = {row['watch'] for row in db.execute('SELECT DISTINCT watch FROM alerts WHERE refresh_needed = 1')}
                active = {(watch['id'], watch['revision']) for watch in watches}
                self.next_check = {watch_id: due for watch_id, due in self.next_check.items() if watch_id in active}
                self.last_check_started = {key: started for key, started in self.last_check_started.items() if key in active}
                self.layout_offset = {watch_id: offset for watch_id, offset in self.layout_offset.items() if watch_id in active}
                self.resolved_listings = {key: selection for key, selection in self.resolved_listings.items() if key in active}
                for watch in watches:
                    key = (watch['id'], watch['revision'])
                    if watch['id'] not in refresh or key not in self.next_check:
                        continue
                    platform = json.loads(watch['selection'])['platform']
                    interval = self.district_seat_interval if platform == 'district' else self.interval
                    if platform not in self.feeds:
                        interval = max(interval, PUBLIC_POLL_SECONDS)
                    self.next_check[key] = min(self.next_check[key], self.last_check_started[key] + interval)
                # Confirm openings for all due watches before fetching their seat maps.
                seat_checks = []
                for group in self.due_groups(watches, datetime.now(IST)):
                    batch = {}
                    for _, (watch_id, revision), selection, latest in group:
                        if self.shutdown.is_set():
                            return
                        if self.check(watch_id, selection, revision, latest, batch=batch, defer_seats=True):
                            seat_checks.append((watch_id, selection, revision, latest))
                for watch in seat_checks:
                    if self.shutdown.is_set():
                        return
                    self.check(*watch)
                self.last_monitor_cycle = datetime.now(IST)
            except sqlite3.Error:
                logging.exception('Could not read or update ticket watches')
            self.wake.wait(2)


def same_watch_request(first, second):
    common_movie = bool(set(first.movie_ids).intersection(second.movie_ids))
    common_cinema = bool(first.cinema_id and first.cinema_id == second.cinema_id)
    if first.movie_ids and second.movie_ids and not common_movie:
        return False
    if first.cinema_id and second.cinema_id and not common_cinema:
        return False
    identity = {'movie_ids': (), 'cinema_id': '', 'source_link': '', 'link_verified': False}
    if common_movie:
        identity['movie'] = ''
    if common_cinema:
        identity['theatre'] = ''
    return replace(first, **identity) == replace(second, **identity)


def save_watch(db, chat, selection, now, feeds, wake, *, finish_draft=False, editing_watch=None):
    if expiry(selection, now):
        raise ValueError('Choose a showtime that has not started yet.')
    check_watch_source(selection.platform, selection.listing_city, selection.url, feeds)
    encoded = json.dumps(asdict(selection))
    saved = db.execute('SELECT id, watch_number, selection, paused, source_identity FROM watches WHERE chat = ?', (chat,)).fetchall()
    used = [(row, Selection(**json.loads(row['selection']))) for row in saved]
    existing = next((row for row, value in used if row['id'] != editing_watch and same_watch_request(value, selection)), None)
    if existing:
        if editing_watch is not None:
            raise ValueError(f'These settings match watch #{existing["watch_number"]}.')
        if finish_draft:
            db.execute('DELETE FROM watch_drafts WHERE chat = ?', (chat,))
        return TelegramMessage(f'This watch is already saved as <b>#{existing["watch_number"]}</b>.')
    if editing_watch is None:
        if sum(not expiry(replace(other, **json.loads(row['source_identity'])), now) for row, other in used) >= MAX_WATCHES:
            raise ValueError(f'You can keep up to {MAX_WATCHES} active watches.')
        number = max((row['watch_number'] for row, _ in used), default=0) + 1
        watch_id = db.execute('INSERT INTO watches (chat, watch_number, selection) VALUES (?, ?, ?)',
                              (chat, number, encoded)).lastrowid
        paused = False
    else:
        found = next(((row, value) for row, value in used if row['id'] == editing_watch), None)
        if found is None:
            raise ValueError('This watch was removed. Send /watch to start a new one.')
        row, previous = found
        watch_id = row['id']
        number = row['watch_number']
        paused = bool(row['paused'])
        if previous != selection:
            retain_identity = (previous.platform, previous.movie, previous.listing_city, previous.theatre, previous.url) == (
                selection.platform, selection.movie, selection.listing_city, selection.theatre, selection.url)
            identity = json.loads(row['source_identity']) if retain_identity else {}
            if (previous.date, previous.time, previous.session_id) != (selection.date, selection.time, selection.session_id):
                identity.pop('time', None)
            db.execute('''UPDATE watches SET selection = ?, latest = NULL, checked_at = NULL, booking_alert = 0,
                          row_alert = 0, last_known_row = NULL, known_shows = '{}', session_bookings = '{}', nearby_history = '{}',
                          source_identity = ?, revision = revision + 1 WHERE id = ?''',
                       (encoded, json.dumps(identity), editing_watch))
            db.execute('DELETE FROM alerts WHERE watch = ?', (editing_watch,))
    if finish_draft:
        db.execute('DELETE FROM watch_drafts WHERE chat = ?', (chat,))
    db.commit()
    wake.set()
    return manage_watch(watch_saved(number, selection, updated=editing_watch is not None), watch_id, paused)


def draft_view(draft, answers, feeds, error=''):
    if draft['edit_field']:
        return watch_edit_prompt(answers, draft['nonce'], draft['edit_field'], draft['editing_watch'] is not None, error)
    return watch_question(answers, draft['nonce'], feeds, error)


def update_draft(db, chat, answers, feeds, message_id=None, *, editing_watch=None, edit_field=None):
    nonce = token_hex(8)
    db.execute('''INSERT INTO watch_drafts (chat, nonce, answers, last_message_id, editing_watch, edit_field)
                  VALUES (?, ?, ?, ?, ?, ?)
                  ON CONFLICT(chat) DO UPDATE SET nonce = excluded.nonce, answers = excluded.answers,
                  last_message_id = COALESCE(excluded.last_message_id, watch_drafts.last_message_id),
                  editing_watch = COALESCE(excluded.editing_watch, watch_drafts.editing_watch), edit_field = excluded.edit_field''',
               (chat, nonce, json.dumps(answers), message_id, editing_watch, edit_field))
    draft = db.execute('SELECT * FROM watch_drafts WHERE chat = ?', (chat,)).fetchone()
    return draft_view(draft, answers, feeds)


def cancel_draft(db, chat):
    deleted = db.execute('DELETE FROM watch_drafts WHERE chat = ?', (chat,)).rowcount
    if deleted:
        return TelegramMessage('<b>Setup cancelled</b>\n\nSend /watch to start again.')
    return 'You have no unfinished watch. Send /watch to start one.'


def draft_reply(db, chat, draft, text, feeds, wake, *, is_button=False, message_id=None, picked_cinema=None):
    last_message = draft['last_message_id']
    if message_id is not None and last_message is not None and message_id <= last_message:
        return ''
    answers = json.loads(draft['answers'])
    nonce = draft['nonce']
    editing_watch = draft['editing_watch']
    field = draft['edit_field'] or next_watch_field(answers)
    if field == 'row-picker':
        field = 'row'
    if is_button and text == 'cancel':
        return cancel_draft(db, chat)
    if is_button and text == 'preferences' and field == 'review':
        return update_draft(db, chat, answers, feeds, message_id, edit_field='options')
    if is_button and text == 'seat-category' and field == 'row':
        return update_draft(db, chat, answers, feeds, message_id, edit_field='seat_category')
    if is_button and text == 'pick-row' and field == 'row':
        return update_draft(db, chat, answers, feeds, message_id, edit_field='row-picker')
    if is_button and text == 'pick-screen' and field in ('time', 'row'):
        return update_draft(db, chat, answers, feeds, message_id, edit_field='screen')
    if field in ('options', 'seat-options'):
        choices = watch_edit_choices(field, answers, editing_watch is not None)
        if is_button and text == 'review-draft':
            return update_draft(db, chat, answers, feeds, message_id)
        if is_button and text.startswith('edit-') and text[5:] in {value for _, value in choices}:
            return update_draft(db, chat, answers, feeds, message_id, edit_field=text[5:])
        return draft_view(draft, answers, feeds, 'Choose what you want to change.')
    if is_button and text == 'back':
        if field == 'booking_region' and next_watch_field(answers) == 'url':
            return update_draft(db, chat, answers, feeds, message_id)
        if draft['edit_field'] in ('seat_category', 'screen', 'row-picker') and next_watch_field(answers) != 'review':
            return update_draft(db, chat, answers, feeds, message_id)
        if draft['edit_field'] or (editing_watch is not None and field == 'review'):
            return update_draft(db, chat, answers, feeds, message_id, edit_field='options')
        completed = [step for step in watch_fields(answers) if step in answers and step != 'url']
        if completed:
            previous = completed[-1]
            answers.pop(previous)
            if previous in ('platform', 'city', 'theatre', 'date'):
                answers.pop('url', None)
            if previous in ('platform', 'city', 'theatre') and not answers.get('session_id'):
                answers.pop('cinema_id', None)
            if previous in ('platform', 'city'):
                answers.pop('booking_region', None)
            if previous == 'platform':
                answers.clear()
            return update_draft(db, chat, answers, feeds, message_id)
        return draft_view(draft, answers, feeds)

    if field == 'url' and is_button and text == 'search-region':
        return update_draft(db, chat, answers, feeds, message_id, edit_field='booking_region')
    watch_by_name = field == 'url' and is_button and text == 'watch-by-name'
    if is_button and not watch_by_name and text not in {value for _, value in watch_choices(field, answers, feeds)}:
        return draft_view(draft, answers, feeds)
    now = datetime.now(IST)
    try:
        if field == 'review':
            if text.casefold() not in ('save', 'save watch', 'yes'):
                return draft_view(draft, answers, feeds, 'Choose Save watch to confirm or Back to make a change.')
            return save_watch(db, chat, Selection(**answers), now, feeds, wake, finish_draft=True, editing_watch=editing_watch)
        if watch_by_name or (field == 'url' and text.casefold() == 'skip' and answers['platform'] in feeds):
            text = ''
        if field == 'booking_region' and is_button and text == 'use-locality':
            value = ''
        elif picked_cinema is not None:
            value = picked_cinema.name
        else:
            value = parse_answer(field, text, answers, now.date())
        if field == 'url':
            check_watch_source(answers['platform'], answers.get('booking_region') or answers['city'], value, feeds)
        if field == 'time' and value != '*' and not time_in_future(answers['date'], value, now):
            raise ValueError('Choose a showtime that has not started yet.')
    except ValueError as error:
        if field == 'url' and show_link_code(answers['platform'], answers.get('booking_region') or answers['city'], text):
            return ListingRequest(nonce, answers, supplied=text, message_id=message_id)
        return draft_view(draft, answers, feeds, str(error))

    changed_cinema = picked_cinema is not None and picked_cinema.code.casefold() != answers.get('cinema_id', '').casefold()
    if draft['edit_field'] and (value != answers.get(field) or changed_cinema):
        if field in ('movie', 'city', 'theatre', 'booking_region', 'date', 'time'):
            for pin in ('source_link', 'session_id', 'link_verified'):
                answers.pop(pin, None)
        if field in ('movie', 'city', 'booking_region'):
            answers.pop('movie_ids', None)
        if field in ('theatre', 'city', 'booking_region'):
            answers.pop('cinema_id', None)
        if field == 'city':
            answers.pop('booking_region', None)
        if field in ('movie', 'city', 'theatre', 'booking_region'):
            answers.pop('url', None)
            answers.pop('time', None)
            answers.pop('screen', None)
        elif field == 'date':
            answers.pop('time', None)
        elif field == 'screen' and match_key(value) != match_key(answers.get('screen', '')):
            for pin in ('source_link', 'session_id', 'link_verified'):
                answers.pop(pin, None)
    if field == 'booking_region' and not value:
        answers.pop(field, None)
    else:
        answers[field] = value
    if field == 'row' and value == ANY_ROW:
        answers.pop('nearby_rows', None)
    if picked_cinema is not None:
        if answers['platform'] == 'bms':
            answers['cinema_id'] = picked_cinema.code.upper()
            answers['url'] = picked_cinema.url
        else:
            answers['cinema_id'] = picked_cinema.code
    return update_draft(db, chat, answers, feeds, message_id)


def handle_watch_callback(path, chat, data, feeds, wake):
    match = re.fullmatch(r'watch:([a-f0-9]{16}):([a-z0-9_*-]+)', data)
    if not match:
        return '', '', False
    with database(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if not registered_chat(db, chat):
            return '', '', False
        draft = db.execute('SELECT * FROM watch_drafts WHERE chat = ?', (chat,)).fetchone()
        if draft is None or draft['nonce'] != match[1]:
            return '', 'This prompt has expired. Send /watch to continue.', False
        action = match[2]
        if action == 'noop':
            return '', '', False
        answers = json.loads(draft['answers'])
        field = draft['edit_field'] or next_watch_field(answers)
        if field == 'theatre':
            request = TheatreRequest(draft['nonce'], answers)
            if action == 'theatre-manual':
                return theatre_picker(request, manual=True), '', True
            page = re.fullmatch(r'theatres-([0-9]{1,4})', action)
            choice = re.fullmatch(r'theatre-([a-z0-9]+)', action)
            if page:
                return replace(request, page=int(page[1])), '', True
            if choice:
                return replace(request, choice=choice[1]), '', True
        if field in ('seat_category', 'screen', 'row-picker'):
            picker = 'row' if field == 'row-picker' else field
            page = re.fullmatch(r'(?:options|categories)-([0-9]{1,4})', action)
            choice = re.fullmatch(r'(?:option|category)-([a-f0-9]{20})', action)
            if page:
                return watch_picker_request(answers, draft['nonce'], picker, page=int(page[1])), '', True
            if choice:
                return watch_picker_request(answers, draft['nonce'], picker, choice=choice[1]), '', True
        if field == 'url':
            if action == 'find-listing':
                return ListingRequest(draft['nonce'], answers), '', True
            if answers['platform'] == 'bms' and re.fullmatch(r'browse-[0-9]{1,4}', action):
                return ListingRequest(draft['nonce'], answers, browse_page=int(action.removeprefix('browse-'))), '', True
            if action.startswith('listing-'):
                return ListingRequest(draft['nonce'], answers, choice=action.removeprefix('listing-')), '', True
        if field == 'date' and re.fullmatch(r'month-[0-9]{4}-[0-9]{2}', action):
            try:
                month = date.fromisoformat(f'{action.removeprefix("month-")}-01')
            except ValueError:
                return '', '', False
            today = datetime.now(IST).date()
            if month < today.replace(day=1):
                return '', 'Choose this month or a future month.', False
            return watch_calendar(draft['nonce'], month, today), '', True
        if field == 'date' and re.fullmatch(r'day-[0-9]{4}-[0-9]{2}-[0-9]{2}', action):
            return draft_reply(db, chat, draft, action.removeprefix('day-'), feeds, wake), '', True
        if field == 'time':
            clock = re.fullmatch(r'time-([0-9]{2})-([0-9]{2})', action)
            if clock:
                return draft_reply(db, chat, draft, ':'.join(clock.groups()), feeds, wake), '', True
            if re.fullmatch(r'showtimes-[0-9]{1,4}', action):
                return showtime_request(answers, draft['nonce'], int(action.removeprefix('showtimes-'))), '', True
            now = datetime.now(IST)
            if action == 'hours':
                return time_hours(draft['nonce'], answers['date'], now), '', True
            hour = re.fullmatch(r'(hour|minutes)-([01][0-9]|2[0-3])', action)
            if hour:
                reply = time_minutes(draft['nonce'], answers['date'], now, hour[2], all_minutes=hour[1] == 'minutes')
                return reply, '', True
        reply = draft_reply(db, chat, draft, action, feeds, wake, is_button=True)
        edit = field in ('date', 'time') and action in ('today', 'tomorrow', '*', 'back', 'cancel')
        edit = edit or field in ('seat_category', 'screen', 'row-picker') or action in ('seat-category', 'pick-row', 'pick-screen')
        edit = edit or (field == 'row' and action == ANY_ROW)
        return reply, '', edit


def watch_status(watch, now, show_page=0):
    selection = Selection(**(json.loads(watch['selection']) | json.loads(watch['source_identity'])))
    paused = bool(watch['paused'])
    page_count = 1
    heading = f'<b>Watch #{watch["watch_number"]}{" · Paused" if paused else ""}</b>'
    if expiry(selection, now):
        message = TelegramMessage(f'{heading}\n\n{watch_summary(selection)}\n\n<i>This watch has ended.</i>')
    elif not watch['latest']:
        state = 'Checks resume when you tap Resume.' if paused else 'Waiting for the first check.'
        message = TelegramMessage(f'{heading}\n\n{watch_summary(selection)}\n\n<i>{state}</i>')
    else:
        checked = datetime.fromisoformat(watch['checked_at'])
        result = stored_availability(watch['latest'])
        if result.shows:
            page_count = (len(result.shows) + SHOWS_PER_PAGE - 1) // SHOWS_PER_PAGE
        show_page = min(show_page, page_count - 1)
        message = availability_message(heading, selection, result, checked, show_page=show_page)
    return manage_watch(message, watch['id'], paused, min(show_page, page_count - 1), page_count)


def change_watch(db, watch, action, feeds, wake):
    if action in ('edit', 'seats'):
        active_draft = db.execute('SELECT * FROM watch_drafts WHERE chat = ?', (watch['chat'],)).fetchone()
        if active_draft is not None:
            if active_draft['editing_watch'] == watch['id']:
                return draft_view(active_draft, json.loads(active_draft['answers']), feeds)
            return 'Finish your current setup or send /cancel before editing this watch.'
        selection = Selection(**json.loads(watch['selection']))
        return update_draft(db, watch['chat'], asdict(selection), feeds, editing_watch=watch['id'],
                            edit_field='seat-options' if action == 'seats' else 'options')

    now = datetime.now(IST)
    if expiry(Selection(**(json.loads(watch['selection']) | json.loads(watch['source_identity']))), now):
        return 'This watch has ended. Edit the date to watch a future show.'
    paused = int(action == 'pause')
    if paused != watch['paused']:
        db.execute('UPDATE watches SET paused = ?, revision = revision + 1 WHERE id = ?', (paused, watch['id']))
        if paused:
            db.execute('DELETE FROM alerts WHERE watch = ?', (watch['id'],))
        db.commit()
        wake.set()
    return watch_status({**dict(watch), 'paused': paused}, now)


def handle_manage_callback(path, chat, data, feeds, wake):
    page = re.fullmatch(r'list:([0-9]{1,4})', data)
    match = re.fullmatch(r'manage:([0-9]{1,18}):(status|edit|seats|pause|resume|shows-([0-9]{1,4}))', data)
    if not (match or page):
        return '', '', False
    with database(path) as db:
        if match and match[2] in ('edit', 'seats', 'pause', 'resume'):
            db.execute('BEGIN IMMEDIATE')
        if not registered_chat(db, chat):
            return '', '', False
        if page:
            return active_watch_list(db, chat, datetime.now(IST), int(page[1])), '', True
        watch = db.execute('SELECT * FROM watches WHERE id = ? AND chat = ?', (int(match[1]), chat)).fetchone()
        if watch is None:
            return '', 'This watch is no longer available.', False
        if match[3] is not None:
            return watch_status(watch, datetime.now(IST), int(match[3])), '', True
        if match[2] == 'status':
            return watch_status(watch, datetime.now(IST)), '', True
        reply = change_watch(db, watch, match[2], feeds, wake)
        return ('', reply, False) if isinstance(reply, str) else (reply, '', True)


def active_watch_list(db, chat, now, page=0):
    watches = db.execute('SELECT id, watch_number, selection, source_identity, paused FROM watches '
                         'WHERE chat = ? ORDER BY watch_number DESC', (chat,)).fetchall()
    active = []
    for watch in watches:
        selection = Selection(**(json.loads(watch['selection']) | json.loads(watch['source_identity'])))
        if not expiry(selection, now):
            active.append((watch['id'], watch['watch_number'], selection, bool(watch['paused'])))
    if not active:
        return TelegramMessage('<b>No active watches</b>\n\nSend /watch to set one up.')
    return watch_list(active, page)


def health_message(db, monitor, now):
    pending, oldest = db.execute('SELECT count(*), min(created_at) FROM alerts').fetchone()
    queue = f'{pending} pending'
    if oldest is not None:
        minutes = max(0, int((now.timestamp() - oldest) / 60))
        queue += f' · oldest {minutes} min'

    def cycle_label(checked):
        return f'{checked:%d %b %Y · %H:%M:%S IST}' if checked else 'Starting'
    return TelegramMessage('\n'.join((
        '<b>Bot health</b>',
        f'Monitoring cycle · {cycle_label(monitor.last_monitor_cycle)}',
        f'Delivery cycle · {cycle_label(monitor.last_delivery_cycle)}',
        f'Alert queue · {queue}',
    )))


def handle_command(path, chat, text, passphrase, feeds, wake, *, message_id=None, reply_to_message=None, invite_code='',
                   monitor=None):
    command, _, argument = text.strip().partition(' ')
    command = command.partition('@')[0].lower()
    argument = argument.strip()
    with database(path) as db:
        if command == '/start':
            db.execute('BEGIN IMMEDIATE')
        owner = db.execute('SELECT chat FROM owner').fetchone()
        if owner is None:
            if command != '/start' or not hmac.compare_digest(argument.encode(), passphrase.encode()):
                return 'Send /start followed by the private passphrase to activate this bot.' if command == '/start' else ''
            db.execute('INSERT INTO owner (singleton, chat) VALUES (1, ?)', (chat,))
            db.execute('INSERT INTO bot_users (chat) VALUES (?)', (chat,))
            return HELP
        if not registered_chat(db, chat):
            if not invite_code or command != '/start':
                return ''
            if not hmac.compare_digest(argument.encode(), invite_code.encode()):
                return 'Send /start followed by your beta invite code.'
            db.execute('INSERT INTO bot_users (chat) VALUES (?)', (chat,))
            return HELP
        if command in ('/start', '/help'):
            return HELP
        if command == '/health':
            return health_message(db, monitor, datetime.now(IST)) if owner['chat'] == chat and monitor is not None else ''

        if command == '/clear':
            nonce = token_hex(8)
            anchor = None
            if reply_to_message and reply_to_message.get('chat', {}).get('id') == chat:
                anchor = chat_message_record(reply_to_message, int(time()) - CHAT_DELETE_WINDOW)
                if anchor:
                    db.execute('INSERT OR IGNORE INTO chat_messages VALUES (?, ?, ?, ?)', (chat, *anchor))
            anchor_id, anchor_date = anchor[:2] if anchor else (None, None)
            db.execute('''INSERT INTO chat_clear_requests (chat, nonce, anchor_id, anchor_date) VALUES (?, ?, ?, ?)
                          ON CONFLICT(chat) DO UPDATE SET nonce = excluded.nonce, anchor_id = excluded.anchor_id,
                          anchor_date = excluded.anchor_date''', (chat, nonce, anchor_id, anchor_date))
            return clear_confirmation(nonce, from_reply=anchor is not None)
        if command == '/cancel':
            return cancel_draft(db, chat)
        link_input = argument if command == '/watch' else text.strip()
        link_answers = start_link_answers(link_input) if link_input.startswith('https://') else None
        if link_answers or (command == '/watch' and not argument) or command == '/back' or not command.startswith('/'):
            db.execute('BEGIN IMMEDIATE')
            draft = db.execute('SELECT * FROM watch_drafts WHERE chat = ?', (chat,)).fetchone()
            if link_answers:
                if draft is None or (not draft['edit_field'] and not json.loads(draft['answers'])):
                    if 'date' in link_answers:
                        parse_answer('date', link_answers['date'], link_answers, datetime.now(IST).date())
                    return update_draft(db, chat, link_answers, feeds, message_id)
                if command == '/watch':
                    return 'Finish the current setup or send /cancel before starting a watch from a link.'
            if command == '/watch':
                if draft is not None:
                    return draft_view(draft, json.loads(draft['answers']), feeds)
                return update_draft(db, chat, {}, feeds, message_id)
            if command == '/back':
                if draft is None:
                    return 'You have no unfinished watch. Send /watch to start one.'
                return draft_reply(db, chat, draft, 'back', feeds, wake, is_button=True, message_id=message_id)
            if draft is None or not text.strip():
                return ''
            return draft_reply(db, chat, draft, text.strip(), feeds, wake, message_id=message_id)

        now = datetime.now(IST)
        if command == '/watch':
            db.execute('BEGIN IMMEDIATE')
            return save_watch(db, chat, parse_watch(argument, now.date()), now, feeds, wake)

        if command == '/list':
            return active_watch_list(db, chat, now)

        if command not in ('/status', '/stop', '/edit', '/pause', '/resume'):
            return 'Use /help to see the available commands.'
        if not re.fullmatch(r'[0-9]{1,18}', argument):
            raise ValueError(f'Use {command} followed by the watch number, for example {command} 1.')
        if command != '/status':
            db.execute('BEGIN IMMEDIATE')
        if command == '/stop':
            last_stop = db.execute('SELECT last_stop_message_id FROM bot_users WHERE chat = ?', (chat,)).fetchone()[0]
            if message_id is not None and last_stop is not None and message_id <= last_stop:
                return ''
        number = int(argument)
        watch = db.execute('SELECT * FROM watches WHERE chat = ? AND watch_number = ?', (chat, number)).fetchone()
        if command == '/stop' and message_id is not None:
            db.execute('UPDATE bot_users SET last_stop_message_id = ? WHERE chat = ?', (message_id, chat))
        if watch is None:
            return 'Watch not found. Use /list to see your watches.'
        if command == '/stop':
            db.execute('DELETE FROM watches WHERE id = ?', (watch['id'],))
            db.execute('DELETE FROM watch_drafts WHERE chat = ? AND editing_watch = ?', (chat, watch['id']))
            return TelegramMessage(f'<b>Watch #{number} removed</b>')
        if command == '/status':
            return watch_status(watch, now)
        return change_watch(db, watch, command[1:], feeds, wake)


def poll_setting(values, name, default):
    seconds = values.get(name, str(default))
    if not re.fullmatch(r'[0-9]{1,4}', seconds) or not 15 <= int(seconds) <= 3600:
        raise ValueError(f'Set {name} to a number from 15 to 3600.')
    return int(seconds)


def load_settings():
    values = {}
    config = ROOT / '.env'
    if config.is_file():
        for line in config.read_text(encoding='utf-8-sig').splitlines():
            key, separator, value = line.strip().partition('=')
            if separator and key and not key.startswith('#'):
                values[key.strip()] = value.strip()
    values.update(os.environ)
    token = values.get('TELEGRAM_BOT_TOKEN', '')
    if not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token):
        raise ValueError('Set TELEGRAM_BOT_TOKEN in .env using the token from BotFather.')
    passphrase = values.get('BOT_PASSPHRASE', '')
    if len(passphrase) < 16:
        raise ValueError('Set BOT_PASSPHRASE in .env to at least 16 characters.')
    invite = values.get('BOT_BETA_INVITE_CODE', '')
    if invite and (len(invite) < 16 or invite == passphrase):
        raise ValueError('Use a separate beta invite code of at least 16 characters.')
    seconds = poll_setting(values, 'POLL_SECONDS', PUBLIC_POLL_SECONDS)
    booking_seconds = poll_setting(values, 'BOOKING_POLL_SECONDS', BOOKING_POLL_SECONDS)
    district_seat_seconds = poll_setting(values, 'DISTRICT_SEAT_POLL_SECONDS', DISTRICT_SEAT_POLL_SECONDS)
    district_browser = values.get('DISTRICT_BROWSER', 'msedge' if os.name == 'nt' else 'chromium').strip().lower()
    if district_browser not in ('msedge', 'chrome', 'chromium', 'off'):
        raise ValueError('Set DISTRICT_BROWSER to msedge, chrome, chromium, or off.')
    feeds = {}
    for platform, prefix in {'bms': 'BOOKMYSHOW', 'district': 'DISTRICT'}.items():
        endpoint = values.get(f'{prefix}_FEED_URL', '')
        if endpoint:
            parts = urlsplit(endpoint)
            if parts.scheme != 'https' or not parts.hostname or parts.username is not None or parts.query or parts.fragment:
                raise ValueError(f'{prefix}_FEED_URL must be an HTTPS URL without credentials, a query or a fragment.')
            feeds[platform] = (endpoint, values.get(f'{prefix}_FEED_TOKEN', ''))
    return token, passphrase, seconds, booking_seconds, district_seat_seconds, district_browser, feeds, invite


@lru_cache(maxsize=64)
def lookup_showtimes(selection, _minute):
    # Cache successful lookups briefly while the user browses the time picker.
    now = datetime.now(IST)
    if selection.platform == 'bms':
        return bookmyshow_showtime_options(selection, now)
    return district_showtime_options(selection, now, cache=DISTRICT_PAGES)


@lru_cache(maxsize=64)
def feed_showtimes(selection, feed, _minute):
    now = datetime.now(IST)
    query = replace(selection, row=ANY_ROW, count=1, adjacent=False, nearby_rows=(), seat_category='',
                    max_seat_price=None)
    result = check_feed(query, *feed, now)
    shows = result.shows or (result,)
    slots = tuple(dict.fromkeys(ShowtimeSlot(show.show, show.screen, show.language, show.format) for show in shows
                               if show.booking in ('open', 'sold_out', 'waiting') and show.show
                               and time_in_future(selection.date, show.show, now)))
    return ShowtimeOptions(tuple(sorted({slot.clock for slot in slots})), sessions=slots)


def showtime_options(selection, feed, minute):
    if feed:
        try:
            options = feed_showtimes(selection, feed, minute)
            if options.times or not selection.url:
                return options
        except SourceError:
            if not selection.url:
                raise
    return lookup_showtimes(selection, minute)


@lru_cache(maxsize=64)
def lookup_seat_categories(selection, feed, _minute):
    now = datetime.now(IST)
    if expiry(selection, now):
        return ()
    if feed:
        return check_feed(selection, *feed, now, include_categories=True).seat_categories
    if selection.platform == 'bms':
        return bookmyshow_seat_categories(selection, now)
    return ()


@lru_cache(maxsize=64)
def lookup_seat_rows(selection, feed, _minute):
    now = datetime.now(IST)
    if expiry(selection, now):
        return ()
    if feed:
        rows = check_feed(selection, *feed, now, include_rows=True).seat_rows
        if rows:
            return rows
    if selection.platform == 'bms':
        return bookmyshow_seat_options(selection, now)[1]
    return ()


@lru_cache(maxsize=64)
def lookup_screens(selection, feed, minute):
    if not (selection.url or feed):
        return ()
    slots = showtime_options(selection, feed, minute).sessions
    if feed and selection.url and not any(slot.screen for slot in slots):
        try:
            return lookup_showtimes(selection, minute).sessions
        except SourceError:
            pass
    return slots


def resolve_watch_picker(path, chat, request, feeds, wake):
    selection = replace(request.selection, row=request.selection.row or 'A', count=1, nearby_rows=(),
                        adjacent=False, max_seat_price=None)
    field = request.field
    feed, minute = feeds.get(selection.platform), int(monotonic()) // 60
    error = ''
    details = ()
    try:
        if field == 'seat_category':
            names = lookup_seat_categories(replace(selection, seat_category=''), feed, minute)
        elif field == 'row':
            names = lookup_seat_rows(selection, feed, minute)
        else:
            shows = lookup_screens(replace(selection, screen='', seat_category=''), feed, minute)
            names = tuple(dict.fromkeys(show.screen for show in shows if show.screen))
            details = tuple(' · '.join(value for value in (f'{show.clock} IST', show.screen, show.language, show.format) if value)
                            for show in shows[:8] if show.screen)
    except SourceError:
        names = ()
        error = 'The published options could not be loaded.'
    if request.choice:
        chosen = next((name for name in names if category_choice(name) == request.choice), None)
        if chosen is None:
            error = error or 'That option has changed. Choose a current option or type its label.'
        else:
            with database(path) as db:
                db.execute('BEGIN IMMEDIATE')
                draft = db.execute('SELECT * FROM watch_drafts WHERE chat = ? AND nonce = ? AND edit_field = ?',
                                   (chat, request.nonce, 'row-picker' if field == 'row' else field)).fetchone()
                if draft is not None:
                    return draft_reply(db, chat, draft, chosen, feeds, wake)
                return ''
    return watch_picker(request, names, error, details)


def remember_draft_identity(path, chat, request, options):
    if not (options.movie_ids or options.cinema_id):
        return
    with database(path) as db:
        db.execute('BEGIN IMMEDIATE')
        draft = db.execute('SELECT answers FROM watch_drafts WHERE chat = ? AND nonce = ?', (chat, request.nonce)).fetchone()
        if draft is None:
            return
        answers = json.loads(draft['answers'])
        if options.movie_ids and not answers.get('movie_ids'):
            answers['movie_ids'] = options.movie_ids
        if options.cinema_id and not answers.get('cinema_id'):
            answers['cinema_id'] = options.cinema_id
        db.execute('UPDATE watch_drafts SET answers = ? WHERE chat = ? AND nonce = ?',
                   (json.dumps(answers), chat, request.nonce))


def resolve_listing(path, chat, request, feeds):
    answers = request.answers.copy()
    platform = answers['platform']
    city = city_slug(platform, answers.get('booking_region') or answers['city'])
    field = 'theatre' if platform == 'bms' else 'movie'
    try:
        candidates = listing_directory(platform, city, int(monotonic()) // PUBLIC_POLL_SECONDS)
    except SourceError:
        if not answers.get('source_link'):
            return listing_question(request, feeds, error='The listing directory could not be reached. You can try again.')
        candidates = ()
    if answers.get('source_link'):
        code = answers.get('cinema_id', '').lower() if platform == 'bms' else next(iter(answers.get('movie_ids', ())), '')
        selected = next((item for item in candidates if item.code == code), None)
        if selected:
            answers[field] = selected.name
        answers['url'] = selected.url if selected else ''
        if platform == 'district' and district_movie_link(answers['source_link'], city):
            answers['url'] = answers['source_link']
        if answers['url'] and answers.get('session_id'):
            probe = Selection(**({'time': '*', 'movie': '', 'theatre': '', 'row': '', 'count': 1} | answers))
            try:
                now = datetime.now(IST)
                details = (bookmyshow_link_details(probe, now) if platform == 'bms'
                           else district_link_details(probe, now, DISTRICT_PAGES))
            except SourceError:
                details = {}
            answers.update({key: value for key, value in details.items() if value})
            answers['link_verified'] = bool(details.get('time'))
        return save_listing_draft(path, chat, request, feeds, answers)
    can_browse = platform == 'bms' and bool(candidates)
    if request.browse_page is not None and can_browse:
        return listing_question(request, feeds, sorted(candidates, key=lambda item: item.name.casefold()))
    selected, suggestions = match_listings(candidates, answers[field], platform=platform)
    if platform == 'bms' and answers.get('cinema_id') and not (request.supplied or request.choice):
        pinned_code = answers['cinema_id'].casefold()
        selected = next((item for item in candidates if item.code == pinned_code), None)
    if request.supplied or request.choice:
        code = request.choice or show_link_code(platform, city, request.supplied)
        candidate = next((item for item in candidates if item.code == code), None)
        if candidate is None:
            options = (selected,) if selected else suggestions
            return listing_question(request, feeds, options, error='That listing was not found in the chosen booking region.',
                                    can_browse=can_browse)
        selected = candidate
    if selected is None:
        return listing_question(request, feeds, suggestions, can_browse=can_browse)

    answers[field] = selected.name
    answers['url'] = selected.url
    if platform == 'bms':
        answers['cinema_id'] = selected.code.upper()
    else:
        answers['movie_ids'] = [selected.code]
    return save_listing_draft(path, chat, request, feeds, answers)


def resolve_theatre_picker(path, chat, request, feeds, wake):
    answers = request.answers
    platform = answers['platform']
    city = city_slug(platform, answers.get('booking_region') or answers['city'])
    tick = int(monotonic())
    try:
        if platform == 'bms':
            theatres = listing_directory(platform, city, tick // PUBLIC_POLL_SECONDS)
        else:
            theatres = district_theatre_directory(city, tick // 300)
    except SourceError:
        return theatre_picker(request, error='The theatre directory could not be reached.')
    if answers.get('session_id') and answers.get('cinema_id') and 'theatre' not in answers:
        theatres = tuple(theatre for theatre in theatres if theatre.code == answers['cinema_id'].casefold())
    movie = match_key(answers.get('movie', ''))
    theatres = sorted(theatres, key=lambda item: (not any(match_key(title) == movie for title in item.movies),
                                                 item.name.casefold()))
    if not request.choice:
        return theatre_picker(request, theatres)
    selected = next((theatre for theatre in theatres if theatre.code == request.choice), None)
    if selected is None:
        return theatre_picker(request, theatres, error='That theatre is no longer in the current list. You can type its name.')
    with database(path) as db:
        db.execute('BEGIN IMMEDIATE')
        draft = db.execute('SELECT * FROM watch_drafts WHERE chat = ? AND nonce = ?', (chat, request.nonce)).fetchone()
        if draft is None:
            return ''
        return draft_reply(db, chat, draft, selected.name, feeds, wake, picked_cinema=selected)


def save_listing_draft(path, chat, request, feeds, answers):
    with database(path) as db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT nonce, last_message_id FROM watch_drafts WHERE chat = ?', (chat,)).fetchone()
        if current is None or current['nonce'] != request.nonce:
            return ''
        last_message = current['last_message_id']
        if request.message_id is not None and last_message is not None and request.message_id <= last_message:
            return ''
        return update_draft(db, chat, answers, feeds, request.message_id)


def handle_update(telegram, path, update, passphrase, feeds, wake, *, invite_code='', monitor=None):
    callback = update.get('callback_query')
    edit_message_id = None
    messages_to_clear = None
    if callback is not None:
        callback_message = callback.get('message', {})
        chat = callback_message.get('chat', {})
        data = callback.get('data')
        reply = notice = ''
        if (chat.get('type') == 'private' and chat.get('id') == callback.get('from', {}).get('id')
                and isinstance(data, str)):
            if data.startswith('clear:'):
                action, message_ids = claim_chat_clear(path, chat['id'], data, callback_message)
                if action == 'confirm':
                    messages_to_clear = message_ids
                    notice = 'Deleting eligible messages…'
                elif action == 'cancel':
                    reply = TelegramMessage('<b>Clear cancelled</b>')
                    edit_message_id = callback_message.get('message_id')
                elif action == 'expired':
                    notice = 'This confirmation has expired. Send /clear to start again.'
            else:
                remember_chat_message(path, chat['id'], callback_message)
                callback_handler = handle_manage_callback if data.startswith(('manage:', 'list:')) else handle_watch_callback
                reply, notice, edit = callback_handler(path, chat['id'], data, feeds, wake)
                if edit:
                    edit_message_id = callback_message.get('message_id')
        answer = {'callback_query_id': callback['id']}
        if notice:
            answer['text'] = notice
        try:
            telegram.call('answerCallbackQuery', answer)
        except TelegramError as error:
            logging.warning('%s', error)
        if messages_to_clear is not None:
            clear_chat_messages(telegram, path, chat['id'], messages_to_clear)
            return
    else:
        message = update.get('message', {})
        chat = message.get('chat', {})
        text = message.get('text')
        if chat.get('type') != 'private':
            return
        if not isinstance(text, str):
            remember_chat_message(path, chat['id'], message)
            return
        try:
            reply = handle_command(path, chat['id'], text, passphrase, feeds, wake,
                                   message_id=message.get('message_id'), reply_to_message=message.get('reply_to_message'),
                                   invite_code=invite_code, monitor=monitor)
        except ValueError as error:
            reply = str(error)
        remember_chat_message(path, chat['id'], message)
    if isinstance(reply, ListingRequest):
        reply = resolve_listing(path, chat['id'], reply, feeds)
    if isinstance(reply, TheatreRequest):
        reply = resolve_theatre_picker(path, chat['id'], reply, feeds, wake)
    if isinstance(reply, WatchPickerRequest):
        reply = resolve_watch_picker(path, chat['id'], reply, feeds, wake)
    if isinstance(reply, ShowtimeRequest):
        now = datetime.now(IST)
        try:
            options = showtime_options(reply.selection, feeds.get(reply.selection.platform), int(monotonic()) // 60)
            remember_draft_identity(path, chat['id'], reply, options)
            times = tuple(clock for clock in options.times if time_in_future(reply.selection.date, clock, now))
            lookup_failed = False
        except SourceError:
            times, lookup_failed = (), True
        reply = time_picker(reply.nonce, times, reply.page, lookup_failed=lookup_failed, error=reply.error,
                            linked=bool(reply.selection.session_id), screen=reply.selection.screen)
    if reply:
        if edit_message_id is None:
            telegram.send(chat['id'], reply)
        else:
            telegram.edit(chat['id'], edit_message_id, reply)


def receive(telegram, path, passphrase, feeds, wake, invite_code='', *, shutdown=None, monitor=None):
    shutdown = shutdown if shutdown is not None else threading.Event()
    offset = 0
    ordered = deque()
    seen = set()
    completed = set()
    waiting = {}
    running = {}

    def process(update):
        try:
            handle_update(telegram, path, update, passphrase, feeds, wake, invite_code=invite_code, monitor=monitor)
        except TelegramError as error:
            logging.warning('%s', error)
            if error.retry_after:
                shutdown.wait(error.retry_after)

    with ThreadPoolExecutor(max_workers=CHAT_WORKERS, thread_name_prefix='telegram-chat') as executor:
        while not shutdown.is_set():
            for chat, (update_id, future) in list(running.items()):
                if future.done():
                    future.result()
                    completed.add(update_id)
                    del running[chat]
            # Confirm only a completed prefix. Telegram can replay unfinished commands after a restart.
            while ordered and ordered[0] in completed:
                update_id = ordered.popleft()
                completed.remove(update_id)
                seen.remove(update_id)
                offset = update_id + 1
            for chat in list(waiting):
                if chat in running or len(running) >= CHAT_WORKERS:
                    continue
                update = waiting[chat].popleft()
                running[chat] = (update['update_id'], executor.submit(process, update))
                if not waiting[chat]:
                    del waiting[chat]
            if len(ordered) >= 100:
                shutdown.wait(0.5)
                continue
            busy = bool(ordered)
            try:
                updates = telegram.call('getUpdates', {
                    'offset': offset, 'timeout': 0 if busy else 25, 'limit': 100,
                    'allowed_updates': ['message', 'callback_query'],
                }, timeout=12 if busy else 35)
            except TelegramError as error:
                if error.code in (401, 404, 409):
                    raise
                logging.warning('%s', error)
                shutdown.wait(max(3, error.retry_after))
                continue
            received = False
            for update in updates:
                update_id = update['update_id']
                if update_id < offset or update_id in seen:
                    continue
                message = update.get('message') or update.get('callback_query', {}).get('message') or {}
                chat = message.get('chat', {}).get('id')
                waiting.setdefault(chat, deque()).append(update)
                ordered.append(update_id)
                seen.add(update_id)
                received = True
            if busy and not received:
                shutdown.wait(0.5)


def supervise_worker(name, run, shutdown, wake, alert_ready, failures):
    try:
        run()
    except BaseException:
        logging.exception('%s worker failed', name)
        failures.put(name)
    else:
        if shutdown.is_set():
            return
        logging.error('%s worker stopped unexpectedly', name)
        failures.put(name)
    shutdown.set()
    wake.set()
    alert_ready.set()


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        token, passphrase, interval, booking_interval, district_seat_interval, district_browser, feeds, invite_code = load_settings()
    except ValueError as error:
        raise SystemExit(str(error)) from None
    path = ROOT / 'data' / 'watches.sqlite3'
    initialize(path)
    telegram = Telegram(token, path)
    wake = threading.Event()
    shutdown = threading.Event()
    district_seat_maps = DistrictSeatMaps(district_browser) if 'district' not in feeds and district_browser != 'off' else None
    monitor = Monitor(path, telegram, feeds, interval, wake, shutdown, booking_interval=booking_interval,
                      district_seat_interval=district_seat_interval, district_seat_maps=district_seat_maps)
    failures = SimpleQueue()
    worker = threading.Thread(target=supervise_worker, args=('Monitoring', monitor.run, shutdown, wake, monitor.alert_ready, failures),
                              name='ticket-monitor', daemon=True)
    delivery = threading.Thread(target=supervise_worker, args=('Delivery', monitor.run_delivery, shutdown, wake, monitor.alert_ready, failures),
                                name='ticket-alerts', daemon=True)
    worker.start()
    delivery.start()
    try:
        logging.info('Movie Ticket Watch is running. Send /start to your bot.')
        receive(telegram, path, passphrase, feeds, wake, invite_code, shutdown=shutdown, monitor=monitor)
    except KeyboardInterrupt:
        pass
    except TelegramError as error:
        hint = ' Check the BotFather token.' if error.code in (401, 404) else ' Stop any other poller or webhook for this bot.'
        raise SystemExit(f'{error}.{hint}') from None
    finally:
        shutdown.set()
        wake.set()
        monitor.alert_ready.set()
        worker.join(timeout=15)
        delivery.join(timeout=15)
    if not failures.empty():
        logging.error('Bot exited after a %s worker failure', failures.get())
        raise SystemExit(WORKER_FAILURE_EXIT)


def run_supervised():
    delay = 5
    try:
        while True:
            started = monotonic()
            process = subprocess.run([sys.executable, str(Path(__file__).resolve())], check=False)
            if process.returncode != WORKER_FAILURE_EXIT:
                return process.returncode
            if monotonic() - started >= 300:
                delay = 5
            logging.warning('A bot worker stopped. Restarting in %s seconds.', delay)
            sleep(delay)
            delay = min(60, 2 * delay)
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    if sys.argv[1:] == ['--supervise']:
        raise SystemExit(run_supervised())
    main()
