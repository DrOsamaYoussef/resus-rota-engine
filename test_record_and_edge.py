"""The record is not renegotiated, the edge is not dropped, and a month that
cannot be built says why.

Three defects this file pins, all measured on 29 December 2026:

1. `solve()`'s relaxed attempt (`allow_uncovered=True`) did not carry
   `last_shift`, so a month whose first attempt failed was rebuilt with the month
   edge switched off and reported as proven. The edge is now carried by every
   attempt, and every arrangement says so (`edgeApplied`).
2. A fixed record (a day already worked, or the head's pin) that breaks rest or a
   run limit made the whole month INFEASIBLE. Rule 27 says the record is not
   renegotiated, so the caps now count only the days the record leaves free, and
   the record's own breach is named in `fixedBreaches`.
3. An INFEASIBLE result carried no sentence at all. It now carries `reason`,
   naming the rule, the doctor and the day when the record is to blame, and the
   arithmetic when the cover and the numbers cannot meet.

Run with: python3 -m unittest test_record_and_edge -v
"""
import unittest

import cpsat_engine

TIME_LIMIT = 60.0

CODES = [
    {'code': 'A', 'start': '07:00', 'end': '15:00'},
    {'code': 'B', 'start': '15:00', 'end': '23:00'},
    {'code': 'C', 'start': '23:00', 'end': '07:00'},
]


def _config(doctors=7, posts=('A', 'B', 'C'), target=18):
    return {
        'id': 'test',
        'weekendDays': [5, 6],
        'coverage': {str(w): list(posts) for w in range(1, 8)},
        'shiftCodes': [dict(c) for c in CODES],
        'rules': {'maxConsecutiveShifts': 5, 'maxConsecutiveNights': 4,
                  'minRestHours': 11, 'noBackwardShiftWithoutDayOff': True},
        'doctors': [{'id': f'd{i}', 'name': f'D{i}', 'targetShifts': target}
                    for i in range(1, doctors + 1)],
    }


class RecordBreachTest(unittest.TestCase):
    def test_a_record_of_c_then_a_is_named_not_refused(self):
        fixed = [{'date': '2027-01-01', 'code': 'C', 'doctorId': 'd1'},
                 {'date': '2027-01-02', 'code': 'A', 'doctorId': 'd1'}]
        result = cpsat_engine.solve(_config(), 2027, 1, time_limit=TIME_LIMIT,
                                    seed=1, fixed=fixed)
        self.assertIn(result['status'], ('OPTIMAL', 'FEASIBLE'))
        breaches = result['fixedBreaches']
        self.assertEqual(1, len(breaches))
        self.assertEqual(41, breaches[0]['rule'])
        self.assertEqual('d1', breaches[0]['doctorId'])
        self.assertEqual('2027-01-02', breaches[0]['date'])
        on_days = {(a['date'], a['code']) for a in result['assignments']
                   if a['doctorId'] == 'd1'}
        self.assertIn(('2027-01-01', 'C'), on_days)
        self.assertIn(('2027-01-02', 'A'), on_days)

    def test_six_pinned_days_in_a_row_are_named_not_refused(self):
        config = _config()
        config['doctors'][0]['pins'] = [
            {'date': f'2027-01-0{d}', 'code': 'A'} for d in range(1, 7)]
        result = cpsat_engine.solve(config, 2027, 1, time_limit=TIME_LIMIT,
                                    seed=1)
        self.assertIn(result['status'], ('OPTIMAL', 'FEASIBLE'))
        rules = {b['rule'] for b in result['fixedBreaches']}
        self.assertIn(38, rules)

    def test_a_record_that_opens_against_the_previous_month_is_named(self):
        config = _config()
        fixed = [{'date': '2027-01-01', 'code': 'A', 'doctorId': 'd1'}]
        last_shift = {'d1': {'date': '2026-12-31', 'code': 'C',
                             'end': '2027-01-01T07:00:00',
                             'trailingNights': 0, 'trailingWorkDays': 0}}
        result = cpsat_engine.solve(config, 2027, 1, time_limit=TIME_LIMIT,
                                    seed=1, fixed=fixed,
                                    last_shift=last_shift)
        self.assertIn(result['status'], ('OPTIMAL', 'FEASIBLE'))
        rules = {b['rule'] for b in result['fixedBreaches']}
        self.assertIn(44, rules)
        self.assertTrue(result['edgeApplied'])


