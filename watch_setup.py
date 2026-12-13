import re
from datetime import date, datetime, timedelta

from bookmyshow import cinema_link
from ticket_sources import IST, PLATFORMS, Selection, district_movie_link, official_link


WATCH_FIELDS = ('platform', 'movie', 'city', 'theatre', 'date', 'url', 'time', 'row', 'count')
COMMAND_FIELDS = ('platform', 'movie', 'city', 'theatre', 'date', 'time', 'row', 'count', 'url')
WATCH_CHOICES = {
    'platform': (('BookMyShow', 'bms'), ('District', 'district')),
    'date': (('Today', 'today'), ('Tomorrow', 'tomorrow')),
    'time': (('Any showtime', '*'),),
    'url': (('Skip link', 'skip'),),
    'review': (('Save watch', 'save'),),
    'booking_region': (('Use my locality', 'use-locality'),),
    'language': (('Any language', 'any'), ('Telugu', 'telugu'), ('English', 'english'), ('Hindi', 'hindi'),
                 ('Tamil', 'tamil'), ('Malayalam', 'malayalam'), ('Kannada', 'kannada')),
    'format': (('Any format', 'any'), ('2D', '2d'), ('3D', '3d'), ('IMAX', 'imax'), ('IMAX 3D', 'imax-3d'),
               ('4DX', '4dx'), ('Dolby Cinema', 'dolby-cinema')),
    'adjacent': (('Seats together', 'together'), ('Any seats in the row', 'separate')),
}
WATCH_PREFERENCES = (('Language', 'language'), ('Format', 'format'), ('Adjacent seats', 'adjacent'))
WATCH_EDITS = (('Movie', 'movie'), ('City', 'city'), ('Theatre', 'theatre'), ('Booking region', 'booking_region'),
               ('Date', 'date'), ('Showtime', 'time'), ('Seat row', 'row'), ('Seat count', 'count')) + WATCH_PREFERENCES


def watch_choices(field, answers, feeds):
    if field == 'url' and answers['platform'] not in feeds:
        return ()
    if field == 'booking_region' and not answers.get('booking_region'):
        return ()
    return WATCH_CHOICES.get(field, ())


def next_watch_field(answers):
    return next((field for field in WATCH_FIELDS if field not in answers), 'review')


def parse_answer(field, value, answers, today):
    value = value.strip()
    if field == 'platform':
        platform = ''.join(value.lower().split())
        if platform in ('bms', 'bookmyshow'):
            return 'bms'
        if platform in ('district', 'districtbyzomato'):
            return 'district'
        raise ValueError('Choose BookMyShow or District.')
    if field in ('movie', 'city', 'theatre', 'booking_region'):
        if not value or len(value) > 150 or '\n' in value or '\r' in value:
            labels = {'movie': 'movie title', 'city': 'city, town or village', 'theatre': 'full theatre name',
                      'booking_region': 'booking region shown on the listing'}
            raise ValueError(f'Enter the {labels[field]}, up to 150 characters.')
        return value
    if field == 'date':
        day = value.casefold()
        if day in ('today', 'tomorrow'):
            return (today + timedelta(days=day == 'tomorrow')).isoformat()
        if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
            raise ValueError('Enter the date as YYYY-MM-DD or choose Today or Tomorrow.')
        try:
            show_date = date.fromisoformat(value)
        except ValueError:
            raise ValueError('Enter a valid show date.') from None
        if show_date < today:
            raise ValueError('Choose today or a future date in IST.')
        return value
    if field == 'time':
        if value.casefold() in ('*', 'any', 'any showtime'):
            return '*'
        if re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value):
            return value
        twelve_hour = re.fullmatch(r'(0?[1-9]|1[0-2]):([0-5][0-9])\s*(am|pm)', value, flags=re.I)
        if twelve_hour:
            hours, minutes, period = twelve_hour.groups()
            return f'{int(hours) % 12 + (12 if period.lower() == "pm" else 0):02}:{minutes}'
        raise ValueError('Enter a 24-hour time like 19:30, or choose Any showtime.')
    if field == 'row':
        if not re.fullmatch(r'[A-Za-z0-9-]{1,16}', value):
            raise ValueError('Enter just the row label, such as H or AA.')
        return value.upper()
    if field == 'count':
        if not re.fullmatch(r'(?:[1-9]|10)', value):
            raise ValueError('Enter a seat count from 1 to 10.')
        return int(value)
    if field in ('language', 'format'):
        if value.casefold() in ('any', 'any language', 'any format', '*'):
            return ''
        if not value or len(value) > 40 or '\n' in value or '\r' in value:
            raise ValueError(f'Enter a {field} up to 40 characters, or choose Any.')
        return value.title() if field == 'language' else value.replace('-', ' ').upper()
    if field == 'adjacent':
        if value.casefold() in ('together', 'yes', 'adjacent', 'seats together'):
            return True
        if value.casefold() in ('separate', 'no', 'any', 'any seats'):
            return False
        raise ValueError('Choose Seats together or Any seats in the row.')

    platform = answers['platform']
    if value and not official_link(platform, value):
        if platform == 'bms' and cinema_link(value, answers.get('booking_region') or answers['city']):
            return value
        raise ValueError(f'Enter a valid link for {PLATFORMS[platform]} in the city you chose or its booking region.')
    return value


def parse_watch(argument, today):
    parts = argument.split('|')
    if len(parts) == len(COMMAND_FIELDS) - 1:
        parts.append('')
    if len(parts) != len(COMMAND_FIELDS):
        raise ValueError('Send /watch on its own to start the guided setup.')
    answers = {}
    for field, value in zip(COMMAND_FIELDS, parts):
        answers[field] = parse_answer(field, value, answers, today)
    return Selection(**answers)


def check_watch_source(platform, city, url, feeds):
    if not url or platform in feeds:
        return
    if platform == 'bms' and not cinema_link(url, city):
        raise ValueError('Paste the seats.movie cinema page for the city you chose or its booking region.')
    if platform == 'district' and not district_movie_link(url, city):
        raise ValueError('Paste the District movie page for the city you chose or its booking region.')


def time_in_future(show_date, show_time, now):
    return datetime.fromisoformat(f'{show_date}T{show_time}').replace(tzinfo=IST) > now


def expiry(selection, now):
    if selection.time == '*':
        return selection.date < now.date().isoformat()
    return not time_in_future(selection.date, selection.time, now)
