"""Resus-Rota's real engine: CP-SAT over the department's own settings.

Reads the app's DepartmentConfig JSON and a month, and returns a month the app
can load: the same shape the greedy fallback produces, so the screens do not
change when the engine behind them does.

Pinned: ortools 9.15.6755, one worker, the seed given, the solver version and the
status recorded with the month.

Fixed assignments (optional, `fixed=`): {date, code, doctorId} entries the month
must contain exactly as handed in - the days already worked, which rule 27 does
not allow the engine to move. They are a record, not a request: a fixed post the
day's cover does not ask for is added to the requirement, never refused.
Omitted, the solve is exactly what it was before.

    python3 server/cpsat_engine.py config.json 2027 1 [--time-limit 60]
"""
import calendar
import datetime
import json
import sys
import time

from ortools.sat.python import cp_model

SOLVER_VERSION = 'ortools-9.15.6755/cpsat-1'


def hhmm(s):
    h, m = s.split(':')
    return int(h) * 60 + int(m)


def rest_ok(prev, nxt, min_rest):
    if prev is None or nxt is None:
        return True
    end = prev['end']
    if end <= prev['start']:
        end += 24 * 60
    start = nxt['start'] + 24 * 60
    return start - end >= min_rest * 60


def normalize_fixed(config, year, month, fixed):
    """Validate the fixed assignments the app hands in and return them normalised.

    A fixed assignment is hard, not a preference: rule 27 says the days already
    worked stay exactly as they are, so the month must contain it untouched and
    the solver builds the rest around it. It is a record of what happened, not a
    request, so it is never refused for being more than the cover asks or for
    carrying a code that day's cover does not list: the rebuild takes the cover as
    it stands and puts the record on top of it.

    What is still refused is what would put a person somewhere he cannot be - an
    unknown doctor, an unknown shift code, a day he is unavailable, absent or on
    leave - and a doctor fixed twice on one day with two different codes, which is a
    contradiction in the record itself rather than a rule the month breaks.
    """
    if fixed is None:
        return []
    if not isinstance(fixed, list):
        raise ValueError('fixedAssignments must be a list of {date, code, doctorId}')
    codes = {c['code']: c for c in config.get('shiftCodes', [])}
    doctors = config.get('doctors', [])
    doc_index = {doc.get('id'): i for i, doc in enumerate(doctors)}
    weekend_wd = set(config.get('weekendDays') or [5, 6])
    n_days = calendar.monthrange(year, month)[1]
    dates = [f'{year:04d}-{month:02d}-{d:02d}' for d in range(1, n_days + 1)]
    date_index = {ds: k for k, ds in enumerate(dates)}
    # A day he is out is a day he cannot be fixed on, whichever record says so: his
    # unavailable dates, an absence, or an approved leave (rules 25, 27 and 67).
    # This read only `unavailableDates`, so a pin landed inside a leave and the
    # month was built on top of it.
    out_days = {}
    for doc in doctors:
        why = {ds: 'is unavailable that day'
               for ds in (doc.get('unavailableDates') or [])}
        for ds in absent_days(doc, year, month, dates):
            why.setdefault(ds, 'is on leave or absent that day')
        out_days[doc.get('id')] = why
    seen = {}
    out = []
    for position, item in enumerate(fixed):
        where = f'fixed assignment {position + 1}'
        if not isinstance(item, dict):
            raise ValueError(f'{where} is not an object')
        ds = item.get('date')
        code = item.get('code')
        doc_id = item.get('doctorId')
        if not isinstance(ds, str) or ds not in date_index:
            raise ValueError(f'{where}: {ds!r} is not a date in {year}-{month:02d}')
        where = f'{where} ({ds} {code} {doc_id})'
        if doc_id not in doc_index:
            raise ValueError(f'{where}: unknown doctor {doc_id!r}')
        if code not in codes:
            raise ValueError(f'{where}: unknown shift code {code!r}')
        doc = doctors[doc_index[doc_id]]
        allowed = doc.get('allowedCodes') or []
        if allowed and code not in allowed:
            raise ValueError(f'{where}: {doc_id} may only work ' + ', '.join(allowed))
        if doc.get('worksWeekends') is False:
            wd = datetime.date(year, month, date_index[ds] + 1).isoweekday()
            if wd in weekend_wd:
                raise ValueError(f'{where}: {doc_id} does not work weekends')
        if ds in out_days[doc_id]:
            raise ValueError(f'{where}: {doc_id} {out_days[doc_id][ds]}')
        key = (doc_id, ds)
        if key in seen and seen[key] != code:
            raise ValueError(f'{where}: {doc_id} is fixed twice that day '
                             f'({seen[key]} and {code})')
        if key in seen:
            continue
        seen[key] = code
        out.append({'date': ds, 'code': code, 'doctorId': doc_id})
    return out


def _pins_as_fixed(config, year, month):
    """A head's fixed shift, written as config.doctors[].pins.

    Rule 27: a fixed shift is a hard constraint, not a hint. The app writes it
    per doctor as {date, code}, and this engine never read it, so on the server
    a pin vanished without a word while the phone honoured it. They are handed
    to the same path as fixedAssignments, so one place validates and applies
    both, and a pin that cannot be honoured is refused by name rather than
    dropped.

    A pin outside the month being built belongs to another month and is left
    alone: it is not this month's record and must not fail this month's solve.
    """
    prefix = f'{year:04d}-{month:02d}-'
    out = []
    for doc in config.get('doctors', []):
        doc_id = doc.get('id')
        for pin in doc.get('pins') or []:
            if not isinstance(pin, dict):
                continue
            date = pin.get('date')
            code = pin.get('code')
            if not isinstance(date, str) or not isinstance(code, str):
                continue
            if not date.startswith(prefix):
                continue
            out.append({'date': date, 'code': code, 'doctorId': doc_id})
    return out


def record_breaches(config, year, month, fixed_list, last_shift=None):
    """What the record itself breaks (rule 27 against rules 38, 41 and 44).

    A day already worked is not renegotiated: the engine places the rest of the
    month around it and does not ask the solver to make the month impossible. So
    the record is measured here instead, and every breach is named with its rule,
    its doctor and its date - a month that carries a record the rules would
    refuse says so, and a month that cannot be built says which record did it.
    """
    codes = {c['code']: {'code': c['code'], 'start': hhmm(c['start']),
                         'end': hhmm(c['end']),
                         'night': bool(c.get('night', False))}
             for c in config.get('shiftCodes', [])}
    rules = config.get('rules', {})
    min_rest = rules.get('minRestHours', 11)
    max_run = rules.get('maxConsecutiveShifts', 5)
    max_nights = rules.get('maxConsecutiveNights', 4)
    night_start = hhmm(rules.get('nightStart', '18:00'))
    night_end = hhmm(rules.get('nightEnd', '05:00'))
    dates = month_dates(year, month)
    index = {ds: k for k, ds in enumerate(dates)}
    max_hours_day = _minutes_in_hours(rules.get('maxHoursPerDay'))
    max_hours_week = _minutes_in_hours(rules.get('maxHoursPerWeek'))
    max_hours_month = _minutes_in_hours(rules.get('maxHoursPerMonth'))
    no_hours = {c['code'] for c in config.get('shiftCodes', [])
                if c.get('noHours')}
    length = {}
    for code, info in codes.items():
        if code in no_hours:
            length[code] = 0
            continue
        span = info['end'] - info['start']
        length[code] = span + 24 * 60 if span <= 0 else span

    def is_night(code):
        info = codes.get(code)
        if not info:
            return False
        if info.get('night'):
            return True
        return info['start'] >= night_start or info['start'] < night_end

    held = {}
    for item in fixed_list:
        held.setdefault(item['doctorId'], {})[index[item['date']]] = item['code']

    out = []
    for doc_id, mine in sorted(held.items()):
        for d in sorted(mine):
            here, nxt = mine[d], mine.get(d + 1)
            if nxt is None or here not in codes or nxt not in codes:
                continue
            prev_info, next_info = codes[here], codes[nxt]
            if next_info['start'] < prev_info['start']:
                out.append({'rule': 41, 'doctorId': doc_id, 'date': dates[d + 1],
                            'detail': f'{here} on {dates[d]} then {nxt} on '
                                      f'{dates[d + 1]}: the second starts earlier '
                                      f'than the first'})
            elif not rest_ok(prev_info, next_info, min_rest):
                out.append({'rule': 41, 'doctorId': doc_id, 'date': dates[d + 1],
                            'detail': f'{here} then {nxt} leaves less than '
                                      f'{min_rest} h of rest'})
        run = 0
        for d in sorted(mine):
            run = run + 1 if (d - 1) in mine else 1
            if run > max_run:
                out.append({'rule': 38, 'doctorId': doc_id, 'date': dates[d],
                            'detail': f'{run} working days in a row against a cap '
                                      f'of {max_run}'})
                break
        nights = 0
        for d in sorted(mine):
            if not is_night(mine[d]):
                nights = 0
                continue
            nights = nights + 1 if (d - 1 in mine and is_night(mine[d - 1])) else 1
            if nights > max_nights:
                out.append({'rule': 38, 'doctorId': doc_id, 'date': dates[d],
                            'detail': f'{nights} nights in a row against a cap of '
                                      f'{max_nights}'})
                break
        # Rule 29: the hours caps count the record too, so a record that breaks one
        # is named here instead of turning the month into a bare INFEASIBLE.
        if max_hours_day:
            for d in sorted(mine):
                hours = length.get(mine[d], 0)
                if hours > max_hours_day:
                    out.append({'rule': 29, 'doctorId': doc_id, 'date': dates[d],
                                'detail': f'{mine[d]} on {dates[d]} is '
                                          f'{hours / 60:g} h against a cap of '
                                          f'{max_hours_day / 60:g} h a day'})
        if max_hours_week:
            for d in sorted(mine):
                week = [k for k in range(d - 6, d + 1) if k in mine]
                hours = sum(length.get(mine[k], 0) for k in week)
                if hours > max_hours_week:
                    out.append({'rule': 29, 'doctorId': doc_id, 'date': dates[d],
                                'detail': f'{hours / 60:g} h in the seven days to '
                                          f'{dates[d]} against a cap of '
                                          f'{max_hours_week / 60:g} h a week'})
                    break
        if max_hours_month:
            hours = sum(length.get(code, 0) for code in mine.values())
            if hours > max_hours_month:
                out.append({'rule': 29, 'doctorId': doc_id,
                            'date': dates[max(mine)],
                            'detail': f'{hours / 60:g} h of record in the month '
                                      f'against a cap of '
                                      f'{max_hours_month / 60:g} h a month'})
        tail = (last_shift or {}).get(doc_id) or {}
        if tail and 0 in mine:
            ended = _edge_time(tail.get('end'))
            info = codes.get(mine[0])
            began = _edge_start(dates[0], info['start']) if info else None
            if ended is not None and began is not None:
                gap = int((began - ended).total_seconds() / 60)
                if gap < min_rest * 60:
                    out.append({'rule': 41, 'doctorId': doc_id,
                                'date': dates[0],
                                'detail': f'the previous month ended at '
                                          f'{tail.get("end")} and the record '
                                          f'starts {mine[0]} on {dates[0]}: '
                                          f'{gap} minutes of rest against '
                                          f'{min_rest} h'})
            if is_night(tail.get('code')) and not is_night(mine[0]):
                out.append({'rule': 44, 'doctorId': doc_id, 'date': dates[0],
                            'detail': 'the previous month ended on nights and the '
                                      'record opens on a day shift'})
            trailing = int(tail.get('trailingNights') or 0)
            if trailing and is_night(mine[0]) and trailing + 1 > max_nights:
                out.append({'rule': 38, 'doctorId': doc_id, 'date': dates[0],
                            'detail': f'{trailing} nights carried from the '
                                      f'previous month plus this one against a cap '
                                      f'of {max_nights}'})
    return out


