from calendar import Calendar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from hashlib import sha256
from html import escape

from .providers.ticket_sources import ANY_ROW, IST, PLATFORMS, Selection, city_slug, district_seat_link, match_key, official_link
from .watch_setup import ANY_SEAT_LABEL, WATCH_FIELDS, next_watch_field, time_in_future, watch_choices, watch_edit_choices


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
class WatchPickerRequest:
    nonce: str
    selection: Selection
    page: int = 0
    choice: str = ''
    error: str = ''
    field: str = 'seat_category'


@dataclass(frozen=True)
class ListingRequest:
    nonce: str
    answers: dict
    supplied: str = ''
    choice: str = ''
    message_id: int | None = None
    browse_page: int | None = None


@dataclass(frozen=True)
class MovieRequest:
    nonce: str
    answers: dict
    page: int = 0
    choice: str = ''


@dataclass(frozen=True)
class TheatreRequest:
    nonce: str
    answers: dict
    page: int = 0
    choice: str = ''
    error: str = ''


HELP = TelegramMessage(
    '🎟 <b>Movie Ticket Watch</b>\n'
    'Get an alert when tickets open or enough seats are available.\n\n'
    '<b>Add a watch</b>\n'
    '/watch  ·  Answer one question at a time or paste a show link\n'
    '/cancel  ·  Discard an unfinished watch\n\n'
    '<b>Manage watches</b>\n'
    '/list  ·  View your watches\n'
    '/status 1  ·  See availability, edit or pause watch #1\n'
    '/stop 1  ·  Remove watch #1\n'
    '/clear  ·  Delete recent messages in this chat',
)

