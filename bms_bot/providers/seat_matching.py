"""Match watch preferences against the normalized public seat maps."""

import re

from .ticket_sources import SeatGroup, json_field, match_key, seat_price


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