def _minutes_in_hours(value):
    """An hours limit as whole minutes, or None when the department set none.

    The shift lengths are minutes, so the limit is read in minutes too: flooring
    each shift to whole hours counted an 8.5-hour shift as 8 and let a 40-hour week
    carry 42.5 (rule 29).
    """
    if not value:
        return None
    return int(round(float(value) * 60))


def _round_half_up(x):
    return int(x + 0.5)


def month_dates(year, month):
    n_days = calendar.monthrange(year, month)[1]
    return [f'{year:04d}-{month:02d}-{d:02d}' for d in range(1, n_days + 1)]


def _is_date(value):
    if not (isinstance(value, str) and len(value) == 10
            and value[4] == '-' and value[7] == '-'):
        return False
    try:
        datetime.date(int(value[:4]), int(value[5:7]), int(value[8:]))
    except ValueError:
        return False
    return True


def absent_days(doc, year, month, dates):
    """The days a doctor is out of the month (rules 25 and 67).

    Two records say the same thing in two shapes and both are read: `absent` (an
    absence the department states) and `leave` (an approved leave, which is what the
    app sends). Each is a list of inclusive ranges, {from, to}; `to` may be left out
    for a single day. A range whose end is before its start is not a range, so it is
    refused with the field name and the reason, the same way the app refuses a leave
    (rule 25). Reading only `absent` placed shifts inside a leave: the leave was in
    the request and no constraint ever saw it.
    """
    out = set()
    doc_id = doc.get('id')
    for field in ('absent', 'leave'):
        for item in doc.get(field) or []:
            if not isinstance(item, dict):
                raise ValueError(
                    f'doctor {doc_id}: {field} must be a list of {{from, to}}')
            start = item.get('from')
            end = item.get('to') or start
            for value in (start, end):
                if not _is_date(value):
                    raise ValueError(
                        f'doctor {doc_id}: {field} date {value!r} is not a date')
            if end < start:
                raise ValueError(f'doctor {doc_id}: {field} range {start} to {end} '
                                 'ends before it starts')
            out.update(ds for ds in dates if start <= ds <= end)
    return out


def normalize_availability(config, year, month):
    """Each doctor's start date and the days he is out, checked before a job starts.

    Rule 68 gives a doctor who joins mid-month a quota over the days available to
    him; rule 67 gives the same arithmetic to a doctor who is absent mid-month,
    where the client sends the reduced number and the engine only has to leave the
    days before and during the absence alone.
    """
    dates = month_dates(year, month)
    first, last = dates[0], dates[-1]
    out = {}
    for doc in config.get('doctors', []):
        doc_id = doc.get('id')
        start = doc.get('startDate')
        if start is not None and not _is_date(start):
            raise ValueError(f'doctor {doc_id}: startDate {start!r} is not a date')
        blocked = set(doc.get('unavailableDates') or [])
        for ds in blocked:
            if not _is_date(ds):
                raise ValueError(f'doctor {doc_id}: unavailableDates must be dates')
        blocked |= absent_days(doc, year, month, dates)
        if start and start > last:
            # He joins after this month: he is in the department's list but has no
            # day here, so the month has no quota for him and no day to place him.
            blocked |= set(dates)
        out[doc_id] = {'start': start or first, 'blocked': blocked}
    return out


def doctor_quota(doc, year, month, dates, blocked=None):
    """The number a doctor must achieve in this month (rules 17 and 68).

    A doctor with no start date in the month carries his own number unchanged: the
    number is the record (rule 17).

    A doctor who joins mid-month has his number computed over the days available to
    him from his start date (rule 68 item 1). The app already does that arithmetic
    and sends the result: it posts THIS month's number (`month_engine.dart:211-219`),
    so a number that arrives beside a start date is the number for the part of the
    month he is here. Pro-rating it again took a joiner's 10 to 5. `targetBasis`
    names which number the payload carries, so the engine reads it instead of
    guessing: `prorated` is used as it stands, `department` is the flat department
    number and is pro-rated here. A payload that names neither, but carries a start
    date, is read as the app's shape and used as it stands; `quotaBasis` in the
    result says which reading was taken, per doctor.
    """
    target = int(doc.get('targetShifts') or 0)
    start = doc.get('startDate')
    stated = doc.get('targetBasis')
    if stated not in (None, 'prorated', 'department'):
        raise ValueError(f"doctor {doc.get('id')}: targetBasis {stated!r} is neither "
                         "'prorated' nor 'department'")
    if stated != 'department':
        # The number arrived for this month: used as it stands (rule 17).
        return target
    if blocked is None:
        blocked = set(doc.get('unavailableDates') or []) | absent_days(
            doc, year, month, dates)
    if start > dates[-1]:
        return 0
    month_available = [ds for ds in dates if ds not in blocked]
    if not month_available:
        return 0
    from_start = [ds for ds in month_available if ds >= start]
    return _round_half_up(target * len(from_start) / len(month_available))


def quota_basis(doc):
    """How this month's number was arrived at, said in the result per doctor.

    Rule 68 item 1 is the only place the engine does this arithmetic, and after a
    second pro-ration the number was invisible: the month was held to 5 and nothing
    said why. This is the sentence the reader gets instead.
    """
    start = doc.get('startDate')
    stated = doc.get('targetBasis')
    if not start:
        return 'flat: the number is the record (rule 17)'
    if stated == 'prorated':
        return 'prorated by the app over the days he is here (rule 68)'
    if stated == 'department':
        return 'prorated by the engine over the days from his start date (rule 68)'
    return ('taken as prorated by the app: a start date arrived with the number and '
            'no targetBasis said otherwise (rule 68)')


def day_cover(config, year, month, dates):
    """The cover each day of the month asks for.

    Rule 21: the weekday rule is the default, and a day he sets overrides it for
    that day. The app sends the weekday map as `coverage` and the days he set as
    `dayCover`, keyed by date. A date in dayCover with an empty list is a day that
    asks for nothing, which is not the same as a date left out of it.
    """
    weekday = config.get('coverage') or {}
    own = config.get('dayCover') or {}
    out = []
    for d, ds in enumerate(dates):
        mine = own.get(ds)
        if mine is not None:
            out.append(list(mine))
            continue
        wd = datetime.date(year, month, d + 1).isoweekday()
        out.append(list(weekday.get(str(wd)) or []))
    # Rule 21: the cover is the department's own statement, so a code it names has
    # to be a shift it has. A code that is not reached `codes[code]` later and the
    # service answered with a bare KeyError; the day and the code are named here
    # instead, before anything is built.
    known = {c['code'] for c in config.get('shiftCodes', [])}
    for d, day in enumerate(out):
        for code in day:
            if code not in known:
                has = ', '.join(sorted(known)) if known else 'no shift codes at all'
                raise ValueError(f'the cover for {dates[d]} names an unknown shift '
                                 f'code {code!r}: the department has {has}')
    return out


def month_capacity(config, year, month, dates=None):
    dates = dates or month_dates(year, month)
    return sum(doctor_quota(doc, year, month, dates)
               for doc in config.get('doctors', []))


def holiday_days(config, year, month, dates):
    """The holidays the department set, as days of this month (rules 25 and 36).

    `holidays` arrives as dates, or as inclusive ranges {from, to}; the board writes
    a single day and an approval carries a range, so both are read. A holiday is
    spread like a weekend day (rule 36), which is how the app's own validator counts
    it (`validator.dart:1067`): the engine counted it nowhere, so one doctor could
    take every holiday of the month and nothing noticed.

    It is not a weekend for the weekend rule itself (rule 25). A doctor who does not
    work weekends may still be given a holiday, because that rule is about the
    weekend and a holiday is not one.
    """
    out = set()
    for item in config.get('holidays') or []:
        if isinstance(item, dict):
            start = item.get('from')
            end = item.get('to') or start
            where = 'holiday range'
        else:
            start = end = item
            where = 'holiday'
        for value in (start, end):
            if not _is_date(value):
                raise ValueError(f'{where} {value!r} is not a date')
        if end < start:
            raise ValueError(f'{where} {start} to {end} ends before it starts')
        out.update(ds for ds in dates if start <= ds <= end)
    return out