WATCH_QUESTIONS = {
    'platform': ('Which platform should I check?', 'You can also paste a BookMyShow or District seat-selection link.'),
    'movie': ('What is the movie title?', ''),
    'city': ('Which city, town or village?', 'Enter the locality where you want to watch.'),
    'booking_region': ('Which booking region lists this theatre?',
                       'Enter the city or region shown on the booking site. Your watch still shows your locality.'),
    'theatre': ('Which theatre?', 'Enter the full name as it appears on the listing.'),
    'row': ('Which seat row?', 'Choose any seat or enter a row label such as <code>H</code> or <code>AA</code>.'),
    'count': ('How many seats?', 'Enter a number from 1 to 10.'),
    'language': ('Which language?', 'Type any language as it appears on the listing, or choose an option below.'),
    'format': ('Which format?', 'Choose an option or type a format.'),
    'adjacent': ('Should the seats be together?', 'Seats together uses verified positions in the seat map.'),
    'nearby_rows': ('Which nearby rows should I suggest?', 'Enter <code>H-K</code> or <code>H, I, K</code>. Send <code>Off</code> to disable.'),
    'alert_mode': ('Which alerts should I send?', 'Seat alerts include preferred seats and any nearby rows you opt into.'),
    'max_seat_price': ('What is your maximum price per seat?', 'Enter a whole rupee amount such as <code>250</code>. The bot uses published seat prices.'),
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


def row_label(selection):
    return ANY_SEAT_LABEL if selection.any_row else f'Row {selection.row}'


def watch_summary(selection, show_time='', *, preview_region=False):
    day = date.fromisoformat(selection.date).strftime('%a, %d %b %Y')
    time = show_time or selection.time
    slot = ('Linked session' if selection.session_id else 'Any show') if time == '*' else f'{time} IST'
    slug = city_slug(selection.platform, selection.listing_city)
    known = {'vizag-visakhapatnam': 'Vizag (Visakhapatnam)', 'national-capital-region-ncr': 'Delhi NCR',
             'delhi-ncr': 'Delhi NCR'}
    region_name = known.get(slug, slug.replace('-', ' ').title())
    region = (f'\nBooking region · {escape(region_name)}' if region_name and (preview_region or selection.booking_region
              or match_key(region_name) != match_key(selection.city)) else '')
    screen = f'\nScreen · {escape(selection.screen)}' if selection.screen else ''
    return (f'<b>{escape(selection.movie)}</b>\n'
            f'{PLATFORMS[selection.platform]} · {escape(selection.city)}\n'
            f'{escape(selection.theatre)}{region}{screen}\n\n'
            f'📅 {day} · {slot}')


def watch_preferences(selection):
    options = [option for option in (selection.language, selection.format, 'Seats together' if selection.adjacent else '')
               if option]
    if selection.nearby_rows:
        options.append('Nearby rows ' + ', '.join(selection.nearby_rows))
    if selection.seat_category:
        options.insert(0, 'Seat category ' + selection.seat_category)
    if selection.alert_mode != 'both':
        options.append('Booking alerts only' if selection.alert_mode == 'booking' else 'Seat alerts only')
    if selection.max_seat_price is not None:
        options.append(f'Up to ₹{selection.max_seat_price:,} per seat')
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


def movie_picker(request, movies=(), *, error='', manual=False):
    nonce, answers = request.nonce, request.answers
    city = escape(answers.get('booking_region') or answers['city'])
    platform = PLATFORMS[answers['platform']]
    step = WATCH_FIELDS.index('movie') + 1
    text = f'<i>New watch · {step} of {len(WATCH_FIELDS) - 1}</i>\n\n<b>Which movie in {city}?</b>\n{platform}'
    keyboard = []
    if manual:
        text += '\nType the movie title as it appears on the booking site.'
        keyboard.append([watch_button(nonce, 'Browse movies', 'movies-0')])
    elif movies:
        size = 8
        page = min(request.page, (len(movies) - 1) // size)
        start = page * size
        end = min(start + size, len(movies))
        text += f' · {start + 1}–{end} of {len(movies)} movies'
        for movie in movies[start:end]:
            label = movie.name if len(movie.name) <= 58 else movie.name[:57] + '…'
            keyboard.append([watch_button(nonce, label, f'movie-{movie.code}')])
        navigation = []
        if page:
            navigation.append(watch_button(nonce, '‹ Previous', f'movies-{page - 1}'))
        if end < len(movies):
            navigation.append(watch_button(nonce, 'Next ›', f'movies-{page + 1}'))
        if navigation:
            keyboard.append(navigation)
    else:
        if not error:
            text += '\nNo published movies were found for this locality.'
        text += '\nSearch the booking region for your cinema or type the movie title.'
        keyboard.append([watch_button(nonce, 'Try again', 'movies-0')])
    if answers.get('booking_region') and match_key(answers['booking_region']) != match_key(answers['city']):
        text += f'\nYour locality · {escape(answers["city"])}'
    if not manual:
        keyboard.append([watch_button(nonce, 'Type movie name', 'movie-manual')])
    keyboard.append([watch_button(nonce, 'Search another booking region', 'movie-region')])
    keyboard.append([watch_button(nonce, 'Back', 'back'), watch_button(nonce, 'Cancel', 'cancel')])
    if error:
        text = f'⚠️ {escape(error)}\n\n{text}'
    return TelegramMessage(text, keyboard)


def theatre_picker(request, theatres=(), *, error='', manual=False):
    nonce, answers = request.nonce, request.answers
    region = escape(answers.get('booking_region') or answers['city'])
    heading = f'<b>Which theatre in {region}?</b>'
    keyboard = []
    if manual:
        text = heading + '\nType the theatre name as it appears on the booking site.'
        keyboard.append([watch_button(nonce, 'Browse theatres', 'theatres-0')])
    elif theatres:
        size = 8
        page = min(request.page, (len(theatres) - 1) // size)
        start = page * size
        end = min(start + size, len(theatres))
        text = heading + f'\nChoose a theatre · {start + 1}–{end} of {len(theatres)}'
        if any(match_key(answers.get('movie', '')) in {match_key(title) for title in theatre.movies} for theatre in theatres):
            text += '\nTheatres listing your movie appear first.'
        for theatre in theatres[start:end]:
            label = theatre.name if len(theatre.name) <= 58 else theatre.name[:57] + '…'
            keyboard.append([watch_button(nonce, label, f'theatre-{theatre.code}')])
        navigation = []
        if page:
            navigation.append(watch_button(nonce, '‹ Previous', f'theatres-{page - 1}'))
        if end < len(theatres):
            navigation.append(watch_button(nonce, 'Next ›', f'theatres-{page + 1}'))
        if navigation:
            keyboard.append(navigation)
        keyboard.append([watch_button(nonce, 'Type theatre name', 'theatre-manual')])
    else:
        text = heading + '\nNo published theatres were found for this city. Type the theatre name to continue.'
        keyboard.append([watch_button(nonce, 'Try again', 'theatres-0')])
    keyboard.append([watch_button(nonce, 'Back', 'back'), watch_button(nonce, 'Cancel', 'cancel')])
    if error or request.error:
        text = f'⚠️ {escape(error or request.error)}\n\n{text}'
    return TelegramMessage(text, keyboard)


def showtime_request(answers, nonce, page=0, error=''):
    selection = Selection(**(answers | {'time': '*', 'row': '', 'count': 1}))
    return ShowtimeRequest(nonce, selection, page, error)


def watch_picker_request(answers, nonce, field, page=0, choice='', error=''):
    selection = Selection(**({'row': '', 'count': 1, 'url': '', 'time': '*'} | answers))
    return WatchPickerRequest(nonce, selection, page, choice, error, field)


def category_choice(name):
    return sha256(name.encode('utf-8')).hexdigest()[:20]


def watch_picker(request, names, error='', details=()):
    page_size = 8
    page = min(request.page, max(0, (len(names) - 1) // page_size))
    start = page * page_size
    nonce = request.nonce
    keyboard = [[watch_button(nonce, name if len(name) <= 58 else name[:57] + '…', f'option-{category_choice(name)}')]
                for name in names[start:start + page_size]]
    navigation = []
    if page:
        navigation.append(watch_button(nonce, '‹ Previous', f'options-{page - 1}'))
    if start + page_size < len(names):
        navigation.append(watch_button(nonce, 'Next ›', f'options-{page + 1}'))
    if navigation:
        keyboard.append(navigation)
    if request.field == 'seat_category':
        keyboard.append([watch_button(nonce, 'Any category', 'any')])
    if request.field == 'screen':
        keyboard.append([watch_button(nonce, 'All matching screens', 'any')])
    if request.field == 'row':
        keyboard.append([watch_button(nonce, ANY_SEAT_LABEL, ANY_ROW)])
    keyboard.append([watch_button(nonce, 'Back', 'back'), watch_button(nonce, 'Cancel', 'cancel')])
    title, noun = {'seat_category': ('Which seat category?', 'category'), 'screen': ('Which screen?', 'screen'),
                   'row': ('Which seat row?', 'row')}[request.field]
    text = f'<b>{title}</b>\n'
    text += (f'Choose a published {noun} or type its label.' if names
             else f'No {noun} labels are available yet. You can type the label from the booking page.')
    if request.field == 'row' and request.selection.seat_category:
        text += f'\nCategory · {escape(request.selection.seat_category)}'
    if request.field == 'row' and request.selection.screen:
        text += f'\nScreen · {escape(request.selection.screen)}'
    if request.field == 'seat_category' and request.selection.time == '*' and names:
        text += '\nCategories can vary by show.'
    if request.field == 'screen' and details:
        text += '\n\n' + '\n'.join(escape(item) for item in details)
    if error or request.error:
        text = f'⚠️ {escape(error or request.error)}\n\n{text}'
    return TelegramMessage(text, keyboard)


def time_picker(nonce, times, page, *, lookup_failed=False, error='', linked=False, screen=''):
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
    keyboard.append([watch_button(nonce, 'Use linked session' if linked else 'Any showtime', '*'),
                     watch_button(nonce, 'Pick a time', 'hours')])
    if not linked:
        keyboard.append([watch_button(nonce, 'Choose screen', 'pick-screen')])
    keyboard.append([watch_button(nonce, 'Back', 'back'), watch_button(nonce, 'Cancel', 'cancel')])
    if times:
        detail = 'Published showtimes · 24-hour time · IST'
    elif lookup_failed:
        detail = 'The listing is temporarily unavailable. You can still pick a time.'
    else:
        detail = 'No showtimes found for this selection yet. You can still pick a time.'
    if screen:
        detail += f'\nScreen · {escape(screen)}'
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
    steps = tuple(step for step in WATCH_FIELDS if step != 'url')
    field = next_watch_field(answers)
    if field == 'movie' and not answers.get('source_link'):
        request = MovieRequest(nonce, answers)
        return movie_picker(request, error=error, manual=True) if error else request
    if field == 'theatre':
        return TheatreRequest(nonce, answers, error=error)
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
        text = (f'<b>Review your watch</b>\n\n{watch_summary(selection, preview_region=True)}\n'
                f'💺 {escape(row_label(selection))} · {seat_count(selection.count)} requested{watch_preferences(selection)}')
        if selection.session_id:
            text += ('\n<i>Showtime verified from the linked session.</i>' if selection.link_verified
                     else '\n<i>The linked session is awaiting source verification.</i>')
        keyboard.append([watch_button(nonce, 'Preferences', 'preferences')])
    else:
        question, detail = WATCH_QUESTIONS[field]
        text = f'<i>New watch · {steps.index(field) + 1} of {len(steps)}</i>\n\n<b>{question}</b>'
        if detail:
            text += f'\n{detail}'
        if field == 'row':
            if answers.get('seat_category'):
                text += f'\nSeat category · {escape(answers["seat_category"])}'
            keyboard.append([watch_button(nonce, 'Choose seat category', 'seat-category'),
                             watch_button(nonce, 'Browse rows', 'pick-row')])
            if not answers.get('session_id'):
                keyboard.append([watch_button(nonce, 'Choose screen', 'pick-screen')])
    controls = [watch_button(nonce, 'Cancel', 'cancel')]
    if any(step in answers for step in steps):
        controls.insert(0, watch_button(nonce, 'Back', 'back'))
    keyboard.append(controls)
    if error:
        text = f'⚠️ {escape(error)}\n\n{text}'
    return TelegramMessage(text, keyboard)


def watch_edit_prompt(answers, nonce, field, editing, error=''):
    if field == 'theatre':
        return TheatreRequest(nonce, answers, error=error)
    if field == 'date':
        today = datetime.now(IST).date()
        return watch_calendar(nonce, today.replace(day=1), today, error)
    if field == 'time':
        return showtime_request(answers, nonce, error=error)
    if field in ('seat_category', 'screen', 'row-picker'):
        return watch_picker_request(answers, nonce, 'row' if field == 'row-picker' else field, error=error)
    keyboard = []
    if field in ('options', 'seat-options'):
        selection = Selection(**answers)
        actions = watch_edit_choices(field, answers, editing)
        buttons = [watch_button(nonce, label, f'edit-{option}') for label, option in actions]
        keyboard = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
        keyboard.append([watch_button(nonce, 'Review', 'review-draft')])
        text = ('<b>Edit watch</b>' if editing else '<b>Watch preferences</b>')
        text += (f'\n\n{watch_summary(selection)}\n'
                 f'💺 {escape(row_label(selection))} · {seat_count(selection.count)} requested{watch_preferences(selection)}')
    else:
        question, detail = WATCH_QUESTIONS[field]
        if field == 'booking_region' and next_watch_field(answers) == 'movie':
            question = 'Which booking region should I search for movies?'
            detail = ('Enter the nearby city or town where the platform lists your cinema. '
                      f'Your watch will still show {escape(answers["city"])} as your locality.')
        text = f'<b>{question}</b>' + (f'\n{detail}' if detail else '')
        buttons = [watch_button(nonce, label, value) for label, value in watch_choices(field, answers, {})]
        keyboard = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
        if field == 'row':
            keyboard.append([watch_button(nonce, 'Browse rows', 'pick-row')])
        keyboard.append([watch_button(nonce, 'Back', 'back')])
    keyboard.append([watch_button(nonce, 'Cancel', 'cancel')])
    if error:
        text = f'⚠️ {escape(error)}\n\n{text}'
    return TelegramMessage(text, keyboard)


SHOWS_PER_PAGE = 10


def manage_watch(message, watch_id, paused, page=0, page_count=1):
    action = {'text': 'Resume' if paused else 'Pause', 'callback_data': f'manage:{watch_id}:{"resume" if paused else "pause"}'}
    edit = {'text': 'Edit', 'callback_data': f'manage:{watch_id}:edit'}
    seats = {'text': 'Change seats', 'callback_data': f'manage:{watch_id}:seats'}
    keyboard = list(message.keyboard)
    navigation = []
    if page:
        navigation.append({'text': '‹ Earlier shows', 'callback_data': f'manage:{watch_id}:shows-{page - 1}'})
    if page + 1 < page_count:
        navigation.append({'text': 'Later shows ›', 'callback_data': f'manage:{watch_id}:shows-{page + 1}'})
    if navigation:
        keyboard.append(navigation)
    return TelegramMessage(message.text, [*keyboard, [edit, seats, action]])


def watch_saved(watch_number, selection, updated=False):
    action = 'updated' if updated else 'saved'
    return TelegramMessage(
        f'✅ <b>Watch #{watch_number} {action}</b>\n\n{watch_summary(selection)}\n'
        f'💺 {escape(row_label(selection))} · {seat_count(selection.count)} requested{watch_preferences(selection)}\n\n'
        f'<i>See the latest check with /status {watch_number}</i>',
    )


def watch_list(watches, page=0):
    page_size = 8
    page_count = max(1, (len(watches) + page_size - 1) // page_size)
    page = min(page, page_count - 1)
    label = f' · Page {page + 1} of {page_count}' if page_count > 1 else ''
    lines = [f'<b>Active watches ({len(watches)}){label}</b>']
    buttons = []
    for watch_id, watch_number, selection, paused in watches[page * page_size:(page + 1) * page_size]:
        title = selection.movie if len(selection.movie) <= 58 else selection.movie[:57] + '…'
        theatre = selection.theatre if len(selection.theatre) <= 45 else selection.theatre[:44] + '…'
        date_label = date.fromisoformat(selection.date).strftime('%d %b %Y')
        show = 'Any show' if selection.time == '*' else f'{selection.time} IST'
        state = ' · Paused' if paused else ''
        lines.append(f'<b>#{watch_number} · {escape(title)}{state}</b>\n'
                     f'{PLATFORMS[selection.platform]} · {escape(theatre)}\n'
                     f'{date_label} · {show} · {escape(row_label(selection))}')
        buttons.append({'text': f'Watch #{watch_number}', 'callback_data': f'manage:{watch_id}:status'})
    keyboard = [buttons[index:index + 4] for index in range(0, len(buttons), 4)]
    navigation = []
    if page:
        navigation.append({'text': '‹ Previous watches', 'callback_data': f'list:{page - 1}'})
    if page + 1 < page_count:
        navigation.append({'text': 'More watches ›', 'callback_data': f'list:{page + 1}'})
    if navigation:
        keyboard.append(navigation)
    return TelegramMessage('\n\n'.join(lines), keyboard)


def booking_button(selection, url):
    if selection.platform == 'district':
        seat_link = district_seat_link(url, selection.date)
        if seat_link:
            return [[{'text': 'Open District seat map', 'url': seat_link}]]
    if official_link(selection.platform, url):
        return [[{'text': 'Open booking', 'url': url}]]
    if selection.platform == 'bms' and url.startswith('https://seats.movie/'):
        return [[{'text': 'Open seats.movie', 'url': url}]]
    return []


def availability_message(heading, selection, result, checked, *, show_booking=True, show_page=0):
    lines = [heading, '', watch_summary(selection, result.show), '']
    variant = ' · '.join(escape(value) for value in (result.language, result.format) if value)
    if variant:
        lines.append(variant)
    if result.screen and result.screen != selection.screen:
        lines.append(f'Screen · {escape(result.screen)}')
    if show_booking:
        if result.found is not None:
            lines.append(f'<b>Show</b>  {"Found" if result.found else "Unconfirmed by the source"}')
        elif result.booking == 'unknown':
            lines.append('<b>Show</b>  Verification unavailable')
        lines.append(f'<b>Booking</b>  {BOOKING_STATUS[result.booking]}')
        if result.previous_booking:
            lines.append(f'Last confirmed booking status · {BOOKING_STATUS[result.previous_booking]}')
    if result.row == 'available':
        row_status = f'{seat_count(len(result.seats))} available' + (' together' if selection.adjacent else '')
    elif result.row == 'unknown':
        row_status = 'Availability unknown'
    elif result.booking == 'sold_out':
        row_status = 'No seats available'
    else:
        row_status = f'Fewer than {seat_count(selection.count)} available' + (' together' if selection.adjacent else '')
    category = result.seat_category or selection.seat_category
    section = f' · {escape(category)}' if category else ''
    lines.append(f'<b>{escape(row_label(selection))}{section}</b>  {row_status}')
    if result.seats:
        labels = escape(', '.join(result.seats[:20]))
        suffix = ' …' if len(result.seats) > 20 else ''
        lines.append(f'<code>{labels}{suffix}</code>')
    if result.alternatives:
        lines.append('<b>Nearby options</b>')
        for group in result.alternatives:
            price = f' · ₹{group.price:,.2f} total' if group.price is not None else ''
            section = f' · {escape(group.category)}' if group.category else ''
            lines.append(f'Row {escape(group.row)}{section} · <code>{escape(", ".join(group.seats))}</code>{price}')
    if result.note:
        lines.extend(('', escape(result.note)))
    if show_booking and result.shows:
        open_shows = tuple(show for show in result.shows if show.booking == 'open')
        if result.source.startswith(('seats.movie', 'District seat map')) and open_shows and result.booking != 'unknown':
            checked_maps = sum(bool(show.category_checked) for show in open_shows)
            lines.append(f'Seat maps checked · {checked_maps} of {len(open_shows)} bookable shows')
        start = show_page * SHOWS_PER_PAGE
        shows = result.shows[start:start + SHOWS_PER_PAGE]
        page_label = f' · {start + 1}–{start + len(shows)} of {len(result.shows)}' if len(result.shows) > SHOWS_PER_PAGE else ''
        label = 'Last known showtimes' if result.booking == 'unknown' else 'Showtimes'
        lines.extend(('', f'<b>{label} · IST{page_label}</b>'))
        for show in shows:
            variant = ' · '.join(escape(value[:42]) for value in (show.screen, show.language, show.format, show.seat_category) if value)
            if show.booking == 'sold_out':
                status = 'Sold out'
            elif show.booking == 'unknown':
                status = 'Booking unknown'
            elif show.row == 'unknown':
                status = 'Open · seats unverified' if selection.any_row else 'Open · row unverified'
            else:
                status = f'{seat_count(len(show.seats))} available' + (' together' if selection.adjacent else '')
            lines.append(' · '.join(value for value in (escape(show.show), variant, status) if value))
            if show.row == 'available' and show.seats and show.url != result.url:
                labels = escape(', '.join(show.seats[:6]))
                lines.append(f'  <code>{labels}{" …" if len(show.seats) > 6 else ""}</code>')
            if show.note and show.row != 'available':
                detail = show.note if len(show.note) <= 88 else show.note[:87] + '…'
                lines.append(f'  <i>{escape(detail)}</i>')
    lines.extend(('', f'<i>Checked {checked:%d %b %Y · %H:%M IST}</i>'))
    if result.source:
        lines.append(f'<i>Source · {escape(result.source)}</i>')
    if show_booking and result.verified_at:
        verified = datetime.fromisoformat(result.verified_at)
        lines.append(f'<i>Last verified {verified:%d %b %Y · %H:%M IST}</i>')
    return TelegramMessage('\n'.join(lines), booking_button(selection, result.url))