class EdgeIsNeverDroppedTest(unittest.TestCase):
    def test_every_attempt_carries_the_edge(self):
        # The wiring, without a slow month: the relaxed attempt must be handed
        # the same last_shift the strict one was. Before the fix it was handed
        # every other parameter and not this one, so a month whose first attempt
        # failed was rebuilt with the month edge switched off and reported as
        # proven.
        seen = []
        original = cpsat_engine._solve_once

        def spy(config, year, month, **kwargs):
            seen.append(kwargs)
            return {'status': 'INFEASIBLE', 'uncoveredCount': 0,
                    'assignments': [], 'objective': None, 'reason': None}

        cpsat_engine._solve_once = spy
        try:
            cpsat_engine.solve(_config(), 2027, 1, time_limit=5.0, seed=1,
                               last_shift={'d1': {'date': '2026-12-31',
                                                  'code': 'C',
                                                  'end': '2027-01-01T07:00:00'}})
        finally:
            cpsat_engine._solve_once = original
        self.assertGreaterEqual(len(seen), 2,
                                'a failed first attempt is retried with the '
                                'posts allowed to stay empty')
        self.assertTrue(seen[1].get('allow_uncovered'))
        for call in seen:
            self.assertIsNotNone(
                call.get('last_shift'),
                'an attempt that drops the edge builds a month with no month '
                'edge at all, and says nothing')

    def test_a_rest_day_at_the_edge_leaves_the_first_day_open(self):
        # Every doctor comes off four nights and five working days, so the first
        # day is a rest day for all of them: the posts it asks for stay open and
        # are named, rather than being filled by ignoring the edge.
        last_shift = {f'd{i}': {'date': '2026-12-31', 'code': 'C',
                                'end': '2027-01-01T07:00:00',
                                'trailingNights': 4, 'trailingWorkDays': 5}
                      for i in range(1, 5)}
        result = cpsat_engine.solve(_config(doctors=4, target=14), 2027, 2,
                                    time_limit=10.0, seed=1,
                                    last_shift=last_shift)
        self.assertIn(result['status'], ('OPTIMAL', 'FEASIBLE'))
        self.assertTrue(result['edgeApplied'])
        for arrangement in result['arrangements']:
            self.assertTrue(arrangement['edgeApplied'])
        first_day = [u for u in result['uncovered']
                     if u['date'] == '2027-02-01']
        self.assertEqual(3, len(first_day),
                         'three posts, and nobody may work any of them on the '
                         'day after a night run')
        self.assertTrue(result['boundary'][0]['known'])


class InfeasibleSaysWhyTest(unittest.TestCase):
    def test_the_arithmetic_is_named(self):
        config = _config(doctors=1, target=18)
        result = cpsat_engine._solve_once(config, 2027, 1, time_limit=20.0,
                                          seed=1, allow_uncovered=False)
        self.assertEqual('INFEASIBLE', result['status'])
        self.assertIn('the cover needs', result['reason'])
        self.assertIn('the numbers add up to 18', result['reason'])

    def test_the_record_is_named(self):
        config = _config(doctors=2, target=18)
        fixed = [{'date': '2027-01-01', 'code': 'C', 'doctorId': 'd1'},
                 {'date': '2027-01-02', 'code': 'A', 'doctorId': 'd1'}]
        result = cpsat_engine._solve_once(config, 2027, 1, time_limit=20.0,
                                          seed=1, fixed=fixed,
                                          allow_uncovered=False)
        self.assertEqual('INFEASIBLE', result['status'])
        self.assertIn('rule 41', result['reason'])
        self.assertIn('d1', result['reason'])
        self.assertEqual(41, result['infeasible']['rule'])


if __name__ == '__main__':
    unittest.main()
