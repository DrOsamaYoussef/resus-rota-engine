"""A month that cannot be built names the limit that stopped it.

Measured on 29 December 2026: when the record broke a limit that `record_breaches`
did not measure - an hours cap, here - the INFEASIBLE result carried one sentence
naming three possible culprits at once ("an hours cap or a limit that cannot be
met") and no doctor, no day and no rule. The head could not act on it.

Run with: python3 -m unittest test_infeasible_names -v
"""
import unittest

import cpsat_engine

TIME_LIMIT = 60.0


def _config():
    return {
        'id': 'test',
        'weekendDays': [5, 6],
        'coverage': {str(w): ['A'] for w in range(1, 8)},
        'shiftCodes': [{'code': 'A', 'start': '07:00', 'end': '15:00'}],
        'rules': {'maxConsecutiveShifts': 6, 'minRestHours': 11,
                  'maxHoursPerDay': 4},
        'doctors': [{'id': 'd1', 'name': 'D1', 'targetShifts': 10},
                    {'id': 'd2', 'name': 'D2', 'targetShifts': 10}],
    }


class InfeasibleNamesTest(unittest.TestCase):
    def test_a_record_that_breaks_the_hours_cap_is_named(self):
        fixed = [{'date': '2027-02-03', 'code': 'A', 'doctorId': 'd1'}]
        result = cpsat_engine.solve(_config(), 2027, 2, time_limit=TIME_LIMIT,
                                    seed=1, fixed=fixed)
        self.assertEqual('INFEASIBLE', result['status'])
        self.assertEqual(29, result['infeasible']['rule'])
        self.assertEqual('d1', result['infeasible']['doctorId'])
        self.assertEqual('2027-02-03', result['infeasible']['date'])
        self.assertIn('rule 29', result['reason'])
        self.assertIn('d1', result['reason'])


if __name__ == '__main__':
    unittest.main()
