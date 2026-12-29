"""The surplus: where it was planned, where it was worked, and the difference.

One defect this file pins, measured on 29 December 2026: `plan_surplus` chose the
days before the solve and knew nothing about who could work them, so a surplus
post could be planned onto a day every doctor was out of. The solve then left it
empty and the result still reported `surplusUnplaced: 0`, because that number was
the plan's own leftovers and never the month's.

Run with: python3 -m unittest test_surplus_plan -v
"""
import unittest

import cpsat_engine

TIME_LIMIT = 60.0


def _config(targets=(4, 4), blocked=('2027-02-22',)):
    return {
        'id': 'test',
        'weekendDays': [5, 6],
        # One post a day, Mondays only: 1, 8, 15 and 22 February 2027.
        'coverage': {str(w): (['A'] if w == 1 else []) for w in range(1, 8)},
        'shiftCodes': [{'code': 'A', 'start': '07:00', 'end': '15:00'}],
        'rules': {'maxConsecutiveShifts': 6, 'minRestHours': 11,
                  'noBackwardShiftWithoutDayOff': True},
        'doctors': [
            {'id': f'd{i + 1}', 'name': f'D{i + 1}', 'targetShifts': t,
             'leave': [{'from': day, 'to': day} for day in blocked]}
            for i, t in enumerate(targets)
        ],
    }


class SurplusPlanTest(unittest.TestCase):
    def test_a_surplus_post_is_not_planned_where_nobody_can_work_it(self):
        surplus = {'distributable': ['A'], 'order': [{'code': 'A', 'weekday': 1}]}
        result = cpsat_engine.solve(_config(), 2027, 2, time_limit=TIME_LIMIT,
                                    seed=1, surplus=surplus)
        # Four Mondays, four surplus posts: the 22nd is a day both doctors are out
        # of, so three are planned and one is named as unplaced.
        self.assertEqual(3, result['surplusPlanned'])
        self.assertEqual(3, result['surplusFilled'])
        self.assertEqual(1, result['surplusUnplaced'])
        # The cover post on the 22nd is the one nobody can take, and it is named.
        self.assertEqual(1, result['uncoveredCount'])
        self.assertEqual('2027-02-22', result['uncovered'][0]['date'])
        self.assertEqual(6, len(result['assignments']))

    def test_a_planned_post_that_could_not_be_worked_is_counted(self):
        # Same month, but the plan is forced onto the blocked day by hand: the
        # month is still built, and the post it could not fill is counted, not
        # reported as placed.
        config = _config()
        result = cpsat_engine.solve(config, 2027, 2, time_limit=TIME_LIMIT,
                                    seed=1,
                                    surplus={'distributable': ['A'], 'order': []})
        # Four surplus posts, three places a doctor can take one: the month is
        # built cleanly and the fourth is named, in the count and in the sentence.
        self.assertEqual(3, result['surplusFilled'])
        self.assertEqual(1, result['surplusUnplaced'])
        self.assertEqual(1, result['uncoveredCount'])
        self.assertIn('could not be placed', result['surplusNotice'] or '')


if __name__ == '__main__':
    unittest.main()