def normalize_overtime(config, year, month, overtime):
    """The overtime card, checked and put in one shape (rule 26, setting S26).

    The card carries either the days set aside for overtime or the overtime
    available per doctor - never both, and the days win when both arrive - plus an
    acceptance percentage that is carried and not read, because what it is a
    percentage of is not established (rule 26, second paragraph).
    """
    empty = {'mode': None, 'days': [], 'perDoctor': {}, 'acceptPercent': None}
    if overtime is None:
        return empty
    if not isinstance(overtime, dict):
        raise ValueError('overtime must be an object {days | perDoctor, acceptPercent}')
    in_month = set(month_dates(year, month))
    doc_ids = {doc.get('id') for doc in config.get('doctors', [])}
    days = overtime.get('days') or []
    per_doctor = overtime.get('perDoctor') or {}
    if not isinstance(days, list):
        raise ValueError('overtime.days must be a list of dates')
    if not isinstance(per_doctor, dict):
        raise ValueError('overtime.perDoctor must be an object {doctorId: shifts}')
    if days and per_doctor:
        raise ValueError('overtime carries both days and perDoctor: the card is one '
                         'or the other, and days wins when both are set')
    out = dict(empty)
    if days:
        clean = []
        for ds in days:
            if not _is_date(ds) or ds not in in_month:
                raise ValueError(f'overtime.days names {ds!r}, which is not a date in '
                                 f'{year}-{month:02d}')
            if ds not in clean:
                clean.append(ds)
        out['mode'] = 'days'
        out['days'] = clean
    elif per_doctor:
        clean = {}
        for doc_id, value in per_doctor.items():
            if doc_id not in doc_ids:
                raise ValueError(f'overtime.perDoctor names an unknown doctor {doc_id!r}')
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f'overtime.perDoctor for {doc_id} must be a whole '
                                 'number of shifts')
            if value:
                clean[doc_id] = value
        if clean:
            out['mode'] = 'perDoctor'
            out['perDoctor'] = clean
    percent = overtime.get('acceptPercent')
    if percent is not None:
        if isinstance(percent, bool) or not isinstance(percent, int) \
                or not 0 <= percent <= 100:
            raise ValueError('overtime.acceptPercent must be a whole number from 0 to 100')
        out['acceptPercent'] = percent
    return out


def _boundary_minutes(value):
    if not isinstance(value, str) or len(value) != 5 or value[2] != ':':
        raise ValueError(f'rules.familyBoundary {value!r} is not a time as HH:MM')
    try:
        hour, minute = int(value[:2]), int(value[3:])
    except ValueError:
        raise ValueError(f'rules.familyBoundary {value!r} is not a time as HH:MM')
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f'rules.familyBoundary {value!r} is not a time of day')
    return hour * 60 + minute


def normalize_family_boundary(config):
    """The boundary as the panel sends it, checked before a job starts."""
    rules = config.get('rules') or {}
    value = rules.get('familyBoundary')
    if value is None:
        return None
    _boundary_minutes(value)
    return value


def family_boundary(codes, rules):
    """Where the morning family ends and the evening one begins (rules 43 and 44).

    The boundary is the department's: `rules.familyBoundary` as "HH:MM". A
    department that has not set one gets the midpoint between its earliest start and
    its own night start, which on a 07:00 to 23:00 department with an 18:00 night
    start puts A and A* in the morning family and B, B* and C in the evening one -
    the split rule 43's example describes. The result says which of the two it used,
    so a derived boundary is never mistaken for one the head set.
    """
    value = rules.get('familyBoundary')
    if value is not None:
        return _boundary_minutes(value), 'set'
    starts = [info['start'] for info in codes.values()]
    if not starts:
        return None, 'none'
    earliest = min(starts)
    night_start = hhmm(rules.get('nightStart') or '18:00')
    if night_start > earliest:
        return earliest + (night_start - earliest) // 2, 'derived'
    return earliest + 12 * 60, 'derived'


def shift_families(codes, boundary):
    """Which part of the day each code occupies, from its own start (rules 43, 44)."""
    if boundary is None:
        return {}
    return {code: ('morning' if info['start'] < boundary else 'evening')
            for code, info in codes.items()}


def normalize_previous_family(config, previous):
    """The family each doctor ended the month before on (rule 44).

    Sent by the client, because the engine cannot infer it: a month that ended on
    days carries no nights to infer from. Absent, nothing is assumed - the month is
    built exactly as it is built without the field, and the result says so.
    """
    if previous is None:
        return {}
    if not isinstance(previous, dict):
        raise ValueError('previousFamily must be an object {doctorId: "morning"|"evening"}')
    doc_ids = {doc.get('id') for doc in config.get('doctors', [])}
    out = {}
    for doc_id, family in previous.items():
        if doc_id not in doc_ids:
            raise ValueError(f'previousFamily names an unknown doctor {doc_id!r}')
        if family not in ('morning', 'evening'):
            raise ValueError(f'previousFamily for {doc_id} must be "morning" or '
                             f'"evening", not {family!r}')
        out[doc_id] = family
    return out


def plan_surplus(config, year, month, surplus, extra=None, can_take=None):
    """Decide where the surplus posts go, before the solve.

    Rule 33 as amended: the surplus is capacity - cover, and the department's own
    order decides the placement, so where a surplus post goes is arithmetic, not
    an optimisation. The solver's job is who works it, never where it goes.

    A code the department has not marked distributable never carries a surplus
    post, whatever the order says. A row whose weekday does not match, or whose
    code is not on that day's cover, is skipped rather than mis-placed.

    `extra` is the posts a day already carries because a shift was worked that way
    and is fixed (rule 27), keyed (day, code). They are part of the requirement, so
    the surplus is capacity minus the cover minus those, and a fixed post is never
    planned a second time as a surplus post.

    `can_take` is every (day, code) at least one doctor can actually work, from the
    same availability the solver reads. The plan is decided before the solve, so
    without it a surplus post could land on a day every doctor is out of, on a code
    none of them may take - the solve then left it empty and the result said the
    surplus was placed. A post with nowhere to go is left unplaced and named.
    """
    codes = [c['code'] for c in config.get('shiftCodes', [])]
    code_order = {c: i for i, c in enumerate(codes)}
    n_days = calendar.monthrange(year, month)[1]
    dates = [f'{year:04d}-{month:02d}-{d:02d}' for d in range(1, n_days + 1)]
    covers = day_cover(config, year, month, dates)
    capacity = month_capacity(config, year, month, dates)
    cover_total = sum(len(day) for day in covers)
    extra_total = sum((extra or {}).values())
    S = capacity - cover_total - extra_total
    empty = {'slots': [], 'unplaced': 0, 'perDay': {}, 'perCode': {},
             'gap': {'days': 0, 'shifts': 0}, 'planned': 0,
             'orderRows': [], 'fallback': 0, 'weekdays': {}}
    if S <= 0:
        return empty
    surplus = surplus or {}
    dist = []
    for code in surplus.get('distributable') or []:
        if code not in code_order:
            raise ValueError(
                f'surplus.distributable names an unknown shift code {code!r}')
        dist.append(code)
    if not dist:
        # Nothing is marked as taking a surplus. The surplus is still placed - a
        # department that has configured nothing lands in stage three rather than
        # having its extras silently dropped while its doctors finish short.
        dist = list(codes)
    order = surplus.get('order') or []
    for row in order:
        if not isinstance(row, dict):
            raise ValueError('surplus.order must be a list of {code, weekday}')
        if row.get('code') not in code_order:
            raise ValueError('surplus.order names an unknown shift code '
                             f'{row.get("code")!r}')
        weekday = row.get('weekday')
        if not isinstance(weekday, int) or not 1 <= weekday <= 7:
            raise ValueError('surplus.order weekday must be 1 (Monday) to 7 (Sunday)')
    slots = []
    row_placed = [0] * len(order)
    per_day_count = {}
    per_code_count = {}
    # A day and code that already carries a fixed post beyond the cover is not
    # thin: it has one more body than the cover asks for, so a surplus post is
    # never planned onto it.
    extra_pairs = set((extra or {}))
    taken = set(extra_pairs)

    def day_code(d):
        """The code an extra post takes when the day chooses for itself: the code
        carrying the fewest extras so far, then the thinnest post on that day's
        cover, then the department's own order.

        The first of those three is what keeps the extras from piling onto one code:
        with only the thinnest-post rule, every extra in a flat three-post cover
        lands on the first code of the day and the code gap runs to the whole
        surplus, which the head reads as unfair even though the days are even.
        """
        options = [c for c in covers[d] if c in dist
                   and (can_take is None or (d, c) in can_take)]
        if not options:
            return None
        return min(options, key=lambda c: (per_code_count.get(c, 0),
                                           covers[d].count(c),
                                           code_order.get(c, 99)))

    # STAGE ONE - the priority code on the priority days, in the order given.
    for position, row in enumerate(order):
        if len(slots) >= S:
            break
        code = row['code']
        if code not in dist:
            continue
        for d in range(n_days):
            if len(slots) >= S:
                break
            if datetime.date(year, month, d + 1).isoweekday() != row['weekday']:
                continue
            if code not in covers[d]:
                continue
            if (d, code) in extra_pairs:
                continue
            if can_take is not None and (d, code) not in can_take:
                continue
            slots.append((d, code))
            row_placed[position] += 1
            per_day_count[d] = per_day_count.get(d, 0) + 1
            per_code_count[code] = per_code_count.get(code, 0) + 1
            taken.add((d, code))
    # STAGE TWO - the priority days, on any distributable code that day carries and
    # that stage one has not already used there. One post per day per code, once:
    # the priority days take what they can before anything spreads, and a day that
    # has already had its extra does not take another while another day has none.
    if len(slots) < S and order:
        priority_days = []
        for row in order:
            for d in range(n_days):
                if datetime.date(year, month, d + 1).isoweekday() == row['weekday'] \
                        and d not in priority_days:
                    priority_days.append(d)
        for d in priority_days:
            if len(slots) >= S:
                break
            for code in sorted([c for c in set(covers[d]) if c in dist],
                               key=lambda c: code_order.get(c, 99)):
                if len(slots) >= S:
                    break
                if (d, code) in taken:
                    continue
                if can_take is not None and (d, code) not in can_take:
                    continue
                slots.append((d, code))
                taken.add((d, code))
                per_day_count[d] = per_day_count.get(d, 0) + 1
                per_code_count[code] = per_code_count.get(code, 0) + 1

    # STAGE THREE - every day left: the fewest extras first, then the thinnest cover,
    # then the earliest date. A day carrying none comes before a day carrying one, and
    # among equals the thinner day wins, so the spread is even and the thin days fill
    # first. A stage that cannot place because nothing is configured for it hands the
    # remainder on rather than stopping the surplus: with no code marked, every code
    # the department has is eligible and this stage places the lot.
    fallback = 0
    while len(slots) < S:
        placed_this_round = 0
        ranked = sorted(range(n_days),
                        key=lambda d: (per_day_count.get(d, 0), len(covers[d]), d))
        for d in ranked:
            if len(slots) >= S:
                break
            code = day_code(d)
            # One surplus post per day and code, the same rule stages one and two
            # keep: a second post on a slot already carrying one is a post with
            # nowhere to go, and it is reported unplaced instead of stacked on a
            # day that already has its extra.
            if code is None or (d, code) in extra_pairs or (d, code) in taken:
                continue
            slots.append((d, code))
            taken.add((d, code))
            per_day_count[d] = per_day_count.get(d, 0) + 1
            per_code_count[code] = per_code_count.get(code, 0) + 1
            fallback += 1
            placed_this_round += 1
        if not placed_this_round:
            break
    per_day = {}
    per_code = {}
    for d, code in slots:
        per_day[dates[d]] = per_day.get(dates[d], 0) + 1
        per_code[code] = per_code.get(code, 0) + 1
    day_counts = [per_day.get(ds, 0) for ds in dates]
    shift_counts = [per_code.get(code, 0) for code in dist] or [0]
    return {'slots': slots, 'unplaced': S - len(slots), 'perDay': per_day,
            'perCode': per_code,
            'gap': {'days': max(day_counts) - min(day_counts),
                    'shifts': max(shift_counts) - min(shift_counts)},
            'planned': S,
            'orderRows': [{'row': i + 1, 'code': row['code'],
                           'weekday': row['weekday'], 'placed': row_placed[i]}
                          for i, row in enumerate(order)],
            'fallback': fallback,
            'weekdays': {dates[d]: datetime.date(year, month, d + 1).isoweekday()
                         for d, _ in slots}}


