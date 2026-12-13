from calendar import Calendar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from html import escape

from ticket_sources import IST, PLATFORMS, Selection, official_link
from watch_setup import WATCH_EDITS, WATCH_FIELDS, WATCH_PREFERENCES, next_watch_field, time_in_future, watch_choices


@dataclass(frozen=True)
class TelegramMessage:
    text: str
    keyboard: list[list[dict]] = field(default_factory=list)


@dataclass(frozen=True)
class ShowtimeRequest:
    nonce: str
    selection: Selection
    page: int = 0
    error: str = ''


@dataclass(frozen=True)
class ListingRequest:
    nonce: str
    answers: dict
    supplied: str = ''
    choice: str = ''
    message_id: int | None = None
    browse_page: int | None = None


HELP = TelegramMessage(
    '🎟 <b>Movie Ticket Watch</b>\n'
    'Get an alert when tickets open or your row has enough seats.\n\n'
    '<b>Add a watch</b>\n'
    '/watch  ·  Answer one question at a time\n'
    '/cancel  ·  Discard an unfinished watch\n\n'
    '<b>Manage watches</b>\n'
    '/list  ·  View your watches\n'
    '/status 1  ·  See availability, edit or pause watch #1\n'
    '/stop 1  ·  Remove watch #1\n'
    '/clear  ·  Delete recent messages in this chat',
)

WATCH_QUESTIONS = {
    'platform': ('Which platform should I check?', ''),
    'movie': ('What is the movie title?', ''),
    'city': ('Which city, town or village?', 'Enter the locality where you want to watch.'),
    'booking_region': ('Which booking region lists this theatre?',
                       'Enter the city or region shown on the booking site. Your watch still shows your locality.'),
    'theatre': ('Which theatre?', 'Enter the full name as it appears on the listing.'),
    'row': ('Which seat row?', 'Enter the label, such as <code>H</code> or <code>AA</code>.'),
    'count': ('How many seats in that row?', 'Enter a number from 1 to 10.'),
    'language': ('Which language?', 'Type any language as it appears on the listing, or choose an option below.'),
    'format': ('Which format?', 'Choose an option or type a format.'),
    'adjacent': ('Should the seats be together?', 'Seats together uses verified positions in the seat map.'),
}

BOOKING_STATUS = {
    'waiting': 'Waiting for bookings to open',
    'open': 'Open',
    'sold_out': 'Sold out',
    'unconfirmed': 'No bookable show confirmed yet',
    'unknown': 'Unknown',
}


def seat_count(count):
    return f'{count} seat' if count == 1 else f'{count} seats'


def watch_summary(selection, show_time=''):
    day = date.fromisoformat(selection.date).strftime('%a, %d %b %Y')
    time = show_time or selection.time
    slot = 'Any show' if time == '*' else f'{time} IST'
    region = f'\nBooking region · {escape(selection.booking_region)}' if selection.booking_region else ''
    return (f'<b>{escape(selection.movie)}</b>\n'
            f'{PLATFORMS[selection.platform]} · {escape(selection.city)}\n'
            f'{escape(selection.theatre)}{region}\n\n'
            f'📅 {day} · {slot}')


def watch_preferences(selection):
    options = [option for option in (selection.language, selection.format, 'Seats together' if selection.adjacent else '')
               if option]
    return '\n<i>' + ' · '.join(escape(option) for option in options) + '</i>' if options else ''


def watch_button(nonce, label, action):
    return {'text': label, 'callback_data': f'watch:{nonce}:{action}'}


def clear_confirmation(nonce, *, from_reply=False):
    scope = ('This deletes eligible messages from the message you replied to through this prompt.' if from_reply else
             'This deletes eligible recent messages in this chat, including messages from before tracking started.')
    return TelegramMessage(
        '<b>Delete recent chat messages?</b>\n\n'
        f'{scope}\n\nTelegram gives bots a 48-hour deletion window. '
        'To erase the entire conversation, use Telegram’s <b>Clear History</b> option.',
        [[{'text': 'Delete recent messages', 'callback_data': f'clear:{nonce}:confirm'},
          {'text': 'Cancel', 'callback_data': f'clear:{nonce}:cancel'}]],
    )


