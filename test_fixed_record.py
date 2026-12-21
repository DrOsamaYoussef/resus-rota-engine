"""A fixed assignment is a record of what happened, not a request (rule 27).

His December refused to build because it carries two doctors fixed on A on
1 December while that day's cover asks for one:

    bad request: 2 fixed assignments for A on 2026-12-01 but the cover has 1

A day already worked is never changed by a rebuild, so a fixed assignment must
be accepted even when it exceeds the day's cover, and even when its code is not
on that day's cover at all. What still refuses is what would place a person
somewhere he cannot be: an unknown doctor, an unknown shift code, a day he is
unavailable.

The extra post a fixed record puts on a day is counted once: it raises the
month's requirement, and the surplus (capacity - requirement) shrinks by the
same amount, so the month does not plan a surplus post on top of it.

Run with: python3 -m unittest test_fixed_record -v
"""
import calendar
import collections
import json
import unittest

import cpsat_engine

TIME_LIMIT = 180.0
# 2027-01-06 sets its own cover of one post, A. Two doctors fixed on A there is
# the same shape as his 1 December.
ONE_POST_DAY = '2027-01-06'


def _probe():
    with open('test_day_cover_request.json') as handle:
        return json.load(handle)


def _cover_total(config, year, month):
    own = config.get('dayCover') or {}
    total = 0
    for d in range(1, calendar.monthrange(year, month)[1] + 1):
        ds = f'{year:04d}-{month:02d}-{d:02d}'
        if ds in own:
            total += len(own[ds])
        else:
            import datetime
            total += len(config['coverage'][str(datetime.date(year, month, d).isoweekday())])
    return total


class FixedRecordTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = _probe()
        cls.config = cls.probe['config']
        cls.two_fixed = [
            {'date': ONE_POST_DAY, 'code': 'A', 'doctorId': 'd2'},
            {'date': ONE_POST_DAY, 'code': 'A', 'doctorId': 'd3'},
        ]

    def test_the_validator_accepts_two_fixed_on_a_one_post_day(self):
        out = cpsat_engine.normalize_fixed(
            self.config, 2027, 1, list(self.two_fixed))
        self.assertEqual(2, len(out))

    def test_the_validator_accepts_a_code_the_cover_does_not_ask_for(self):
        out = cpsat_engine.normalize_fixed(
            self.config, 2027, 1,
            [{'date': ONE_POST_DAY, 'code': 'C', 'doctorId': 'd3'}])
        self.assertEqual('C', out[0]['code'])

    def test_the_month_builds_with_two_fixed_on_a_one_post_day(self):
        result = cpsat_engine.solve(
            self.config, 2027, 1, time_limit=TIME_LIMIT, seed=1,
            fixed=list(self.two_fixed))
        self.assertEqual('OPTIMAL', result['status'])
        on_day = [(a['code'], a['doctorId']) for a in result['assignments']
                  if a['date'] == ONE_POST_DAY]
        self.assertEqual([('A', 'd2'), ('A', 'd3')], sorted(on_day))

    def test_the_month_builds_with_a_fixed_code_the_cover_does_not_ask_for(self):
        result = cpsat_engine.solve(
            self.config, 2027, 1, time_limit=TIME_LIMIT, seed=1,
            fixed=[{'date': ONE_POST_DAY, 'code': 'C', 'doctorId': 'd3'}])
        self.assertEqual('OPTIMAL', result['status'])
        on_day = [a['code'] for a in result['assignments']
                  if a['date'] == ONE_POST_DAY]
        self.assertIn('C', on_day,
                      'the code that was worked is on the day even though the '
                      'cover does not list it')
        self.assertEqual(1 + result['surplusPerDay'].get(ONE_POST_DAY, 0),
                         on_day.count('A'),
                         'the cover post plus whatever surplus was planned there')

    def test_the_extra_fixed_post_is_counted_once(self):
        result = cpsat_engine.solve(
            self.config, 2027, 1, time_limit=TIME_LIMIT, seed=1,
            fixed=list(self.two_fixed))
        cover_total = _cover_total(self.config, 2027, 1)
        self.assertEqual(cover_total + 1, result['posts'],
                         'the day asks one post and carries two: one extra post')
        self.assertEqual(result['capacity'] - result['posts'],
                         sum(result['surplusPerDay'].values()),
                         'the surplus is capacity - requirement, with the fixed '
                         'extra already inside the requirement')

    def test_a_fixed_day_he_is_unavailable_still_refuses(self):
        config = json.loads(json.dumps(self.config))
        config['doctors'][1]['unavailableDates'] = [ONE_POST_DAY]
        with self.assertRaises(ValueError) as caught:
            cpsat_engine.normalize_fixed(
                config, 2027, 1,
                [{'date': ONE_POST_DAY, 'code': 'A', 'doctorId': 'd2'}])
        self.assertIn('is unavailable that day', str(caught.exception))

    def test_an_unknown_doctor_still_refuses(self):
        with self.assertRaises(ValueError) as caught:
            cpsat_engine.normalize_fixed(
                self.config, 2027, 1,
                [{'date': ONE_POST_DAY, 'code': 'A', 'doctorId': 'nobody'}])
        self.assertIn('unknown doctor', str(caught.exception))

    def test_an_unknown_shift_code_still_refuses(self):
        with self.assertRaises(ValueError) as caught:
            cpsat_engine.normalize_fixed(
                self.config, 2027, 1,
                [{'date': ONE_POST_DAY, 'code': 'Z', 'doctorId': 'd2'}])
        self.assertIn('unknown shift code', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