def _edge_time(value):
    """A moment from the request, or None when it is not a time.

    The request carries the previous month's last shift as local wall-clock
    text, '2027-01-01T07:00', the same shape the app writes. A value that does
    not parse is treated as not known rather than as midnight.
    """
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _edge_start(date_str, minutes):
    """The start of a shift on a date, as a local datetime."""
    try:
        day = datetime.datetime.fromisoformat(str(date_str))
    except ValueError:
        return None
    return day.replace(hour=0, minute=0, second=0, microsecond=0) + \
        datetime.timedelta(minutes=minutes)


def _solve_once(config, year, month, time_limit=60.0, seed=None,
                carried_nights=None, cover_slack=False, numbers_hard=False,
                fixed=None, surplus=None, overtime=None, allow_uncovered=None,
                previous_family=None, last_shift=None):
    codes = {c['code']: {'code': c['code'], 'start': hhmm(c['start']),
                         'end': hhmm(c['end']),
                         'noHours': bool(c.get('noHours', False)),
                         'night': bool(c.get('night', False))}
             for c in config['shiftCodes']}
    doctors = config['doctors']
    rules = config.get('rules', {})
    min_rest = rules.get('minRestHours', 11)
    max_run = rules.get('maxConsecutiveShifts', 5)
    max_nights = rules.get('maxConsecutiveNights', 4)
    night_start = hhmm(rules.get('nightStart', '18:00'))
    night_end = hhmm(rules.get('nightEnd', '05:00'))
    n_days = calendar.monthrange(year, month)[1]
    dates = [f'{year:04d}-{month:02d}-{d:02d}' for d in range(1, n_days + 1)]
    posts = day_cover(config, year, month, dates)
    # Rule 27: the days already worked arrive as fixed assignments and are part of
    # the month whether the cover asks for them or not. They are read here, before
    # the model exists, so a day that carries a fixed post has room for it and a
    # code the cover does not list still has a variable to sit in.
    fixed_list = normalize_fixed(config, year, month, fixed)
    date_index = {ds: k for k, ds in enumerate(dates)}
    doc_index = {doc.get('id'): i for i, doc in enumerate(doctors)}
    fixed_counts = {}
    for item in fixed_list:
        key = (date_index[item['date']], item['code'])
        fixed_counts[key] = fixed_counts.get(key, 0) + 1
    fixed_pairs = {(doc_index[item['doctorId']], date_index[item['date']],
                    item['code']) for item in fixed_list}
    # The days each doctor already holds a record on, and the code of it. Rule 27:
    # a record is not renegotiated, so a cap counts only the days the record
    # leaves free - and the record's own breaches are measured and named by
    # `record_breaches` instead of being enforced into an impossible month.
    fixed_days = {}
    fixed_code_of = {}
    for (i, d, c) in fixed_pairs:
        fixed_days.setdefault(i, set()).add(d)
        fixed_code_of[(i, d)] = c
    # The codes a day asks for, in a fixed order. set() over strings follows the
    # process hash seed, so the same request built a different month each run.
    pcode = [sorted(set(day) | {c for (d, c) in fixed_counts if d == k})
             for k, day in enumerate(posts)]
    # A fixed post the cover does not ask for is one more post that day: it raises
    # the requirement and leaves the surplus smaller by exactly that much, so the
    # same shift is never counted both as a record and as a surplus post.
    fixed_over_cover = {key: count - posts[key[0]].count(key[1])
                        for key, count in fixed_counts.items()
                        if count > posts[key[0]].count(key[1])}

    # Rules 30 to 32: capacity is the sum of the numbers the doctors must achieve
    # (a joiner's number prorated over the days he is there, rule 68), requirement
    # is the cover summed over the days, and the two are compared before anything
    # is distributed. A requirement above capacity is not a reason to give someone
    # a shift he was not set: it is a gap the overtime card may fill (rules 26 and
    # 35), and failing that a set of posts left empty and reported (rule 32).
    availability = normalize_availability(config, year, month)
    quotas = {doc.get('id'): doctor_quota(doc, year, month, dates,
                                          availability[doc.get('id')]['blocked'])
              for doc in doctors}
    capacity = sum(quotas.values())
    requirement = (sum(len(p) for p in posts)
                   + sum(fixed_over_cover.values()))
    gap = requirement - capacity
    card = normalize_overtime(config, year, month, overtime)
    carried_family = normalize_previous_family(config, previous_family)
    if gap <= 0:
        # No gap, no overtime: the card is not read for placement at all.
        card = dict(card, mode=None, days=[], perDoctor={})
    card_days = set(card['days'])
    # A post the month cannot fill is left empty and named (rules 32 and 51). It is
    # allowed from the start whenever the arithmetic already says the month is
    # short; otherwise the strict month is tried first and only a month that cannot
    # be built at all is retried with the posts allowed to stay empty, so a hard
    # month is still reported as hard rather than quietly loosened.
    if allow_uncovered is None:
        allow_uncovered = gap > 0 and not numbers_hard

    def is_night(code):
        if codes[code]['night']:
            return True
        s = codes[code]['start']
        return s >= night_start or s < night_end

    def fixed_night(i, d):
        """True when the record on that doctor-day is a night shift."""
        code = fixed_code_of.get((i, d))
        return bool(code) and is_night(code)

    m = cp_model.CpModel()
    D = len(doctors)
    x = {}
    for i in range(D):
        for d in range(n_days):
            for c in pcode[d]:
                x[i, d, c] = m.NewBoolVar(f'x_{i}_{d}_{c}')
    work = {}
    for i in range(D):
        for d in range(n_days):
            w = m.NewBoolVar(f'w_{i}_{d}')
            terms = [x[i, d, c] for c in pcode[d] if (i, d, c) in x]
            m.Add(sum(terms) == w)
            work[i, d] = w

    # Rule 33 as amended: where a surplus post goes is settled before the solve
    # (plan_surplus), so the cover is an exact equality here - need plus whatever
    # the plan put on that day and code - and the extras variable that used to
    # absorb a per-day allowance is gone. cover_slack is the older mode that lets
    # the cover give a post away; it keeps its own variable and the service never
    # asks for it.
    # Where a surplus post can go is only half the question: it also has to be a
    # place somebody can work. This is the same availability, weekend rule and code
    # list the constraints below use, read once so the plan cannot choose a day the
    # solver will refuse.
    weekend_days_set = set(config.get('weekendDays') or [5, 6])
    can_take = set()
    for i, doc in enumerate(doctors):
        info = availability[doc.get('id')]
        allowed = doc.get('allowedCodes') or []
        no_weekends = doc.get('worksWeekends') is False
        for d in range(n_days):
            if dates[d] in info['blocked']:
                continue
            if no_weekends and datetime.date(
                    year, month, d + 1).isoweekday() in weekend_days_set:
                continue
            for c in pcode[d]:
                if allowed and c not in allowed:
                    continue
                can_take.add((d, c))
    plan = plan_surplus(config, year, month, surplus,
                        extra=fixed_over_cover, can_take=can_take)
    planned = {}
    for d, code in plan['slots']:
        planned[(d, code)] = planned.get((d, code), 0) + 1
    extras = {}
    give = {}
    uncovered = {}
    for d in range(n_days):
        for c in pcode[d]:
            need = posts[d].count(c)
            # A fixed record is one more post on top of the cover and the plan, and
            # it is already inside the requirement, so it is added here exactly once
            # and is never absorbed into a surplus slot.
            target = (need + planned.get((d, c), 0)
                      + fixed_over_cover.get((d, c), 0))
            holders = [x[i, d, c] for i in range(D) if (i, d, c) in x]
            if cover_slack:
                # The cover may give (a post nobody fills) or take (a post put on
                # to meet the numbers), each at unit cost: whichever direction the
                # month is short in, this reports the smallest set.
                e = m.NewBoolVar(f'e_{d}_{c}')
                extras[d, c] = e
                g = m.NewIntVar(0, target, f'give_{d}_{c}')
                give[d, c] = g
                m.Add(sum(holders) + g - e == target)
                continue
            if allow_uncovered:
                # Rule 32: the requirement is never lowered, so a post the month
                # cannot fill is left empty and reported, never met by quietly
                # pushing a doctor past the number the head set. The slack costs
                # more than an approved overtime shift, so it is used only when the
                # card cannot reach the post.
                u = m.NewIntVar(0, target, f'uncovered_{d}_{c}')
                uncovered[d, c] = u
                m.Add(sum(holders) + u == target)
            else:
                m.Add(sum(holders) == target)

    # A doctor's own restrictions: the codes he may work, and whether he works
    # weekends at all (rule 25).
    weekend_wd = set(config.get('weekendDays') or [5, 6])
    for i, doc in enumerate(doctors):
        allowed = doc.get('allowedCodes') or []
        if allowed:
            for d in range(n_days):
                for c in pcode[d]:
                    if c not in allowed and (i, d, c) in x \
                            and (i, d, c) not in fixed_pairs:
                        m.Add(x[i, d, c] == 0)
        if doc.get('worksWeekends') is False:
            for d in range(n_days):
                if datetime.date(year, month, d + 1).isoweekday() in weekend_wd:
                    for c in pcode[d]:
                        if (i, d, c) in x and (i, d, c) not in fixed_pairs:
                            m.Add(x[i, d, c] == 0)

    # Fixed assignments (rule 27): the days already worked come back exactly as
    # they were handed in. Hard constraints, not preferences - the record is never
    # zeroed by the doctor's own code list, the weekend rule or a start date, and
    # it is never refused for exceeding the cover. What is left is the coupling
    # with rest, run length and the numbers, which only a solve can see.
    for item in fixed_list:
        m.Add(x[doc_index[item['doctorId']], date_index[item['date']],
                item['code']] == 1)

    # Rules 67 and 68: a doctor is not placed before his start date, on a day he is
    # unavailable, or inside an absence. The days he did work before either arrive
    # as fixedAssignments and are never moved.
    for i, doc in enumerate(doctors):
        info = availability[doc.get('id')]
        for d, ds in enumerate(dates):
            if ds < info['start'] or ds in info['blocked']:
                for c in pcode[d]:
                    if (i, d, c) in x and (i, d, c) not in fixed_pairs:
                        m.Add(x[i, d, c] == 0)

    for i in range(D):
        held = fixed_days.get(i, set())
        for s in range(n_days - max_run):
            days_in = range(s, s + max_run + 1)
            record = sum(1 for d in days_in if d in held)
            free = [work[i, d] for d in days_in if d not in held]
            if free:
                m.Add(sum(free) <= max(0, max_run - record))
        for s in range(n_days - max_nights):
            days_in = range(s, s + max_nights + 1)
            record_nights = sum(1 for d in days_in if fixed_night(i, d))
            window = [x[i, d, c] for d in days_in
                      for c in pcode[d]
                      if (i, d, c) in x and is_night(c)
                      and (i, d, c) not in fixed_pairs]
            if window:
                m.Add(sum(window) <= max(0, max_nights - record_nights))

    # ---- The month edge ---------------------------------------------------
    # Rule 16: the month before is read, not typed. Rule 41: rest is the gap
    # from the previous shift's start plus its duration to the next shift's
    # start, and a month boundary is not an exception - 31 January and
    # 1 February are consecutive days like any other. Rule 38: a run of working
    # days, or of nights, that crosses the edge is one run and is capped like
    # any other. Rule 44: a month that ended on nights opens on nights.
    # Rule 42: the night count and the rest a night owes are read from the same
    # object, so a boundary night is never counted for fairness while its rest
    # is ignored.
    #
    # last_shift arrives in the request, per doctor, from the previous month's
    # saved roster. Nothing here is guessed from the month being built, and a
    # request that does not carry it says so in the result.
    boundary = []
    if last_shift:
        for i, doc in enumerate(doctors):
            tail = last_shift.get(doc.get('id'))
            entry = {'doctorId': doc.get('id'), 'known': bool(tail)}
            boundary.append(entry)
            if not tail:
                # He worked nothing in the month we hold, or no previous month
                # is saved: for this month the two are the same fact.
                continue
            entry['date'] = tail.get('date')
            entry['code'] = tail.get('code')
            entry['end'] = tail.get('end')
            trailing_nights = int(tail.get('trailingNights') or 0)
            trailing_work = int(tail.get('trailingWorkDays') or 0)
            entry['trailingNights'] = trailing_nights
            entry['trailingWorkDays'] = trailing_work
            # A run that reaches the saved month's own first day may have begun
            # before it, so the number we hold is a floor and says so.
            entry['trailingAtLeast'] = bool(tail.get('trailingAtLeast'))

            ended = _edge_time(tail.get('end'))
            for c in pcode[0]:
                if (i, 0, c) not in x:
                    continue
                if (i, 0, c) in fixed_pairs:
                    # The first day is already worked: the edge is measured on
                    # the record by `record_breaches`, not enforced over it.
                    continue
                if ended is not None:
                    # Rule 41: minutes from the shift that ended the previous
                    # month to this one's first shift, on the clock.
                    began = _edge_start(dates[0], codes[c]['start'])
                    if began is not None:
                        gap = (began - ended).total_seconds() / 60
                        if gap < min_rest * 60:
                            m.Add(x[i, 0, c] == 0)
                # Rule 44: a month that ended on nights opens on nights, so his
                # first shift here cannot be a day shift.
                if is_night(tail.get('code')) and not is_night(c):
                    m.Add(x[i, 0, c] == 0)

            # Rule 38, nights: the run already has trailing_nights behind it.
            held = fixed_days.get(i, set())
            allowed_nights = max(0, max_nights - trailing_nights)
            edge_night_days = range(0, min(allowed_nights + 1, n_days))
            record_nights = sum(1 for d in edge_night_days
                                if fixed_night(i, d))
            nights_window = [x[i, d, c]
                             for d in edge_night_days
                             for c in pcode[d]
                             if (i, d, c) in x and is_night(c)
                             and (i, d, c) not in fixed_pairs]
            if nights_window:
                m.Add(sum(nights_window) <= max(0, allowed_nights - record_nights))
            # Rule 38, working days: the same for the run of days.
            allowed_work = max(0, max_run - trailing_work)
            edge_days = range(0, min(allowed_work + 1, n_days))
            record_work = sum(1 for d in edge_days if d in held)
            work_window = [work[i, d] for d in edge_days if d not in held]
            if work_window:
                m.Add(sum(work_window) <= max(0, allowed_work - record_work))

    # Rest, and the backward-shift rule: a shift may not start earlier than the
    # one worked the day before unless the doctor had a day off in between
    # (rule 41: no C then A next morning, and the same for any pair that moves
    # backwards).
    for i in range(D):
        for d in range(n_days - 1):
            for cp in pcode[d]:
                for cn in pcode[d + 1]:
                    if (i, d, cp) in x and (i, d + 1, cn) in x:
                        if ((i, d, cp) in fixed_pairs
                                and (i, d + 1, cn) in fixed_pairs):
                            # Two records are not renegotiated: the pair is
                            # measured and named by `record_breaches`, and the
                            # constraint here would only make the month
                            # impossible without saying why.
                            continue
                        backward = codes[cn]['start'] < codes[cp]['start']
                        if backward or not rest_ok(codes[cp], codes[cn], min_rest):
                            m.Add(x[i, d, cp] + x[i, d + 1, cn] <= 1)

    # Hours limits and the cap on a run of days off, when the department has set
    # them (rules 29 and 39). An unset limit is never enforced.
    dur = {}
    for code, info in codes.items():
        # A supervision code fills a post and carries no hours: counting it would
        # quietly distort every hours cap.
        if info.get('noHours'):
            dur[code] = 0
            continue
        length = info['end'] - info['start']
        if length <= 0:
            length += 24 * 60
        dur[code] = length
    max_hours_day = _minutes_in_hours(rules.get('maxHoursPerDay'))
    max_hours_week = _minutes_in_hours(rules.get('maxHoursPerWeek'))
    max_hours_month = _minutes_in_hours(rules.get('maxHoursPerMonth'))
    max_off_row = rules.get('maxDaysOffInRow')
    off_viol = []
    for i in range(D):
        terms_all = [(d, c) for d in range(n_days) for c in pcode[d]
                     if (i, d, c) in x]
        if max_hours_day:
            for d in range(n_days):
                terms = [(dd, c) for (dd, c) in terms_all if dd == d]
                if terms:
                    m.Add(sum(dur[c] * x[i, dd, c]
                              for (dd, c) in terms) <= max_hours_day)
        if max_hours_week:
            for start in range(0, n_days - 6):
                terms = [(dd, c) for (dd, c) in terms_all
                         if start <= dd < start + 7]
                if terms:
                    m.Add(sum(dur[c] * x[i, dd, c]
                              for (dd, c) in terms) <= max_hours_week)
        if max_hours_month:
            m.Add(sum(dur[c] * x[i, dd, c]
                      for (dd, c) in terms_all) <= max_hours_month)
        # Rule 39's days-off cap is soft: a run longer than the setting is a
        # breach the month reports, not a reason to refuse the month. It used to
        # be read and never added to the model at all, so the setting promised
        # something the month did not do. It is not hard because a doctor whose
        # own number is smaller than the window cannot work his way out of it:
        # measured 29 December 2026, six doctors with one on three shifts and
        # scattered absences, a hard constraint answered INFEASIBLE about a month
        # that exists - the same failure as the fairness bound above.
        if max_off_row:
            for s0 in range(n_days - int(max_off_row)):
                # The run is measured on calendar days: a day of absence is part
                # of the run, not a reason to drop the window. Exempting windows
                # that held an absence made the counter report zero on a month
                # where a doctor was off 26 days, which is the one number that
                # must never be wrong.
                v = m.NewBoolVar(f'off_viol_{i}_{s0}')
                m.Add(sum(work[i, s0 + k] for k in range(int(max_off_row) + 1)) + v >= 1)
                off_viol.append((i, s0, v))

    # A doctor's days already worked are hard (rule 27), so a month may find him
    # above his number whatever the card says. That excess is his overtime by rule
    # 69 - he was forced to work it - so the ceiling rises by exactly the pins that
    # put him there, and by nothing else.
    pinned = {}
    pinned_outside = {}
    for item in fixed_list:
        i = doc_index[item['doctorId']]
        pinned[i] = pinned.get(i, 0) + 1
        if card['mode'] == 'days' and item['date'] not in card_days:
            pinned_outside[i] = pinned_outside.get(i, 0) + 1

    short = {}
    over = {}
    ot_cap = {}
    for i, doc in enumerate(doctors):
        terms = [x[ii, d, c] for (ii, d, c) in x if ii == i]
        target = quotas[doc['id']]
        # Rule 26: how much overtime this doctor's card offers him. Without a card
        # the ceiling is his own number, so a month that cannot reach every post
        # comes back with the posts empty (rule 32), never with him quietly past
        # the number he was set - which is that number turning into another one.
        if card['mode'] == 'perDoctor':
            cap = int(card['perDoctor'].get(doc['id'], 0))
        elif card['mode'] == 'days':
            cap = n_days
        else:
            cap = 0
        # No doctor can work more overtime than the whole gap: the tightest bound
        # the arithmetic gives, and the one that keeps the search small.
        cap = min(cap, max(gap, 0))
        cap = max(cap, pinned.get(i, 0) - target)
        ot_cap[i] = cap
        s = m.NewIntVar(0, target, f'short_{i}')
        o = m.NewIntVar(0, cap, f'over_{i}')
        short[i] = s
        over[i] = o
        if numbers_hard:
            m.Add(sum(terms) == target)
        else:
            m.Add(sum(terms) + s - o == target)
        if card['mode'] == 'days' and cap:
            # Overtime may only land on the days the card sets aside, so the work
            # outside those days cannot exceed his own number.
            outside = [x[i, d, c] for d, ds in enumerate(dates) if ds not in card_days
                       for c in pcode[d] if (i, d, c) in x]
            if outside:
                m.Add(sum(outside) <= max(target, pinned_outside.get(i, 0)))

    nights = {}
    for i in range(D):
        terms = [x[i, d, c] for d in range(n_days) for c in pcode[d]
                 if (i, d, c) in x and is_night(c)]
        v = m.NewIntVar(0, n_days, f'nights_{i}')
        m.Add(v == sum(terms))
        nights[i] = v
    max_n = m.NewIntVar(0, n_days, 'max_nights_per_doctor')
    min_n = m.NewIntVar(0, n_days, 'min_nights_per_doctor')
    for i in range(D):
        m.Add(max_n >= nights[i])
        m.Add(min_n <= nights[i])
    spread = m.NewIntVar(0, n_days, 'spread')
    m.Add(spread == max_n - min_n)

    # Fairness over the year, not only the month: the ledger carries what each
    # doctor already worked, and the engine minimises the worst distance from the
    # department's mean nights once this month is added. A doctor who carried the
    # nights last month gets fewer this month.
    carried = carried_nights or {}
    carried_vals = [int(carried.get(doc['id'], 0)) for doc in doctors]
    total_nights = {}
    for i in range(D):
        v = m.NewIntVar(0, n_days + max(carried_vals or [0]), f'total_{i}')
        m.Add(v == nights[i] + carried_vals[i])
        total_nights[i] = v
    S = m.NewIntVar(0, D * (n_days + max(carried_vals or [0])), 'sum_nights')
    m.Add(S == sum(total_nights.values()))
    # The deviation counts the nights carried from the month before as well as this
    # month's, so its bound has to cover them: bounded by the month alone, a carried
    # run pushed the required value past the bound and the model came back
    # INFEASIBLE - a month reported impossible because it had a history.
    maxdev = m.NewIntVar(0, D * (n_days + max(carried_vals or [0])),
                         'max_deviation')
    for i in range(D):
        m.Add(maxdev >= D * total_nights[i] - S)
        m.Add(maxdev >= S - D * total_nights[i])

    # Lexicographic, in the rule 45 order: the numbers first, then the cover
    # (an extra post is worse than a spare night), then fairness as min-max, and
    # only then the tie-break that spreads nights evenly.
    # Weekend fairness (rule 36): weekend and holiday days are spread so that no
    # doctor is more than one ahead of another. The nights are balanced already;
    # the weekends were not balanced at all, so a month could hand one doctor none
    # and another nine. Only doctors who can actually take a weekend post are
    # counted, or the spread would be measured against a doctor who never works
    # one and force everyone else to zero.
    holiday_set = holiday_days(config, year, month, dates)
    holiday_idx = {date_index[ds] for ds in holiday_set}
    weekend_days = [d for d in range(n_days)
                    if datetime.date(year, month, d + 1).isoweekday() in weekend_wd]
    # Rule 36: the holidays are spread with the weekend days, so the count a doctor
    # carries is his weekend days plus his holidays.
    spread_days = sorted(set(weekend_days) | holiday_idx)
    weekend_eligible = []
    for i, doc in enumerate(doctors):
        allowed = doc.get('allowedCodes') or []
        no_weekends = doc.get('worksWeekends') is False
        mine = [d for d in spread_days
                if not (no_weekends
                        and datetime.date(year, month, d + 1).isoweekday() in weekend_wd)]
        codes_here = {c for d in mine for c in pcode[d]}
        if not codes_here:
            continue
        if allowed and not (set(allowed) & codes_here):
            continue
        weekend_eligible.append(i)
    weekend_spread = None
    if weekend_eligible and spread_days:
        wk = {}
        for i in range(D):
            terms = [x[i, d, c] for d in spread_days for c in pcode[d]
                     if (i, d, c) in x]
            v = m.NewIntVar(0, len(spread_days), f'weekend_{i}')
            m.Add(v == sum(terms))
            wk[i] = v
        wk_max = m.NewIntVar(0, len(spread_days), 'weekend_max')
        wk_min = m.NewIntVar(0, len(spread_days), 'weekend_min')
        for i in weekend_eligible:
            m.Add(wk_max >= wk[i])
            m.Add(wk_min <= wk[i])
        weekend_spread = m.NewIntVar(0, len(spread_days), 'weekend_spread')
        m.Add(weekend_spread == wk_max - wk_min)

    # Overtime fairness (rules 12, 36 and 69): the gap fixes how many overtime
    # shifts there are, so what is left to decide is who carries them. Minimise the
    # most any one doctor carries, then the spread across the doctors who offered.
    # Only a month with a card and a gap has any overtime to share out; without
    # one the model is exactly the model it was before the card existed.
    ot_fairness = 0
    if gap > 0 and card['mode']:
        ot_max = m.NewIntVar(0, max(gap, 1), 'ot_max')
        for i in range(D):
            m.Add(ot_max >= over[i])
        ot_fairness = 100000 * ot_max
    uncovered_total = sum(uncovered.values()) if uncovered else 0

    give_cost = (sum(give.values()) + sum(extras.values())) if give else 0
    m.Minimize(
        1000000000 * uncovered_total
        + 100000000 * give_cost
        + 100000000 * sum(short.values())
        + 100000000 * sum(over.values())
        + ot_fairness
        + 1000000 * sum(extras.values())
        + 1000 * maxdev
        + (1000 * weekend_spread if weekend_spread is not None else 0)
        + 10 * spread
        + sum(nights.values())
        # Rule 39's breaches: a tie-break weight under every rule above, so the
        # month is still built and the breach is reported rather than refused.
        + (500 * sum(v for _, _, v in off_viol) if off_viol else 0)
    )

    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = seed if seed is not None else 0
    solver.parameters.max_time_in_seconds = time_limit
    started = time.time()
    status = solver.Solve(m)
    elapsed = time.time() - started
    status_name = solver.StatusName(status)

    out = {
        'engine': SOLVER_VERSION,
        'status': status_name,
        'solverVersion': SOLVER_VERSION,
        'wallTimeSeconds': round(elapsed, 3),
        'seed': seed if seed is not None else 0,
        'posts': requirement,
        'fixedOverCover': sum(fixed_over_cover.values()),
        'doctors': D,
        'days': n_days,
        'fixedAssignments': fixed_list,
        'assignments': [],
        # The month edge as the request carried it: per doctor, the last shift
        # of the previous month and the run he ended it on, so the boundary can
        # be read from the result instead of being taken on trust.
        'boundary': boundary,
        # Rule 16 and rule 27: whether this attempt carried the month edge, and
        # what the record itself breaks. A month that cannot be built says which
        # record refused it instead of a bare INFEASIBLE.
        'edgeApplied': bool(last_shift),
        'fixedBreaches': record_breaches(config, year, month, fixed_list,
                                         last_shift),
        # Rule 68: the number each doctor is held to, and how it was arrived at. A
        # number that was pro-rated twice was invisible in the result.
        'quotaPerDoctor': quotas,
        'quotaBasis': {doc.get('id'): quota_basis(doc) for doc in doctors},
        # Rule 36: the holidays that were read, so a month built without them says
        # so by carrying none.
        'holidayDays': sorted(holiday_set),
        'nightsPerDoctor': {},
        'nightsSpread': None,
        'short': {},
        'over': {},
        'capacity': capacity,
        'requirement': requirement,
        'uncovered': [],
        'uncoveredCount': 0,
        'surplusPerDay': plan['perDay'],
        'surplusPerCode': plan['perCode'],
        'surplusPlanned': len(plan['slots']),
        'surplusFilled': None,
        'surplusUnplaced': plan['unplaced'],
        'surplusFairnessGap': plan['gap'],
        'surplusOrder': plan['orderRows'],
        'surplusFallback': plan['fallback'],
        'surplusWeekdays': plan['weekdays'],
        'objective': None,
        'surplusNotice': None,
    }
    # A month whose doctors' numbers total more than its cover, and whose surplus
    # was never placed, is short for a reason the engine knows and the head does
    # not: say it, in a sentence, rather than let the app show a short month with no
    # explanation. Nothing here guesses about the client - it reports the arithmetic
    # it was given and whether a place to put the surplus arrived.
    surplus_wanted = capacity - requirement
    surplus_placed = len(plan['slots'])
    if surplus_wanted > 0 and surplus_placed < surplus_wanted:
        missing = surplus_wanted - surplus_placed
        supplied = bool(surplus and (surplus.get('distributable')
                                     or surplus.get('order')))
        if supplied:
            out['surplusNotice'] = (
                f'the doctors numbers total {capacity} against a cover of '
                f'{requirement}: {missing} shifts of capacity could not be placed on '
                f'any day whose cover carries a distributable code')
        else:
            out['surplusNotice'] = (
                f'the doctors numbers total {capacity} against a cover of '
                f'{requirement}: {missing} shifts of capacity were not placed '
                f'because no surplus was sent')
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        mine = {i: {} for i in range(D)}
        for (i, d, c), var in x.items():
            if solver.Value(var):
                out['assignments'].append(
                    {'date': dates[d], 'code': c, 'doctorId': doctors[i]['id']})
                mine[i][d] = c
        out['nightsPerDoctor'] = {doctors[i]['id']: solver.Value(nights[i])
                                  for i in range(D)}
        out['short'] = {doctors[i]['id']: solver.Value(short[i])
                        for i in range(D) if solver.Value(short[i])}
        out['over'] = {doctors[i]['id']: solver.Value(over[i])
                       for i in range(D) if solver.Value(over[i])}
        out['objective'] = solver.ObjectiveValue()
        out['maxDeviationScaled'] = solver.Value(maxdev)
        out['carriedNights'] = {doctors[i]['id']: carried_vals[i] for i in range(D)}
        out['gavePosts'] = [{'date': dates[d], 'code': c, 'count': solver.Value(g)}
                            for (d, c), g in give.items() if solver.Value(g)]
        out['nightsSpread'] = solver.Value(spread)
        if off_viol:
            breaches = {}
            for i, s0, v in off_viol:
                if solver.Value(v):
                    breaches.setdefault(doctors[i]['id'], []).append(dates[s0])
            out['maxDaysOffBreaches'] = sum(len(v) for v in breaches.values())
            out['maxDaysOffBreachedBy'] = breaches
            out['maxDaysOffSetting'] = int(max_off_row)
        # Rule 33: what the plan asked for and what the month actually worked. A
        # post the plan put on a day and no doctor took is unplaced, whatever the
        # plan's own arithmetic said.
        assigned_at = {}
        for item in out['assignments']:
            key = (date_index[item['date']], item['code'])
            assigned_at[key] = assigned_at.get(key, 0) + 1
        filled = 0
        for (d, c), count in planned.items():
            spare = (assigned_at.get((d, c), 0) - posts[d].count(c)
                     - fixed_over_cover.get((d, c), 0))
            filled += max(0, min(count, spare))
        out['surplusFilled'] = filled
        out['surplusUnplaced'] = plan['unplaced'] + len(plan['slots']) - filled
        if len(plan['slots']) > filled:
            sentence = (f'{len(plan["slots"]) - filled} of the '
                        f'{len(plan["slots"])} planned surplus posts found no '
                        'doctor who could take them on the day the plan chose')
            out['surplusNotice'] = (f'{out["surplusNotice"]} · {sentence}'
                                    if out['surplusNotice'] else sentence)
        # Rule 44: the part of the month a doctor starts with is the family he
        # ended the month before on. Reported, not enforced: rule 45 puts gathering
        # after fairness, so a term for it can only break a tie the rules already
        # left open, and the split between the families is the department's hours.
        boundary, boundary_source = family_boundary(codes, rules)
        family = shift_families(codes, boundary)
        out['familyOfCode'] = family
        out['familyBoundary'] = {
            'time': (f'{boundary // 60:02d}:{boundary % 60:02d}'
                     if boundary is not None else None),
            'source': boundary_source}
        out['familySplit'] = ('not needed' if len(set(family.values())) < 2
                              else 'two families')
        if carried_family:
            order = {}
            for i, doc in enumerate(doctors):
                carried = carried_family.get(doc.get('id'))
                if not carried:
                    continue
                worked = sorted(mine[i])
                opens = family.get(mine[i][worked[0]]) if worked else None
                order[doc['id']] = {'carried': carried, 'opensWith': opens,
                                    'ok': opens == carried if opens else None}
            out['previousFamily'] = carried_family
            out['familyOrder'] = order
            out['familyOrdering'] = 'reported'
            out['familyOrderOk'] = all(v['ok'] for v in order.values()
                                       if v['ok'] is not None)
        else:
            out['previousFamily'] = {}
            out['familyOrder'] = {}
            out['familyOrdering'] = 'absent'
        if weekend_spread is not None:
            out['weekendSpread'] = solver.Value(weekend_spread)
            out['weekendsPerDoctor'] = {doctors[i]['id']: solver.Value(wk[i])
                                        for i in range(D)}

        # A post may be worked only by a doctor the department's own records allow
        # it to: his codes, his weekend rule, his start date, his leave and absence.
        def permitted(i, d, c):
            doc = doctors[i]
            info = availability[doc.get('id')]
            ds = dates[d]
            if ds < info['start'] or ds in info['blocked']:
                return False
            allowed = doc.get('allowedCodes') or []
            if allowed and c not in allowed:
                return False
            if doc.get('worksWeekends') is False:
                if datetime.date(year, month, d + 1).isoweekday() in weekend_wd:
                    return False
            return True

        # Would placing him there break rest, a run limit or the backward rule, on
        # the month as solved? Rule 51 asks what blocked the solution, and this is
        # how the three answers are told apart.
        def blocked_by_rest(i, d, c):
            worked = mine[i]
            if d in worked:
                return False
            if (d - 1) in worked:
                prev = codes[worked[d - 1]]
                if codes[c]['start'] < prev['start'] or not rest_ok(prev, codes[c],
                                                                   min_rest):
                    return True
            if (d + 1) in worked:
                nxt = codes[worked[d + 1]]
                if nxt['start'] < codes[c]['start'] or not rest_ok(codes[c], nxt,
                                                                   min_rest):
                    return True
            run = 1
            k = d - 1
            while k in worked:
                run += 1
                k -= 1
            k = d + 1
            while k in worked:
                run += 1
                k += 1
            if run > max_run:
                return True
            if is_night(c):
                nights_run = 1
                k = d - 1
                while k in worked and is_night(worked[k]):
                    nights_run += 1
                    k -= 1
                k = d + 1
                while k in worked and is_night(worked[k]):
                    nights_run += 1
                    k += 1
                if nights_run > max_nights:
                    return True
            return False

        # Rules 32 and 51: every post left empty is named, with what kept it empty.
        open_posts = []
        for (d, c), u in sorted(uncovered.items()):
            for _ in range(solver.Value(u)):
                open_posts.append((d, c))
        reasons = []
        for d, c in open_posts:
            candidates = [i for i in range(D) if permitted(i, d, c)]
            if not candidates:
                reason = 'no eligible doctor'
            elif card['mode'] == 'days' and dates[d] not in card_days:
                reason = 'the card does not cover that day'
            elif all(blocked_by_rest(i, d, c) for i in candidates):
                reason = 'rest or run limits'
            else:
                reason = 'the numbers'
            reasons.append({'date': dates[d], 'code': c, 'reason': reason})
        out['uncovered'] = reasons
        out['uncoveredCount'] = len(reasons)

        # Rules 26 and 35: the overtime the card actually placed, where it went,
        # who was blocked and what is still unfilled. A placed entry is a post
        # inside the requirement, not a post beyond it: the requirement stays and
        # the ceiling rises to meet it.
        placed = []
        if gap > 0 and card['mode']:
            day_totals = {}
            for i in range(D):
                for d in mine[i]:
                    day_totals[d] = day_totals.get(d, 0) + 1
            for i, doc in enumerate(doctors):
                carried = solver.Value(over[i])
                if not carried:
                    continue
                his = [(d, c) for d, c in mine[i].items()
                       if card['mode'] != 'days' or dates[d] in card_days]
                # Deterministic and explainable: the overtime sits on the
                # thinnest-covered days, earliest first.
                his.sort(key=lambda dc: (day_totals.get(dc[0], 0), dc[0], dc[1]))
                for d, c in his[:carried]:
                    placed.append({'date': dates[d], 'code': c,
                                   'doctorId': doc['id']})
            placed.sort(key=lambda item: (item['date'], item['code'],
                                          item['doctorId']))
        if gap > 0:
            unfilled = max(0, gap - len(placed))
            refused = []
            if card['mode'] and unfilled:
                pool = open_posts
                if card['mode'] == 'days':
                    pool = [(d, c) for (d, c) in open_posts if dates[d] in card_days]
                for i, doc in enumerate(doctors):
                    if card['mode'] == 'perDoctor' and not ot_cap[i]:
                        continue
                    if solver.Value(over[i]):
                        continue
                    possible = [(d, c) for (d, c) in pool if permitted(i, d, c)]
                    if not possible:
                        if card['mode'] == 'days':
                            reason = 'the card sets aside no day he can work'
                        else:
                            reason = ('he cannot work any of the shifts the month '
                                      'leaves open')
                    elif all(blocked_by_rest(i, d, c) for (d, c) in possible):
                        reason = 'rest and run limits leave him no day to take it'
                    else:
                        continue
                    refused.append({'doctorId': doc['id'], 'reason': reason})
            out['overtime'] = {'gap': gap, 'placed': placed, 'refused': refused,
                               'unfilled': unfilled}
    else:
        # Rule 51: a month that cannot be built says which constraint refused it,
        # with the rule, the doctor and the day. A bare INFEASIBLE is not an
        # answer a head can act on, and the app has nowhere to get one from.
        breaches = out.get('fixedBreaches') or []
        if status_name == 'UNKNOWN':
            out['reason'] = (f'the solve ran out of time after {time_limit:g} s '
                             f'without proving a month')
        elif status_name == 'MODEL_INVALID':
            out['reason'] = 'the model was rejected as invalid'
        elif breaches:
            first = breaches[0]
            out['infeasible'] = dict(first)
            out['reason'] = (
                f"no month satisfies the rules: the fixed record breaks rule "
                f"{first['rule']} for {first['doctorId']} on {first['date']} "
                f"({first['detail']})")
        elif requirement > capacity:
            out['reason'] = (
                f'no month satisfies the rules: the cover needs {requirement} '
                f'shifts and the numbers add up to {capacity}')
        else:
            # Nothing in the record and no arithmetic gap explains it, so name the
            # tightest limit that can be measured here rather than three at once: a
            # doctor whose number is out of reach inside the run limit, or the plain
            # fact that the limits and the cover contradict each other and none of
            # them alone could be shown to be the one.
            tight = None
            for doc in doctors:
                info = availability[doc.get('id')]
                free = [d for d in range(n_days) if dates[d] not in info['blocked']]
                bound = len(free) - len(free) // (max_run + 1)
                quota = quotas[doc.get('id')]
                if quota > bound and (tight is None or quota - bound > tight[1]):
                    tight = (doc.get('id'), quota - bound, quota, bound)
            if tight:
                out['infeasible'] = {
                    'rule': 38, 'doctorId': tight[0], 'date': None,
                    'detail': f'his number {tight[2]} cannot be reached inside the '
                              f'run limit: {tight[3]} shifts at most'}
                out['reason'] = (
                    f'no month satisfies the rules: rule 38 leaves {tight[0]} at '
                    f'most {tight[3]} shifts against a number of {tight[2]}')
            else:
                out['reason'] = (
                    f'no month satisfies the rules: {requirement} posts against '
                    f'{capacity} of capacity, no record to blame, and none of the '
                    f'limits alone could be shown to be the one')
    return out