def listing_question(request, feeds, candidates=(), error='', *, can_browse=False):
    nonce, answers = request.nonce, request.answers
    platform = answers['platform']
    region = escape(answers.get('booking_region') or answers['city'])
    navigation = []
    if request.browse_page is not None and candidates:
        page_size = 6
        page = min(request.browse_page, (len(candidates) - 1) // page_size)
        start = page * page_size
        end = min(start + page_size, len(candidates))
        text = f'<b>Theatres in {region}</b>\nChoose a theatre · {start + 1}–{end} of {len(candidates)}'
        if page:
            navigation.append(watch_button(nonce, '‹ Previous', f'browse-{page - 1}'))
        if end < len(candidates):
            navigation.append(watch_button(nonce, 'Next ›', f'browse-{page + 1}'))
        candidates = candidates[start:end]
    elif candidates:
        heading = 'Which theatre matches?' if platform == 'bms' else 'Which movie matches?'
        text = f'<b>{heading}</b>\nTap the listing you want to watch.'
    elif platform == 'bms' and can_browse:
        text = (f'<b>Choose a theatre</b>\n'
                f'I couldn’t match “{escape(answers["theatre"])}” in {region}. '
                'Browse the theatres listed for this region.')
    else:
        text = '<b>Help me find the listing</b>\nI couldn’t match the details you entered.'
        if platform == 'bms':
            text += '\nPaste a BookMyShow cinema or seat-selection link, or a seats.movie cinema or show link.'
        else:
            text += '\nPaste a District movie link for the booking region.'
    if not candidates and platform not in feeds:
        text += '\nWatch by name to keep checking for a matching public listing.'
    if error:
        text = f'⚠️ {escape(error)}\n\n{text}'
    keyboard = [[watch_button(nonce, item.name if len(item.name) <= 58 else item.name[:57] + '…', f'listing-{item.code}')]
                for item in candidates]
    if navigation:
        keyboard.append(navigation)
    if can_browse and request.browse_page is None:
        keyboard.append([watch_button(nonce, 'Browse theatres', 'browse-0')])
    keyboard.append([watch_button(nonce, 'Try search again', 'find-listing'),
                     watch_button(nonce, 'Search another region', 'search-region')])
    if platform in feeds:
        keyboard.append([watch_button(nonce, 'Skip link', 'skip')])
    else:
        keyboard.append([watch_button(nonce, 'Watch by name', 'watch-by-name')])
    keyboard.append([watch_button(nonce, 'Back', 'back'), watch_button(nonce, 'Cancel', 'cancel')])
    return TelegramMessage(text, keyboard)


def showtime_request(answers, nonce, page=0, error=''):
    selection = Selection(answers['platform'], answers['movie'], answers['city'], answers['theatre'],
                          answers['date'], '*', '', 1, answers['url'], language=answers.get('language', ''),
                          format=answers.get('format', ''), booking_region=answers.get('booking_region', ''))
    return ShowtimeRequest(nonce, selection, page, error)


def time_picker(nonce, times, page, *, lookup_failed=False, error=''):
    page_size = 12
    page = min(page, max(0, (len(times) - 1) // page_size))
    start = page_size * page
    buttons = [watch_button(nonce, clock, f'time-{clock.replace(":", "-")}')
               for clock in times[start:start + page_size]]
    keyboard = [buttons[index:index + 3] for index in range(0, len(buttons), 3)]
    navigation = []
    if page:
        navigation.append(watch_button(nonce, '‹ Earlier', f'showtimes-{page - 1}'))
    if start + page_size < len(times):
        navigation.append(watch_button(nonce, 'Later ›', f'showtimes-{page + 1}'))
    if navigation:
        keyboard.append(navigation)
    keyboard.append([watch_button(nonce, 'Any showtime', '*'), watch_button(nonce, 'Pick a time', 'hours')])
    keyboard.append([watch_button(nonce, 'Back', 'back'), watch_button(nonce, 'Cancel', 'cancel')])
    if times:
        detail = 'Published showtimes · 24-hour time · IST'
    elif lookup_failed:
        detail = 'The listing is temporarily unavailable. You can still pick a time.'
    else:
        detail = 'No showtimes found for this selection yet. You can still pick a time.'
    step = WATCH_FIELDS.index('time')
    text = f'<i>New watch · {step} of {len(WATCH_FIELDS) - 1}</i>\n\n<b>Which showtime?</b>\n{detail}'
    if error:
        text = f'⚠️ {escape(error)}\n\n{text}'
    return TelegramMessage(text, keyboard)


def time_hours(nonce, show_date, now):
    buttons = [watch_button(nonce, f'{hour:02}', f'hour-{hour:02}') for hour in range(24)
               if time_in_future(show_date, f'{hour:02}:59', now)]
    keyboard = [buttons[index:index + 6] for index in range(0, len(buttons), 6)]
    keyboard.append([watch_button(nonce, 'Any showtime', '*')])
    keyboard.append([watch_button(nonce, 'Showtimes', 'showtimes-0'), watch_button(nonce, 'Cancel', 'cancel')])
    text = '<b>Choose an hour</b>\n24-hour time · IST' if buttons else 'There are no future times left on this date.'
    return TelegramMessage(text, keyboard)


def time_minutes(nonce, show_date, now, hour, *, all_minutes=False):
    minutes = [minute for minute in range(60) if time_in_future(show_date, f'{hour}:{minute:02}', now)]
    displayed = minutes if all_minutes else [minute for minute in minutes if minute % 5 == 0]
    buttons = [watch_button(nonce, f'{minute:02}', f'time-{hour}-{minute:02}') for minute in displayed]
    keyboard = [buttons[index:index + 6] for index in range(0, len(buttons), 6)]
    if not all_minutes and displayed != minutes:
        keyboard.append([watch_button(nonce, 'Show every minute', f'minutes-{hour}')])
    keyboard.append([watch_button(nonce, 'Any showtime', '*')])
    keyboard.append([watch_button(nonce, 'Change hour', 'hours'), watch_button(nonce, 'Showtimes', 'showtimes-0')])
    keyboard.append([watch_button(nonce, 'Cancel', 'cancel')])
    return TelegramMessage(f'<b>Choose a minute</b>\n{hour}:__ · IST', keyboard)


def watch_calendar(nonce, month, today, error=''):
    current_month = today.replace(day=1)
    if month > current_month:
        previous = (month - timedelta(days=1)).replace(day=1)
        left = watch_button(nonce, f'‹ {previous:%b}', f'month-{previous:%Y-%m}')
    else:
        left = watch_button(nonce, '·', 'noop')
    if month < date(9999, 12, 1):
        following = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
        right = watch_button(nonce, f'{following:%b} ›', f'month-{following:%Y-%m}')
    else:
        right = watch_button(nonce, '·', 'noop')
    keyboard = [[left, right], [watch_button(nonce, label, 'noop') for label in ('Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su')]]
    for week in Calendar().monthdayscalendar(month.year, month.month):
        row = []
        for day in week:
            if day and month.replace(day=day) >= today:
                row.append(watch_button(nonce, str(day), f'day-{month.replace(day=day).isoformat()}'))
            else:
                row.append(watch_button(nonce, '·', 'noop'))
        keyboard.append(row)
    keyboard.append([watch_button(nonce, label, action) for label, action in watch_choices('date', {}, {})])
    keyboard.append([watch_button(nonce, 'Back', 'back'), watch_button(nonce, 'Cancel', 'cancel')])
    step = WATCH_FIELDS.index('date') + 1
    text = (f'<i>New watch · {step} of {len(WATCH_FIELDS) - 1}</i>\n\n'
            f'<b>Which date?</b>\n📅 <b>{month:%B %Y}</b> · IST\n'
            'Tap a date or type it as <code>YYYY-MM-DD</code>.')
    if error:
        text = f'⚠️ {escape(error)}\n\n{text}'
    return TelegramMessage(text, keyboard)


def watch_question(answers, nonce, feeds, error=''):
    step = sum(field in answers for field in WATCH_FIELDS if field != 'url')
    field = next_watch_field(answers)
    if field == 'date':
        today = datetime.now(IST).date()
        return watch_calendar(nonce, today.replace(day=1), today, error)
    if field == 'time':
        return showtime_request(answers, nonce, error=error)
    if field == 'url':
        request = ListingRequest(nonce, answers)
        return listing_question(request, feeds, error=error) if error else request
    choices = watch_choices(field, answers, feeds)
    keyboard = []
    if choices:
        keyboard.append([watch_button(nonce, label, value) for label, value in choices])
    if field == 'review':
        selection = Selection(**answers)
        text = (f'<b>Review your watch</b>\n\n{watch_summary(selection)}\n'
                f'💺 Row {escape(selection.row)} · {seat_count(selection.count)} requested{watch_preferences(selection)}')
        keyboard.append([watch_button(nonce, 'Preferences', 'preferences')])
    else:
        question, detail = WATCH_QUESTIONS[field]
        text = f'<i>New watch · {step + 1} of {len(WATCH_FIELDS) - 1}</i>\n\n<b>{question}</b>'
        if detail:
            text += f'\n{detail}'
    controls = [watch_button(nonce, 'Cancel', 'cancel')]
    if step:
        controls.insert(0, watch_button(nonce, 'Back', 'back'))
    keyboard.append(controls)
    if error:
        text = f'⚠️ {escape(error)}\n\n{text}'
    return TelegramMessage(text, keyboard)


def watch_edit_prompt(answers, nonce, field, editing, error=''):
    if field == 'date':
        today = datetime.now(IST).date()
        return watch_calendar(nonce, today.replace(day=1), today, error)
    if field == 'time':
        return showtime_request(answers, nonce, error=error)
    keyboard = []
    if field == 'options':
        selection = Selection(**answers)
        actions = WATCH_EDITS if editing else WATCH_PREFERENCES
        buttons = [watch_button(nonce, label, f'edit-{option}') for label, option in actions]
        keyboard = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
        keyboard.append([watch_button(nonce, 'Review', 'review-draft')])
        text = ('<b>Edit watch</b>' if editing else '<b>Watch preferences</b>')
        text += (f'\n\n{watch_summary(selection)}\n'
                 f'💺 Row {escape(selection.row)} · {seat_count(selection.count)} requested{watch_preferences(selection)}')
    else:
        question, detail = WATCH_QUESTIONS[field]
        text = f'<b>{question}</b>' + (f'\n{detail}' if detail else '')
        buttons = [watch_button(nonce, label, value) for label, value in watch_choices(field, answers, {})]
        keyboard = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
        keyboard.append([watch_button(nonce, 'Back', 'back')])
    keyboard.append([watch_button(nonce, 'Cancel', 'cancel')])
    if error:
        text = f'⚠️ {escape(error)}\n\n{text}'
    return TelegramMessage(text, keyboard)


SHOWS_PER_PAGE = 10


def manage_watch(message, watch_id, paused, page=0, page_count=1):
    action = {'text': 'Resume' if paused else 'Pause', 'callback_data': f'manage:{watch_id}:{"resume" if paused else "pause"}'}
    edit = {'text': 'Edit', 'callback_data': f'manage:{watch_id}:edit'}
    keyboard = list(message.keyboard)
    navigation = []
    if page:
        navigation.append({'text': '‹ Earlier shows', 'callback_data': f'manage:{watch_id}:shows-{page - 1}'})
    if page + 1 < page_count:
        navigation.append({'text': 'Later shows ›', 'callback_data': f'manage:{watch_id}:shows-{page + 1}'})
    if navigation:
        keyboard.append(navigation)
    return TelegramMessage(message.text, [*keyboard, [edit, action]])


def watch_saved(watch_number, selection, updated=False):
    action = 'updated' if updated else 'saved'
    return TelegramMessage(
        f'✅ <b>Watch #{watch_number} {action}</b>\n\n{watch_summary(selection)}\n'
        f'💺 Row {escape(selection.row)} · {seat_count(selection.count)} requested{watch_preferences(selection)}\n\n'
        f'<i>See the latest check with /status {watch_number}</i>',
    )


def watch_list(watches):
    lines = [f'<b>Active watches ({len(watches)})</b>']
    for watch_number, selection, paused in watches:
        title = selection.movie if len(selection.movie) <= 58 else selection.movie[:57] + '…'
        theatre = selection.theatre if len(selection.theatre) <= 45 else selection.theatre[:44] + '…'
        date_label = date.fromisoformat(selection.date).strftime('%d %b %Y')
        show = 'Any show' if selection.time == '*' else f'{selection.time} IST'
        state = ' · Paused' if paused else ''
        lines.append(f'<b>#{watch_number} · {escape(title)}{state}</b>\n'
                     f'{PLATFORMS[selection.platform]} · {escape(theatre)}\n'
                     f'{date_label} · {show} · Row {escape(selection.row)}')
    lines.append('<i>Use /status followed by a watch number to see availability.</i>')
    return TelegramMessage('\n\n'.join(lines))


def booking_button(selection, url):
    if official_link(selection.platform, url):
        return [[{'text': f'Open {PLATFORMS[selection.platform]}', 'url': url}]]
    if selection.platform == 'bms' and url.startswith('https://seats.movie/'):
        return [[{'text': 'Open seats.movie', 'url': url}]]
    return []


def availability_message(heading, selection, result, checked, *, show_booking=True, show_page=0):
    lines = [heading, '', watch_summary(selection, result.show), '']
    variant = ' · '.join(escape(value) for value in (result.language, result.format) if value)
    if variant:
        lines.append(variant)
    if show_booking:
        lines.append(f'<b>Booking</b>  {BOOKING_STATUS[result.booking]}')
    if result.row == 'available':
        row_status = f'{seat_count(len(result.seats))} available' + (' together' if selection.adjacent else '')
    elif result.row == 'unknown':
        row_status = 'Availability unknown'
    elif result.booking == 'sold_out':
        row_status = 'No seats available'
    else:
        row_status = f'Fewer than {seat_count(selection.count)} available' + (' together' if selection.adjacent else '')
    lines.append(f'<b>Row {escape(selection.row)}</b>  {row_status}')
    if result.seats:
        labels = escape(', '.join(result.seats[:20]))
        suffix = ' …' if len(result.seats) > 20 else ''
        lines.append(f'<code>{labels}{suffix}</code>')
    if result.note:
        lines.extend(('', escape(result.note)))
    if show_booking and result.shows and result.booking != 'unknown':
        start = show_page * SHOWS_PER_PAGE
        shows = result.shows[start:start + SHOWS_PER_PAGE]
        page_label = f' · {start + 1}–{start + len(shows)} of {len(result.shows)}' if len(result.shows) > SHOWS_PER_PAGE else ''
        lines.extend(('', f'<b>Showtimes · IST{page_label}</b>'))
        for show in shows:
            variant = ' · '.join(escape(value) for value in (show.language, show.format) if value)
            if show.booking == 'sold_out':
                status = 'Sold out'
            elif show.booking == 'unknown':
                status = 'Booking unknown'
            elif show.row == 'unknown':
                status = 'Open · row unverified'
            else:
                status = f'{seat_count(len(show.seats))} available' + (' together' if selection.adjacent else '')
            lines.append(' · '.join(value for value in (escape(show.show), variant, status) if value))
    lines.extend(('', f'<i>Checked {checked:%d %b %Y · %H:%M IST}</i>'))
    return TelegramMessage('\n'.join(lines), booking_button(selection, result.url))
