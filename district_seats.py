import re
from collections import OrderedDict
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from bookmyshow import MAPS_PER_CHECK, categorized_row_inventory, nearby_seats
from ticket_sources import (DISTRICT_LISTING_NOTE, DISTRICT_VARIANT, IST, SourceError, city_slug, district_movie_link, district_page_url,
                            district_seat_link, district_seat_session, same_region)


SEAT_MAP_SOURCE = 'District seat map'
SEAT_NODES = '[data-seat][aria-label], [id="available-seat"][aria-label]'
SELECTED_SHOW = '[role="button"][aria-label^="selected "]'
LOCATION_BUTTON = '#master-header-extended > div > button'
SEAT_LABEL = re.compile(
    r'(available|unavailable)\s+seat,\s*class\s+([^,]+),\s*row\s+([A-Za-z0-9-]{1,16}),'
    r'\s*column\s+([0-9]+)(?:,\s*price\s+([0-9]+(?:\.[0-9]+)?))?\s*', re.I | re.ASCII,
)
SEAT_NUMBER = re.compile(r'[0-9]+[A-Za-z]?')
SHOW_CLOCK = re.compile(r'selected\s+([0-9]{1,2}):([0-9]{2})\s+(AM|PM)\b', re.I | re.ASCII)


def parse_layout(cells):
    rows, areas, positions = {}, {}, set()
    for description, printed_number in cells:
        match = SEAT_LABEL.fullmatch(description)
        if match is None:
            return None
        state, category, row, column, price = match.groups()
        row, category, column = row.upper(), category.strip(), int(column)
        area = category.casefold()
        if not category or (row, area, column) in positions:
            return None
        positions.add((row, area, column))
        areas[area] = {'area_id': area, 'name': category}
        available = state.casefold() == 'available'
        label = ''
        if available:
            number = printed_number.strip().upper()
            if number.startswith(row) and SEAT_NUMBER.fullmatch(number[len(row):]):
                label = number
            elif SEAT_NUMBER.fullmatch(number) and len(row + number) <= 16:
                label = row + number
            else:
                return None
        seats = rows.setdefault(row, [])
        seats.append({'label': label, 'column': column, 'area_id': area, 'sellable': available,
                      'status': 'available' if available else 'unavailable', 'price': float(price) if price else None})
    if not rows:
        return None
    return {'areas': list(areas.values()), 'rows': [{'label': row, 'seats': seats} for row, seats in rows.items()]}


def is_selected_show(label, clock):
    match = SHOW_CLOCK.match(label or '')
    if not match:
        return False
    hour, minute, meridiem = match.groups()
    hour = int(hour)
    return 1 <= hour <= 12 and f'{hour % 12 + (12 if meridiem.upper() == "PM" else 0):02d}:{minute}' == clock


