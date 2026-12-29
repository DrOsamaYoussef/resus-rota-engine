"""A month whose doctors carried nights is not called impossible.

Measured on 29 December 2026: the fairness deviation variable was bounded by the
month's own days (`D * n_days`) while the count it measures includes the nights
carried from the month before. A carried run large enough to push the deviation
past that bound made the model INFEASIBLE, so the engine said "no month" where a
month existed.

Run with: python3 -m unittest test_carried_nights -v
"""
import unittest

import cpsat_engine

TIME_LIMIT = 5.0


def _config():
    return {
        'id': 'test',
        'weekendDays': [5, 6],
        'coverage': {str(w): ['A'] for w in range(1, 8)},
        'shiftCodes': [{'code': 'A', 'start': '07:00', 'end': '15:00'}],
        'rules': {'maxConsecutiveShifts': 6, 'minRestHours': 11},
        'doctors': [{'id': 'd1', 'name': 'D1', 'targetShifts': 14},
                    {'id': 'd2', 'name': 'D2', 'targetShifts': 14}],
    }


class CarriedNightsTest(unittest.TestCase):
    def test_a_long_carried_run_does_not_make_the_month_impossible(self):
        result = cpsat_engine.solve(_config(), 2027, 2, time_limit=TIME_LIMIT,
                                    seed=1, carried_nights={'d1': 200})
        self.assertIn(result['status'], ('OPTIMAL', 'FEASIBLE'))
        self.assertIsNotNone(result['maxDeviationScaled'])

    def test_the_month_reads_the_same_with_nothing_carried(self):
        result = cpsat_engine.solve(_config(), 2027, 2, time_limit=TIME_LIMIT,
                                    seed=1, carried_nights={'d1': 0})
        self.assertIn(result['status'], ('OPTIMAL', 'FEASIBLE'))


if __name__ == '__main__':
    unittest.main()