def _better(candidate, current):
    """Which of two attempts is the better month (rule 51's search order)."""
    def rank(result):
        status = result.get('status')
        reachable = 0 if status in ('OPTIMAL', 'FEASIBLE') else 1
        proven = 0 if status == 'OPTIMAL' else 1
        # A month that could be built at all beats one that could not, whatever
        # either reports: an impossible month has no empty posts to count.
        return (reachable, result.get('uncoveredCount') or 0, proven,
                result.get('objective') or 0)
    return candidate if rank(candidate) < rank(current) else current


def solve(config, year, month, time_limit=60.0, seed=None, carried_nights=None,
          cover_slack=False, numbers_hard=False, fixed=None, surplus=None,
          overtime=None, attempts=None, previous_family=None, last_shift=None):
    """Solve a month, and search before calling it short (rule 51).

    A month that comes back with posts left empty has had one arrangement tried.
    Rule 51 does not let the engine drop a number or break rest before it has
    exhausted its arrangements: it redistributes with a different block order and
    retries, and only then reports the month short and says what blocked it. In
    this model the block order is a tie-break inside the objective, so a different
    order is a different seed; the retries are bounded, and the best month wins -
    fewest empty posts, then proven over unproven, then the lower objective. The
    seed the month was actually built with is the one recorded in the result, so
    the month can be regenerated exactly.
    """
    dates = month_dates(year, month)
    # Rule 27: the head's pins are hard constraints like the days already
    # worked, and they arrive in a different field. One list, one validation.
    # A department with no pins is left exactly as it was: fixed keeps whatever
    # it had, so adding this cannot change a month nobody pinned.
    pinned = _pins_as_fixed(config, year, month)
    if pinned:
        fixed = pinned + list(fixed or [])
    capacity = month_capacity(config, year, month, dates)
    requirement = sum(len(day) for day in day_cover(config, year, month, dates))
    max_attempts = 3 if attempts is None else max(1, attempts)
    base_seed = seed if seed is not None else year * 100 + month
    gap = max(0, requirement - capacity)
    best = None
    tried = []
    for attempt in range(max_attempts):
        # The first arrangement gets the whole time limit; a retry gets a share, so
        # a hard month cannot spend three full budgets looking for a better shape.
        share = time_limit if attempt == 0 else max(5.0, time_limit / max_attempts)
        result = _solve_once(
            config, year, month, time_limit=share, seed=base_seed + attempt,
            carried_nights=carried_nights, cover_slack=cover_slack,
            numbers_hard=numbers_hard, fixed=fixed, surplus=surplus,
            last_shift=last_shift,
            overtime=overtime, previous_family=previous_family)
        relaxed_used = False
        if result.get('status') not in ('OPTIMAL', 'FEASIBLE'):
            # Rule 51: before a month is called impossible, let the posts it cannot
            # reach stay empty and name them, rather than refusing the month.
            relaxed = _solve_once(
                config, year, month, time_limit=share, seed=base_seed + attempt,
                carried_nights=carried_nights, cover_slack=cover_slack,
                numbers_hard=numbers_hard, fixed=fixed, surplus=surplus,
                overtime=overtime, allow_uncovered=True,
                last_shift=last_shift,
                previous_family=previous_family)
            relaxed_used = relaxed is not result
            result = _better(relaxed, result)
        tried.append({'attempt': attempt + 1, 'seed': base_seed + attempt,
                      'result': result, 'relaxed': relaxed_used,
                      'edgeApplied': bool(last_shift)})
        best = result if best is None else _better(result, best)
        # The search is for a month that is short for a reason a different
        # arrangement could fix. A month short by exactly its arithmetic gap
        # (capacity below requirement) cannot be fixed by re-ordering anything, so
        # it is not retried: three passes over a month that is short by design
        # would triple the wait for the same answer.
        # A month that is already as complete as the arithmetic allows needs no
        # second arrangement: the search exists to rescue a month left short, not to
        # prove a complete one optimal, and a second pass costs a second solve.
        if (best.get('status') in ('OPTIMAL', 'FEASIBLE')
                and (best.get('uncoveredCount') or 0) <= gap):
            break
    # Rule 40: a search that cannot say what it tried is a search nobody can audit.
    # Every arrangement is listed with its own numbers and the reason it was kept or
    # refused, and a month that was never re-tried says why not.
    arrangements = []
    for item in tried:
        result = item['result']
        accepted = result is best
        entry = {'attempt': item['attempt'], 'seed': item['seed'],
                 'status': result.get('status'),
                 'uncovered': result.get('uncoveredCount') or 0,
                 'objective': result.get('objective'),
                 'edgeApplied': item.get('edgeApplied', False),
                 'engineReason': result.get('reason'),
                 'accepted': accepted}
        if accepted:
            if len(tried) == 1:
                if gap and (result.get('uncoveredCount') or 0) <= gap:
                    entry['reason'] = ('the only arrangement tried: the month is short '
                                       'by exactly its capacity gap, which no '
                                       'arrangement can change')
                else:
                    entry['reason'] = 'the only arrangement tried'
            else:
                entry['reason'] = f'the best of {len(tried)}'
        else:
            kept = best or {}
            if result.get('status') not in ('OPTIMAL', 'FEASIBLE'):
                entry['reason'] = 'refused: the month could not be built'
            elif (result.get('uncoveredCount') or 0) > (kept.get('uncoveredCount') or 0):
                entry['reason'] = 'refused: more posts left empty'
            elif (result.get('objective') or 0) > (kept.get('objective') or 0):
                entry['reason'] = 'refused: a higher score for the same month'
            else:
                entry['reason'] = 'refused: no better than the month kept'
        if item['relaxed']:
            entry['relaxed'] = True
        arrangements.append(entry)
    if best is not None:
        best['arrangements'] = arrangements
        best['arrangementsTried'] = len(arrangements)
        best['arrangementsRefused'] = sum(1 for a in arrangements if not a['accepted'])
    return best


if __name__ == '__main__':
    path, year, month = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    limit = 60.0
    if '--time-limit' in sys.argv:
        limit = float(sys.argv[sys.argv.index('--time-limit') + 1])
    config = json.load(open(path))
    result = solve(config, year, month, time_limit=limit, seed=year * 100 + month)
    print(json.dumps({k: v for k, v in result.items() if k != 'assignments'},
                     indent=2))
    json.dump(result, open(f'/tmp/cpsat_{year}_{month}.json', 'w'), indent=1)