class DistrictSeatMaps:
    def __init__(self, channel='chromium'):
        self.channel = channel
        self.entries = OrderedDict()
        self.contexts = OrderedDict()
        self.playwright = None
        self.browser = None
        self.retry_at = 0
        self.retry_note = ''

    def close(self):
        if self.playwright is not None:
            with suppress(Exception):
                self.playwright.stop()
        self.playwright = self.browser = None
        self.contexts.clear()

    def pause(self, message, seconds):
        self.retry_at = monotonic() + seconds
        self.retry_note = message
        return SourceError(message)

    def start_browser(self):
        if self.browser is not None and self.browser.is_connected():
            return
        self.close()
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            raise self.pause('Install Playwright and Chromium to check District seats.', 300) from None
        try:
            self.playwright = sync_playwright().start()
            self.browser = self.playwright.chromium.launch(channel=self.channel, timeout=10000)
        except (Error, OSError):
            self.close()
            raise self.pause('The District seat browser could not start. Check the configured Playwright browser.', 300) from None

    def read(self, selection, show):
        date = selection.date
        url = district_seat_link(show.url, date)
        if not url or district_seat_session(url) != show.key:
            raise SourceError('District did not publish a seat-map link for this session.')
        if parse_qs(urlsplit(url).query).get('fromdate') != [date]:
            raise SourceError('The District seat-map link has a different booking date.')
        key = (show.key, date)
        tick = monotonic()
        cached = self.entries.get(key)
        if cached is not None and tick - cached[0] < 45:
            self.entries.move_to_end(key)
            if isinstance(cached[1], SourceError):
                raise cached[1]
            return cached[1]
        if tick < self.retry_at:
            raise SourceError(self.retry_note)

        try:
            layout = self.read_page(url, selection, show)
        except SourceError as error:
            layout = error
        self.entries[key] = (monotonic(), layout)
        self.entries.move_to_end(key)
        if len(self.entries) > 96:
            self.entries.popitem(last=False)
        if isinstance(layout, SourceError):
            raise layout
        return layout

    def navigate(self, page, url):
        response = page.goto(url, wait_until='domcontentloaded', timeout=10000)
        if response and response.status in (403, 429):
            retry_after = response.headers.get('retry-after', '')
            seconds = int(retry_after) if re.fullmatch(r'[0-9]{1,9}', retry_after) else 0
            raise self.pause('District asked the seat browser to wait before checking again.', max(300, seconds))
        if response and not response.ok:
            raise SourceError('District could not load the booking page for this session.')

    def select_region(self, page, selection, seat_url):
        if not district_movie_link(selection.url, selection.listing_city):
            raise SourceError('District did not publish a movie page for this booking region.')
        variant = urlsplit(seat_url).path.rstrip('/').rsplit('/', 1)[-1]
        self.navigate(page, district_page_url(selection, variant if DISTRICT_VARIANT.fullmatch(variant) else ''))
        region = selection.listing_city
        chooser = page.locator(LOCATION_BUTTON).first
        address = chooser.inner_text(timeout=5000).splitlines()
        if address and any(same_region('district', part, region) for part in address[-1].split(',')):
            return

        chooser.click(timeout=5000)
        dialog = page.get_by_role('dialog')
        dialog.get_by_placeholder('Search city, area or locality').fill(region, timeout=5000)
        names = dialog.get_by_role('button', name=re.compile(rf'^{re.escape(region)}(?:\s|$)', re.I))
        names.first.wait_for(state='visible', timeout=5000)
        matches = [button for button in names.all() if same_region('district', button.inner_text().split('\n', 1)[0], region)]
        if len(matches) != 1:
            raise SourceError('District did not verify a unique result for this booking region.')
        matches[0].click(timeout=5000)
        dialog.wait_for(state='hidden', timeout=5000)

    def read_page(self, url, selection, show):
        self.start_browser()
        from playwright.sync_api import Error

        date = selection.date
        region = city_slug('district', selection.listing_city)
        context = self.contexts.get(region)
        new_context = context is None
        page = None
        try:
            if new_context:
                context = self.browser.new_context(locale='en-IN', timezone_id='Asia/Kolkata', accept_downloads=False)
            page = context.new_page()
            if new_context:
                try:
                    self.select_region(page, selection, url)
                except Error:
                    raise SourceError('The District browser could not select the watch’s booking region.') from None
                self.contexts[region] = context
                if len(self.contexts) > 4:
                    _, expired = self.contexts.popitem(last=False)
                    expired.close()
            self.contexts.move_to_end(region)
            self.navigate(page, url)
            closed = page.get_by_text('Sorry! Booking is now closed', exact=True)
            page.locator(SEAT_NODES).first.or_(closed).first.wait_for(state='visible', timeout=9000)
            if closed.is_visible():
                raise SourceError('District reported that the seat-selection window is closed.')
            label, cells = page.evaluate('''([showSelector, seatSelector]) => [
                document.querySelector(showSelector)?.getAttribute('aria-label'),
                Array.from(document.querySelectorAll(seatSelector))
                    .filter(node => node.getClientRects().length > 0)
                    .map(node => [node.getAttribute('aria-label'), node.textContent])
            ]''', [SELECTED_SHOW, SEAT_NODES])
            if (district_seat_session(page.url) != show.key or parse_qs(urlsplit(page.url).query).get('fromdate') != [date]
                    or not is_selected_show(label, show.show)):
                raise SourceError('District did not verify the selected session on its seat map.')
            layout = parse_layout(cells)
            if layout is None:
                raise SourceError('District did not publish a readable seat map for this session.')
            return layout, datetime.now(IST)
        except Error:
            raise SourceError('The District seat map did not finish loading.') from None
        finally:
            if page is not None:
                with suppress(Error):
                    page.close()
            if new_context and context is not None and region not in self.contexts:
                with suppress(Error):
                    context.close()

    def check(self, selection, result, previous, offset, interval):
        open_shows = tuple(show for show in result.shows if show.booking == 'open')
        if not open_shows:
            return result

        rounds = (len(open_shows) + MAPS_PER_CHECK - 1) // MAPS_PER_CHECK
        cutoff = datetime.now(IST) - timedelta(seconds=min(20 * 60, max(120, (rounds + 1) * interval)))
        prior = {show.key: show for show in previous if show.booking == 'open' and show.checked_at
                 and datetime.fromisoformat(show.checked_at) >= cutoff}
        checked = {show.key: prior.get(show.key, replace(show, note='The District seat map is queued for a later check.'))
                   for show in open_shows}
        start = offset % len(open_shows)
        rotated = open_shows[start:] + open_shows[:start]
        for show in rotated[:MAPS_PER_CHECK]:
            try:
                layout, checked_at = self.read(selection, show)
            except SourceError as error:
                checked[show.key] = replace(show, note=str(error))
                continue
            row, seats, note, category, rows = categorized_row_inventory(layout, selection)
            alternatives, alternatives_checked = (), False
            if selection.nearby_rows and row != 'unknown':
                alternatives, alternatives_checked = nearby_seats(rows, selection) if row == 'unavailable' else ((), True)
            checked[show.key] = replace(show, row=row, seats=seats, note=note, checked_at=checked_at.isoformat(),
                                        seat_category=category, category_checked=True, alternatives=alternatives,
                                        alternatives_checked=alternatives_checked)

        shows = tuple(checked.get(show.key, show) for show in result.shows)
        rank = {'available': 2, 'unknown': 1, 'unavailable': 0}
        best = max(checked.values(), key=lambda item: (rank[item.row], bool(item.alternatives), len(item.seats)))
        listing_note = result.note.removeprefix(DISTRICT_LISTING_NOTE).strip()
        note = ' '.join(part for part in (best.note, listing_note) if part)
        return replace(result, source=SEAT_MAP_SOURCE, shows=shows, row=best.row, show=best.show, seats=best.seats,
                       url=best.url, note=note, language=best.language, format=best.format, screen=best.screen,
                       seat_category=best.seat_category, alternatives=best.alternatives,
                       alternatives_checked=best.alternatives_checked)
