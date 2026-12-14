from dataclasses import dataclass, replace
from datetime import datetime

from .providers.ticket_sources import IST, ShowAvailability


KNOWN_ROW_STATES = ('available', 'unavailable')


@dataclass(frozen=True)
class AlertHistory:
    booking_alert: bool
    row_alert: bool
    last_known_row: str | None
    known_shows: dict[str, tuple[str, str, bool]]
    session_bookings: dict[str, str]
    nearby_history: dict[str, bool]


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


def evaluate_alerts(selection, previous, history, result, now):
    """Return the updated availability, alert history, and notification targets."""
    bookings = history.session_bookings.copy()
    legacy_booking = not bookings and bool(history.booking_alert)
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
    booking_alert = result.booking == 'open' and (not history.booking_alert or bool(new_bookings))
    row_restocked = (result.row == 'available' and history.row_alert
                     and history.last_known_row == 'unavailable')
    row_alert = result.row == 'available' and (not history.row_alert or row_restocked)
    last_known_row = result.row if result.row in KNOWN_ROW_STATES else history.last_known_row
    known_shows = history.known_shows.copy()
    legacy_seats = history.row_alert and not known_shows and previous and not previous.shows
    nearby_history = history.nearby_history.copy()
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
    if result.booking != 'unknown':
        found = bool(result.shows or result.show)
        verified_at = now.isoformat() if found or result.booking in ('open', 'sold_out', 'waiting') else ''
        result = replace(result, found=found, verified_at=verified_at or (previous.verified_at if previous else ''))
    elif previous:
        known_booking = previous.booking if previous.booking in ('open', 'sold_out', 'waiting') else previous.previous_booking
        result = replace(result, shows=result.shows or previous.shows, verified_at=previous.verified_at,
                         previous_booking=known_booking, booking_opens_at=previous.booking_opens_at)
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
    history = AlertHistory(
        booking_alert=history.booking_alert or booking_alert,
        row_alert=history.row_alert or row_alert,
        last_known_row=last_known_row,
        known_shows=known_shows,
        session_bookings=bookings,
        nearby_history=nearby_history,
    )
    return result, history, notifications
