"""Rule 21 at the engine: a day may set its own cover.

test_day_cover_request.json is a real request body, captured from the app. Its
config carries the weekday cover plus two dates that set their own:

  2027-01-05 asks for five posts  (its weekday asks for four)
  2027-01-06 asks for one post    (its weekday also asks for four)

so the month asks for 127 posts. Thirty-one days of the weekday cover alone is
124, and 129 is what the weekday reading gives - which is what the engine
answered before this test existed.

The surplus posts are a separate thing and are not a defect: the doctors' numbers
sum to 129, the cover is 127, and rule 33 has the engine place those two surplus
posts from the department's own order. So a day carries its cover plus whatever
surplus was planned for it, and never a post its cover did not ask for.

Run with: python3 -m unittest test_day_cover -v
"""
import calendar
import collections
import datetime
import json
import unittest

import cpsat_engine

TIME_LIMIT = 180.0


def _probe():
    with open('test_day_cover_request.json') as handle:
        return json.load(handle)


def _cover(config, year, month):
    """The cover each day asks for, worked out from the request alone."""
    own = config.get('dayCover') or {}
    cover = {}
    for d in range(1, calendar.monthrange(year, month)[1] + 1):
        ds = f'{year:04d}-{month:02d}-{d:02d}'
        if ds in own:
            cover[ds] = list(own[ds])
        else:
            weekday = datetime.date(year, month, d).isoweekday()
            cover[ds] = list(config['coverage'][str(weekday)])
    return cover


class DayCoverTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        probe = _probe()
        cls.config = probe['config']
        cls.cover = _cover(cls.config, probe['year'], probe['month'])
        cls.result = cpsat_engine.solve(
            cls.config, probe['year'], probe['month'],
            time_limit=TIME_LIMIT, seed=probe.get('seed'))
        cls.per_day = collections.Counter(
            a['date'] for a in cls.result['assignments'])
        cls.surplus = cls.result.get('surplusPerDay') or {}

    def test_the_month_asks_for_the_days_own_cover(self):
        self.assertEqual(
            127, self.result['posts'],
            'the month asks for 127 posts: the weekday cover, with the two days '
            'that set their own counted instead of their weekday')

    def test_the_fifth_asks_for_five_and_gets_five(self):
        self.assertEqual(5, len(self.cover['2027-01-05']))
        self.assertEqual(
            5, self.per_day['2027-01-05'] + self.surplus.get('2027-01-05', 0),
            '2027-01-05 sets five posts of its own')

    def test_the_sixth_asks_for_one_and_gets_one(self):
        self.assertEqual(1, len(self.cover['2027-01-06']))
        self.assertEqual(
            1, self.per_day['2027-01-06'] - self.surplus.get('2027-01-06', 0),
            '2027-01-06 sets one post of its own')

    def test_no_day_carries_a_post_it_does_not_ask_for(self):
        for ds in sorted(self.cover):
            asked = len(self.cover[ds]) + self.surplus.get(ds, 0)
            self.assertEqual(
                asked, self.per_day[ds],
                f'{ds} asks for {len(self.cover[ds])} and carries '
                f'{self.surplus.get(ds, 0)} surplus posts')

    def test_the_surplus_is_capacity_over_cover(self):
        self.assertEqual(
            self.result['capacity'] - 127, sum(self.surplus.values()),
            'the surplus is what the doctors must achieve over what the cover asks')


if __name__ == '__main__':
    unittest.main()
