import hmac
import json
import logging
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import date, datetime
from functools import lru_cache
from http.client import HTTPException
from itertools import chain, groupby, islice
from pathlib import Path
from secrets import token_hex
from time import monotonic, sleep, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from bookmyshow import MAPS_PER_CHECK, PublicSnapshots, bookmyshow_showtimes, check_bookmyshow
from listing_lookup import listing_directory, match_listings, show_link_code
from telegram_views import (
    HELP, SHOWS_PER_PAGE, ListingRequest, ShowtimeRequest, TelegramMessage, availability_message, clear_confirmation, listing_question,
    manage_watch, showtime_request, time_hours, time_minutes, time_picker, watch_calendar, watch_edit_prompt,
    watch_list, watch_question, watch_saved, watch_summary,
)
from ticket_sources import (
    IST, Availability, DistrictPages, NoRedirect, Selection, SourceError, check_district, check_feed, city_slug, district_showtimes,
    stored_availability,
)
from watch_setup import (
    WATCH_EDITS, WATCH_FIELDS, WATCH_PREFERENCES, check_watch_source, expiry, next_watch_field, parse_answer, parse_watch,
    time_in_future, watch_choices,
)


ROOT = Path(__file__).resolve().parent
DISTRICT_PAGES = DistrictPages()
MAX_WATCHES = 25
KNOWN_ROW_STATES = ('available', 'unavailable')
CHAT_DELETE_WINDOW = 48 * 60 * 60
PRIVATE_DICE_MIN_AGE = 24 * 60 * 60
TELEGRAM_DELETE_BATCH = 100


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
            remember_chat_message(self.history_path, chat, sent)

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
                paused INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 0,
                UNIQUE (chat, selection)
            );
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                watch INTEGER NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
                message TEXT NOT NULL,
                keyboard TEXT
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
        ''')
        db.execute('BEGIN IMMEDIATE')
        alert_columns = {column['name'] for column in db.execute('PRAGMA table_info(alerts)')}
        if 'keyboard' not in alert_columns:
            db.execute('ALTER TABLE alerts ADD COLUMN keyboard TEXT')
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


def save_result(path, watch_id, selection, result, now, revision=None):
    with database(path) as db:
        # Take the write lock before reading the alert flags and queuing a message.
        db.execute('BEGIN IMMEDIATE')
        watch = db.execute('''SELECT watch_number, booking_alert, row_alert, last_known_row, checked_at, known_shows,
                             paused, revision, latest FROM watches WHERE id = ?''', (watch_id,)).fetchone()
        if watch is None or watch['paused'] or (revision is not None and watch['revision'] != revision):
            return
        if watch['checked_at'] and now < datetime.fromisoformat(watch['checked_at']):
            return
        booking_alert = result.booking == 'open' and not watch['booking_alert']
        row_restocked = (result.row == 'available' and watch['row_alert']
                         and watch['last_known_row'] == 'unavailable')
        row_alert = result.row == 'available' and (not watch['row_alert'] or row_restocked)
        last_known_row = result.row if result.row in KNOWN_ROW_STATES else watch['last_known_row']
        known_shows = json.loads(watch['known_shows'])
        restocked_shows = []
        if result.booking != 'unknown':
            for show in result.shows:
                if show.row not in KNOWN_ROW_STATES or not show.checked_at:
                    continue
                last_row, last_checked, was_available = known_shows.get(show.key, (None, '', False))
                if last_checked and datetime.fromisoformat(show.checked_at) <= datetime.fromisoformat(last_checked):
                    continue
                if show.row == 'available' and last_row == 'unavailable' and was_available:
                    restocked_shows.append(show)
                known_shows[show.key] = (show.row, show.checked_at, was_available or show.row == 'available')
        if result.booking == 'unknown' and not result.shows and watch['latest']:
            result = replace(result, shows=stored_availability(watch['latest']).shows)
        db.execute('''UPDATE watches SET latest = ?, checked_at = ?, booking_alert = ?, row_alert = ?,
                      last_known_row = ?, known_shows = ? WHERE id = ?''', (
            json.dumps(asdict(result)), now.isoformat(), watch['booking_alert'] or booking_alert,
            watch['row_alert'] or row_alert, last_known_row, json.dumps(known_shows), watch_id,
        ))
        notifications = []
        restock_heading = '💺 <b>Seats available again in your row</b>'
        for show in restocked_shows:
            notifications.append((restock_heading, Availability(show.booking, show.row, show.show, show.seats,
                                                                 show.url, show.note, show.language, show.format)))
        if not notifications and (booking_alert or row_alert):
            heading = restock_heading if row_restocked else (
                '💺 <b>Seats available in your row</b>' if row_alert else '🎟 <b>Tickets available to book</b>'
            )
            notifications.append((heading, result))
        for heading, availability in notifications:
            message = availability_message(f'{heading} · #{watch["watch_number"]}', selection, availability,
                                           now, show_booking=False)
            db.execute('INSERT INTO alerts (watch, message, keyboard) VALUES (?, ?, ?)',
                       (watch_id, message.text, json.dumps(message.keyboard)))


class Monitor:
    def __init__(self, path, telegram, feeds, interval, wake, shutdown):
        self.path = path
        self.telegram = telegram
        self.feeds = feeds
        self.interval = interval
        self.wake = wake
        self.shutdown = shutdown
        self.next_check = {}
        self.cooldown = {}
        self.layout_offset = {}
        self.resolved_listings = {}
        self.public_snapshots = PublicSnapshots()
        self.next_delivery = 0

    def check(self, watch_id, selection, revision=0, latest=None):
        now = datetime.now(IST)
        if expiry(selection, now):
            return
        feed = self.feeds.get(selection.platform)
        source = f'{selection.platform}-feed' if feed else selection.platform
        key = (watch_id, revision)
        due = max(self.next_check.get(key, 0), self.cooldown.get(source, 0))
        if monotonic() < due:
            return
        try:
            if feed:
                result = check_feed(selection, *feed, now)
            else:
                result = self.check_public(selection, key, now, latest)
        except SourceError as error:
            result = Availability('unknown', url=selection.url, note=str(error))
            if error.retry_after:
                self.cooldown[source] = monotonic() + error.retry_after
        completed = datetime.now(IST)
        if not expiry(selection, completed):
            save_result(self.path, watch_id, selection, result, completed, revision)
        delay = self.interval if feed else max(self.interval, 60)
        self.next_check[key] = monotonic() + delay

    def check_public(self, selection, key, now, latest):
        if not selection.url:
            resolved = self.resolved_listings.get(key)
            if resolved is None:
                platform = selection.platform
                field = 'theatre' if platform == 'bms' else 'movie'
                candidates = listing_directory(platform, city_slug(platform, selection.listing_city), int(monotonic()) // 300)
                listing, _ = match_listings(candidates, getattr(selection, field), platform=platform)
                if listing is None:
                    return Availability('unconfirmed', note='No unique public listing matches this watch yet.')
                resolved = replace(selection, url=listing.url, **{field: listing.name})
                self.resolved_listings[key] = resolved
            selection = resolved
        if selection.platform == 'district':
            return check_district(selection, now, cache=DISTRICT_PAGES)

        offset = self.layout_offset.get(key, 0)
        previous = stored_availability(latest).shows if latest else ()
        result, retry_after = check_bookmyshow(selection, now, offset, previous=previous,
                                              poll_seconds=max(self.interval, 60), cache=self.public_snapshots)
        self.layout_offset[key] = offset + MAPS_PER_CHECK
        if retry_after:
            self.cooldown[selection.platform] = monotonic() + retry_after
        return result

    def deliver(self):
        if monotonic() < self.next_delivery:
            return
        with database(self.path) as db:
            pending = db.execute('''SELECT alerts.id, alerts.message, alerts.keyboard, watches.chat, watches.selection
                                    FROM alerts JOIN watches ON watches.id = alerts.watch WHERE watches.paused = 0
                                    ORDER BY alerts.id''').fetchall()
        for alert in pending:
            if self.shutdown.is_set():
                return
            with database(self.path) as db:
                queued = db.execute('''SELECT 1 FROM alerts JOIN watches ON watches.id = alerts.watch
                                       WHERE alerts.id = ? AND watches.paused = 0''', (alert['id'],)).fetchone()
            if not queued:
                continue
            selection = Selection(**json.loads(alert['selection']))
            if not expiry(selection, datetime.now(IST)):
                message = alert['message']
                if alert['keyboard'] is not None:
                    message = TelegramMessage(message, json.loads(alert['keyboard']))
                try:
                    self.telegram.send(alert['chat'], message)
                except TelegramError as error:
                    logging.warning('%s', error)
                    self.next_delivery = monotonic() + max(10, error.retry_after)
                    return
            with database(self.path) as db:
                db.execute('DELETE FROM alerts WHERE id = ?', (alert['id'],))

    def run(self):
        while not self.shutdown.is_set():
            self.wake.clear()
            try:
                self.deliver()
                with database(self.path) as db:
                    watches = db.execute('SELECT id, selection, revision, latest FROM watches WHERE paused = 0 ORDER BY id').fetchall()
                active = {(watch['id'], watch['revision']) for watch in watches}
                self.next_check = {watch_id: due for watch_id, due in self.next_check.items() if watch_id in active}
                self.layout_offset = {watch_id: offset for watch_id, offset in self.layout_offset.items() if watch_id in active}
                self.resolved_listings = {key: selection for key, selection in self.resolved_listings.items() if key in active}
                for watch in watches:
                    if self.shutdown.is_set():
                        return
                    self.check(watch['id'], Selection(**json.loads(watch['selection'])), watch['revision'], watch['latest'])
                    self.deliver()
            except sqlite3.Error:
                logging.exception('Could not read or update ticket watches')
            self.wake.wait(2)


def save_watch(db, chat, selection, now, feeds, wake, *, finish_draft=False, editing_watch=None):
    if expiry(selection, now):
        raise ValueError('Choose a showtime that has not started yet.')
    check_watch_source(selection.platform, selection.listing_city, selection.url, feeds)
    encoded = json.dumps(asdict(selection))
    saved = db.execute('SELECT id, watch_number, selection, paused FROM watches WHERE chat = ?', (chat,)).fetchall()
    used = [(row, Selection(**json.loads(row['selection']))) for row in saved]
    existing = next((row for row, value in used if value == selection and row['id'] != editing_watch), None)
    if existing:
        if editing_watch is not None:
            raise ValueError(f'These settings match watch #{existing["watch_number"]}.')
        if finish_draft:
            db.execute('DELETE FROM watch_drafts WHERE chat = ?', (chat,))
        return TelegramMessage(f'This watch is already saved as <b>#{existing["watch_number"]}</b>.')
    if editing_watch is None:
        if sum(not expiry(other, now) for _, other in used) >= MAX_WATCHES:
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
            db.execute('''UPDATE watches SET selection = ?, latest = NULL, checked_at = NULL, booking_alert = 0,
                          row_alert = 0, last_known_row = NULL, known_shows = '{}', revision = revision + 1
                          WHERE id = ?''', (encoded, editing_watch))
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


def draft_reply(db, chat, draft, text, feeds, wake, *, is_button=False, message_id=None):
    last_message = draft['last_message_id']
    if message_id is not None and last_message is not None and message_id <= last_message:
        return ''
    answers = json.loads(draft['answers'])
    nonce = draft['nonce']
    editing_watch = draft['editing_watch']
    field = draft['edit_field'] or next_watch_field(answers)
    if is_button and text == 'cancel':
        return cancel_draft(db, chat)
    if is_button and text == 'preferences' and field == 'review':
        return update_draft(db, chat, answers, feeds, message_id, edit_field='options')
    if field == 'options':
        choices = WATCH_EDITS if editing_watch is not None else WATCH_PREFERENCES
        if is_button and text == 'review-draft':
            return update_draft(db, chat, answers, feeds, message_id)
        if is_button and text.startswith('edit-') and text[5:] in {value for _, value in choices}:
            return update_draft(db, chat, answers, feeds, message_id, edit_field=text[5:])
        return draft_view(draft, answers, feeds, 'Choose what you want to change.')
    if is_button and text == 'back':
        if field == 'booking_region' and next_watch_field(answers) == 'url':
            return update_draft(db, chat, answers, feeds, message_id)
        if draft['edit_field'] or (editing_watch is not None and field == 'review'):
            return update_draft(db, chat, answers, feeds, message_id, edit_field='options')
        completed = [step for step in WATCH_FIELDS if step in answers and step != 'url']
        if completed:
            previous = completed[-1]
            answers.pop(previous)
            if previous in ('platform', 'city', 'theatre', 'date'):
                answers.pop('url', None)
            if previous in ('platform', 'city'):
                answers.pop('booking_region', None)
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

    if draft['edit_field'] and value != answers.get(field):
        if field == 'city':
            answers.pop('booking_region', None)
        if field in ('movie', 'city', 'theatre', 'booking_region'):
            answers.pop('url', None)
            answers.pop('time', None)
        elif field == 'date':
            answers.pop('time', None)
    if field == 'booking_region' and not value:
        answers.pop(field, None)
    else:
        answers[field] = value
    return update_draft(db, chat, answers, feeds, message_id)


def handle_watch_callback(path, chat, data, feeds, wake):
    match = re.fullmatch(r'watch:([a-f0-9]{16}):([a-z0-9*-]+)', data)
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
        return reply, '', edit


def watch_status(watch, now, show_page=0):
    selection = Selection(**json.loads(watch['selection']))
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
        if result.booking != 'unknown' and result.shows:
            page_count = (len(result.shows) + SHOWS_PER_PAGE - 1) // SHOWS_PER_PAGE
        show_page = min(show_page, page_count - 1)
        message = availability_message(heading, selection, result, checked, show_page=show_page)
    return manage_watch(message, watch['id'], paused, min(show_page, page_count - 1), page_count)


def change_watch(db, watch, action, feeds, wake):
    if action == 'edit':
        active_draft = db.execute('SELECT * FROM watch_drafts WHERE chat = ?', (watch['chat'],)).fetchone()
        if active_draft is not None:
            if active_draft['editing_watch'] == watch['id']:
                return draft_view(active_draft, json.loads(active_draft['answers']), feeds)
            return 'Finish your current setup or send /cancel before editing this watch.'
        selection = Selection(**json.loads(watch['selection']))
        return update_draft(db, watch['chat'], asdict(selection), feeds, editing_watch=watch['id'], edit_field='options')

    now = datetime.now(IST)
    if expiry(Selection(**json.loads(watch['selection'])), now):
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
    match = re.fullmatch(r'manage:([0-9]{1,18}):(edit|pause|resume|shows-([0-9]{1,4}))', data)
    if not match:
        return '', '', False
    with database(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if not registered_chat(db, chat):
            return '', '', False
        watch = db.execute('SELECT * FROM watches WHERE id = ? AND chat = ?', (int(match[1]), chat)).fetchone()
        if watch is None:
            return '', 'This watch is no longer available.', False
        if match[3] is not None:
            return watch_status(watch, datetime.now(IST), int(match[3])), '', True
        reply = change_watch(db, watch, match[2], feeds, wake)
        return ('', reply, False) if isinstance(reply, str) else (reply, '', True)


def handle_command(path, chat, text, passphrase, feeds, wake, *, message_id=None, reply_to_message=None, invite_code=''):
    command, _, argument = text.strip().partition(' ')
    command = command.partition('@')[0].lower()
    argument = argument.strip()
    with database(path) as db:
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
        if (command == '/watch' and not argument) or command == '/back' or not command.startswith('/'):
            db.execute('BEGIN IMMEDIATE')
            draft = db.execute('SELECT * FROM watch_drafts WHERE chat = ?', (chat,)).fetchone()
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
            watches = db.execute('SELECT watch_number, selection, paused FROM watches WHERE chat = ? ORDER BY watch_number DESC',
                                 (chat,)).fetchall()
            selections = [(watch['watch_number'], Selection(**json.loads(watch['selection'])), bool(watch['paused']))
                          for watch in watches]
            active = [(number, selection, paused) for number, selection, paused in selections if not expiry(selection, now)]
            if not active:
                return TelegramMessage('<b>No active watches</b>\n\nSend /watch to set one up.')
            return watch_list(active)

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
    seconds = values.get('POLL_SECONDS', '60')
    if not re.fullmatch(r'[0-9]{1,4}', seconds) or not 15 <= int(seconds) <= 3600:
        raise ValueError('Set POLL_SECONDS to a number from 15 to 3600.')
    feeds = {}
    for platform, prefix in {'bms': 'BOOKMYSHOW', 'district': 'DISTRICT'}.items():
        endpoint = values.get(f'{prefix}_FEED_URL', '')
        if endpoint:
            parts = urlsplit(endpoint)
            if parts.scheme != 'https' or not parts.hostname or parts.username is not None or parts.query or parts.fragment:
                raise ValueError(f'{prefix}_FEED_URL must be an HTTPS URL without credentials, a query or a fragment.')
            feeds[platform] = (endpoint, values.get(f'{prefix}_FEED_TOKEN', ''))
    return token, passphrase, int(seconds), feeds, invite


@lru_cache(maxsize=64)
def lookup_showtimes(selection, _minute):
    # Cache successful lookups briefly while the user browses the time picker.
    now = datetime.now(IST)
    if selection.platform == 'bms':
        return bookmyshow_showtimes(selection, now)
    return district_showtimes(selection, now, cache=DISTRICT_PAGES)


def resolve_listing(path, chat, request, feeds):
    answers = request.answers.copy()
    platform = answers['platform']
    city = city_slug(platform, answers.get('booking_region') or answers['city'])
    field = 'theatre' if platform == 'bms' else 'movie'
    try:
        candidates = listing_directory(platform, city, int(monotonic()) // 300)
    except SourceError:
        return listing_question(request, feeds, error='The listing directory could not be reached. You can try again.')
    can_browse = platform == 'bms' and bool(candidates)
    if request.browse_page is not None and can_browse:
        return listing_question(request, feeds, sorted(candidates, key=lambda item: item.name.casefold()))
    selected, suggestions = match_listings(candidates, answers[field], platform=platform)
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

    with database(path) as db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT nonce, last_message_id FROM watch_drafts WHERE chat = ?', (chat,)).fetchone()
        if current is None or current['nonce'] != request.nonce:
            return ''
        last_message = current['last_message_id']
        if request.message_id is not None and last_message is not None and request.message_id <= last_message:
            return ''
        answers[field] = selected.name
        answers['url'] = selected.url
        return update_draft(db, chat, answers, feeds, request.message_id)


def handle_update(telegram, path, update, passphrase, feeds, wake, *, invite_code=''):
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
                callback_handler = handle_manage_callback if data.startswith('manage:') else handle_watch_callback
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
                                   invite_code=invite_code)
        except ValueError as error:
            reply = str(error)
        remember_chat_message(path, chat['id'], message)
    if isinstance(reply, ListingRequest):
        reply = resolve_listing(path, chat['id'], reply, feeds)
    if isinstance(reply, ShowtimeRequest):
        now = datetime.now(IST)
        try:
            times = lookup_showtimes(reply.selection, int(monotonic()) // 60)
            times = tuple(clock for clock in times if time_in_future(reply.selection.date, clock, now))
            lookup_failed = False
        except SourceError:
            times, lookup_failed = (), True
        reply = time_picker(reply.nonce, times, reply.page, lookup_failed=lookup_failed, error=reply.error)
    if reply:
        if edit_message_id is None:
            telegram.send(chat['id'], reply)
        else:
            telegram.edit(chat['id'], edit_message_id, reply)


def receive(telegram, path, passphrase, feeds, wake, invite_code=''):
    offset = 0
    while True:
        try:
            updates = telegram.call('getUpdates', {
                'offset': offset, 'timeout': 25, 'allowed_updates': ['message', 'callback_query'],
            }, timeout=35)
        except TelegramError as error:
            if error.code in (401, 404, 409):
                raise
            logging.warning('%s', error)
            sleep(max(3, error.retry_after))
            continue
        for update in updates:
            try:
                handle_update(telegram, path, update, passphrase, feeds, wake, invite_code=invite_code)
            except TelegramError as error:
                logging.warning('%s', error)
                if error.retry_after:
                    sleep(error.retry_after)
            offset = update['update_id'] + 1


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        token, passphrase, interval, feeds, invite_code = load_settings()
    except ValueError as error:
        raise SystemExit(str(error)) from None
    path = ROOT / 'data' / 'watches.sqlite3'
    initialize(path)
    telegram = Telegram(token, path)
    wake = threading.Event()
    shutdown = threading.Event()
    monitor = Monitor(path, telegram, feeds, interval, wake, shutdown)
    worker = threading.Thread(target=monitor.run, name='ticket-monitor', daemon=True)
    worker.start()
    try:
        logging.info('Movie Ticket Watch is running. Send /start to your bot.')
        receive(telegram, path, passphrase, feeds, wake, invite_code)
    except KeyboardInterrupt:
        pass
    except TelegramError as error:
        hint = ' Check the BotFather token.' if error.code in (401, 404) else ' Stop any other poller or webhook for this bot.'
        raise SystemExit(f'{error}.{hint}') from None
    finally:
        shutdown.set()
        wake.set()
        worker.join(timeout=15)


if __name__ == '__main__':
    main()
