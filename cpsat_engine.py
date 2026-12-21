"""Resus-Rota's real engine: CP-SAT over the department's own settings.

Reads the app's DepartmentConfig JSON and a month, and returns a month the app
can load: the same shape the greedy fallback produces, so the screens do not
change when the engine behind them does.

Pinned: ortools 9.15.6755, one worker, the seed given, the solver version and the
status recorded with the month.

Fixed assignments (optional, `fixed=`): {date, code, doctorId} entries the month
must contain exactly as handed in - the days already worked, which rule 27 does
not allow the engine to move. Omitted, the solve is exactly what it was before.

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
    the solver builds the rest around it. Everything that can be contradicted
    without solving is checked here, so the client is told which day, which
    doctor and which rule is the problem instead of being handed an infeasible
    month with no explanation.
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
    cover = {}
    for k, ds in enumerate(dates):
        wd = datetime.date(year, month, k + 1).isoweekday()
        cover[ds] = config['coverage'][str(wd)]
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
        if code not in cover[ds]:
            raise ValueError(f'{where}: {code} is not on the cover that day')
        doc = doctors[doc_index[doc_id]]
        allowed = doc.get('allowedCodes') or []
        if allowed and code not in allowed:
            raise ValueError(f'{where}: {doc_id} may only work ' + ', '.join(allowed))
        if doc.get('worksWeekends') is False:
            wd = datetime.date(year, month, date_index[ds] + 1).isoweekday()
            if wd in weekend_wd:
                raise ValueError(f'{where}: {doc_id} does not work weekends')
        if ds in (doc.get('unavailableDates') or []):
            raise ValueError(f'{where}: {doc_id} is unavailable that day')
        key = (doc_id, ds)
        if key in seen and seen[key] != code:
            raise ValueError(f'{where}: {doc_id} is fixed twice that day '
                             f'({seen[key]} and {code})')
        if key in seen:
            continue
        seen[key] = code
        out.append({'date': ds, 'code': code, 'doctorId': doc_id})
    counts = {}
    for item in out:
        key = (item['date'], item['code'])
        counts[key] = counts.get(key, 0) + 1
    for (ds, code), count in counts.items():
        need = cover[ds].count(code)
        if count > need:
            raise ValueError(f'{count} fixed assignments for {code} on {ds} '
                             f'but the cover has {need}')
    return out


def plan_surplus(config, year, month, surplus):
    """Decide where the surplus posts go, before the solve.

    Rule 33 as amended: the surplus is capacity - cover, and the department's own
    order decides the placement, so where a surplus post goes is arithmetic, not
    an optimisation. The solver's job is who works it, never where it goes.

    A code the department has not marked distributable never carries a surplus
    post, whatever the order says. A row whose weekday does not match, or whose
    code is not on that day's cover, is skipped rather than mis-placed.
    """
    codes = [c['code'] for c in config.get('shiftCodes', [])]
    code_order = {c: i for i, c in enumerate(codes)}
    n_days = calendar.monthrange(year, month)[1]
    dates = [f'{year:04d}-{month:02d}-{d:02d}' for d in range(1, n_days + 1)]
    covers = []
    for d in range(n_days):
        wd = datetime.date(year, month, d + 1).isoweekday()
        covers.append(config['coverage'][str(wd)])
    capacity = sum(int(doc.get('targetShifts') or 0)
                   for doc in config.get('doctors', []))
    cover_total = sum(len(day) for day in covers)
    S = capacity - cover_total
    empty = {'slots': [], 'unplaced': 0, 'perDay': {}, 'perCode': {},
             'gap': {'days': 0, 'shifts': 0}, 'planned': 0,
             'orderRows': [], 'fallback': 0, 'weekdays': {}}
    if not surplus or S <= 0:
        return empty
    dist = []
    for code in surplus.get('distributable') or []:
        if code not in code_order:
            raise ValueError(
                f'surplus.distributable names an unknown shift code {code!r}')
        dist.append(code)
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
    # First pass: the order, top to bottom, earliest matching day first.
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
            slots.append((d, code))
            row_placed[position] += 1
    # Second pass: the days left, thinnest cover first, each day's own first code.
    fallback = 0
    if len(slots) < S:
        taken = {d for d, _ in slots}
        ranked = sorted(range(n_days),
                        key=lambda d: (len(covers[d]), d,
                                       code_order.get(covers[d][0], len(codes))))
        for d in ranked:
            if len(slots) >= S:
                break
            if d in taken:
                continue
            code = covers[d][0]
            if code not in dist:
                continue
            slots.append((d, code))
            fallback += 1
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


def solve(config, year, month, time_limit=60.0, seed=None,
          carried_nights=None, cover_slack=False, numbers_hard=False, fixed=None,
          surplus=None):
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
    posts = []
    for d in range(n_days):
        wd = datetime.date(year, month, d + 1).isoweekday()
        posts.append(config['coverage'][str(wd)])

    def is_night(code):
        if codes[code]['night']:
            return True
        s = codes[code]['start']
        return s >= night_start or s < night_end

    m = cp_model.CpModel()
    D = len(doctors)
    x = {}
    for i in range(D):
        for d in range(n_days):
            for c in set(posts[d]):
                x[i, d, c] = m.NewBoolVar(f'x_{i}_{d}_{c}')
    work = {}
    for i in range(D):
        for d in range(n_days):
            w = m.NewBoolVar(f'w_{i}_{d}')
            terms = [x[i, d, c] for c in set(posts[d]) if (i, d, c) in x]
            m.Add(sum(terms) == w)
            work[i, d] = w

    # Rule 33 as amended: where a surplus post goes is settled before the solve
    # (plan_surplus), so the cover is an exact equality here - need plus whatever
    # the plan put on that day and code - and the extras variable that used to
    # absorb a per-day allowance is gone. cover_slack is the older mode that lets
    # the cover give a post away; it keeps its own variable and the service never
    # asks for it.
    plan = plan_surplus(config, year, month, surplus)
    planned = {}
    for d, code in plan['slots']:
        planned[(d, code)] = planned.get((d, code), 0) + 1
    extras = {}
    give = {}
    for d in range(n_days):
        for c in set(posts[d]):
            need = posts[d].count(c)
            holders = [x[i, d, c] for i in range(D) if (i, d, c) in x]
            if cover_slack:
                # The cover may give (a post nobody fills) or take (a post put on
                # to meet the numbers), each at unit cost: whichever direction the
                # month is short in, this reports the smallest set.
                e = m.NewBoolVar(f'e_{d}_{c}')
                extras[d, c] = e
                g = m.NewIntVar(0, need, f'give_{d}_{c}')
                give[d, c] = g
                m.Add(sum(holders) + g - e == need)
                continue
            m.Add(sum(holders) == need + planned.get((d, c), 0))

    # A doctor's own restrictions: the codes he may work, and whether he works
    # weekends at all (rule 25).
    weekend_wd = set(config.get('weekendDays') or [5, 6])
    for i, doc in enumerate(doctors):
        allowed = doc.get('allowedCodes') or []
        if allowed:
            for d in range(n_days):
                for c in set(posts[d]):
                    if c not in allowed and (i, d, c) in x:
                        m.Add(x[i, d, c] == 0)
        if doc.get('worksWeekends') is False:
            for d in range(n_days):
                if datetime.date(year, month, d + 1).isoweekday() in weekend_wd:
                    for c in set(posts[d]):
                        if (i, d, c) in x:
                            m.Add(x[i, d, c] == 0)

    # Fixed assignments (rule 27): the days already worked come back exactly as
    # they were handed in. Hard constraints, not preferences - the validator has
    # already refused anything that contradicts the cover, the doctor's own codes,
    # the weekend rule or his unavailable days, so what is left is only the
    # coupling with rest, run length and the numbers.
    fixed_list = normalize_fixed(config, year, month, fixed)
    date_index = {ds: k for k, ds in enumerate(dates)}
    doc_index = {doc.get('id'): i for i, doc in enumerate(doctors)}
    for item in fixed_list:
        m.Add(x[doc_index[item['doctorId']], date_index[item['date']],
                item['code']] == 1)

    for i, doc in enumerate(doctors):
        for key in doc.get('unavailableDates', []):
            if key in dates:
                d = dates.index(key)
                for c in set(posts[d]):
                    if (i, d, c) in x:
                        m.Add(x[i, d, c] == 0)

    for i in range(D):
        for s in range(n_days - max_run):
            m.Add(sum(work[i, s + k] for k in range(max_run + 1)) <= max_run)
        for s in range(n_days - max_nights):
            window = [x[i, d, c] for d in range(s, s + max_nights + 1)
                      for c in set(posts[d])
                      if (i, d, c) in x and is_night(c)]
            if window:
                m.Add(sum(window) <= max_nights)

    # Rest, and the backward-shift rule: a shift may not start earlier than the
    # one worked the day before unless the doctor had a day off in between
    # (rule 41: no C then A next morning, and the same for any pair that moves
    # backwards).
    for i in range(D):
        for d in range(n_days - 1):
            for cp in set(posts[d]):
                for cn in set(posts[d + 1]):
                    if (i, d, cp) in x and (i, d + 1, cn) in x:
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
    max_hours_day = rules.get('maxHoursPerDay')
    max_hours_week = rules.get('maxHoursPerWeek')
    max_hours_month = rules.get('maxHoursPerMonth')
    max_off_row = rules.get('maxDaysOffInRow')
    for i in range(D):
        terms_all = [(d, c) for d in range(n_days) for c in set(posts[d])
                     if (i, d, c) in x]
        if max_hours_day:
            for d in range(n_days):
                terms = [(dd, c) for (dd, c) in terms_all if dd == d]
                if terms:
                    m.Add(sum(int(dur[c] / 60) * x[i, dd, c]
                              for (dd, c) in terms) <= max_hours_day)
        if max_hours_week:
            for start in range(0, n_days - 6):
                terms = [(dd, c) for (dd, c) in terms_all
                         if start <= dd < start + 7]
                if terms:
                    m.Add(sum(int(dur[c] / 60) * x[i, dd, c]
                              for (dd, c) in terms) <= max_hours_week)
        if max_hours_month:
            m.Add(sum(int(dur[c] / 60) * x[i, dd, c]
                      for (dd, c) in terms_all) <= max_hours_month)
        # Rule 39's days-off cap is reported, not enforced (rules 37 and 39, and
        # rule 11: the engine does not relax or add of its own accord). The
        # validator measures it and the month screen shows it.

    short = {}
    over = {}
    for i, doc in enumerate(doctors):
        terms = [x[ii, d, c] for (ii, d, c) in x if ii == i]
        target = doc['targetShifts']
        s = m.NewIntVar(0, target, f'short_{i}')
        o = m.NewIntVar(0, 40, f'over_{i}')
        short[i] = s
        over[i] = o
        if numbers_hard:
            m.Add(sum(terms) == target)
        else:
            m.Add(sum(terms) + s - o == target)

    nights = {}
    for i in range(D):
        terms = [x[i, d, c] for d in range(n_days) for c in set(posts[d])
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
    maxdev = m.NewIntVar(0, D * n_days, 'max_deviation')
    for i in range(D):
        m.Add(maxdev >= D * total_nights[i] - S)
        m.Add(maxdev >= S - D * total_nights[i])

    # Lexicographic, in the rule 45 order: the numbers first, then the cover
    # (an extra post is worse than a spare night), then fairness as min-max, and
    # only then the tie-break that spreads nights evenly.
    give_cost = (sum(give.values()) + sum(extras.values())) if give else 0
    m.Minimize(
        100000000 * give_cost
        + 100000000 * sum(short.values())
        + 100000000 * sum(over.values())
        + 1000000 * sum(extras.values())
        + 1000 * maxdev
        + 10 * spread
        + sum(nights.values())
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
        'posts': sum(len(p) for p in posts),
        'doctors': D,
        'days': n_days,
        'fixedAssignments': fixed_list,
        'assignments': [],
        'nightsPerDoctor': {},
        'nightsSpread': None,
        'short': {},
        'over': {},
        'surplusPerDay': plan['perDay'],
        'surplusPerCode': plan['perCode'],
        'surplusUnplaced': plan['unplaced'],
        'surplusFairnessGap': plan['gap'],
        'surplusOrder': plan['orderRows'],
        'surplusFallback': plan['fallback'],
        'surplusWeekdays': plan['weekdays'],
        'objective': None,
    }
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        for (i, d, c), var in x.items():
            if solver.Value(var):
                out['assignments'].append(
                    {'date': dates[d], 'code': c, 'doctorId': doctors[i]['id']})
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
    return out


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
