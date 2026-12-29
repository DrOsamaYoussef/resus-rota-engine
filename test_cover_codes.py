"""A cover code the department does not have is refused, not crashed on.

Measured on 29 December 2026: a code in `coverage` or `dayCover` that is not in
`shiftCodes` reached `codes[code]` and raised a bare KeyError, so the service
answered with a traceback and the head read nothing. Rule 21 makes the cover the
department's own statement; a statement about a shift that does not exist is
refused with the day and the code in the sentence.

Run with: python3 -m unittest test_cover_codes -v
"""
import unittest

import cpsat_engine


def _config():
    return {
        'id': 'test',
        'weekendDays': [5, 6],
        'coverage': {str(w): ['A'] for w in range(1, 8)},
        'shiftCodes': [{'code': 'A', 'start': '07:00', 'end': '15:00'}],
        'rules': {'maxConsecutiveShifts': 6, 'minRestHours': 11},
        'doctors': [{'id': 'd1', 'name': 'D1', 'targetShifts': 10}],
    }


class CoverCodeTest(unittest.TestCase):
    def test_an_unknown_code_in_the_weekday_cover_is_refused_by_name(self):
        config = _config()
        config['coverage']['3'] = ['A', 'Z']
        with self.assertRaises(ValueError) as caught:
            cpsat_engine.solve(config, 2027, 2, time_limit=5, seed=1)
        message = str(caught.exception)
        self.assertIn("'Z'", message)
        self.assertIn('2027-02-03', message)

    def test_an_unknown_code_in_a_day_cover_is_refused_by_name(self):
        config = _config()
        config['dayCover'] = {'2027-02-09': ['Q']}
        with self.assertRaises(ValueError) as caught:
            cpsat_engine.solve(config, 2027, 2, time_limit=5, seed=1)
        message = str(caught.exception)
        self.assertIn("'Q'", message)
        self.assertIn('2027-02-09', message)

    def test_the_message_lists_the_codes_the_department_has(self):
        config = _config()
        config['coverage']['1'] = ['N']
        with self.assertRaises(ValueError) as caught:
            cpsat_engine.solve(config, 2027, 2, time_limit=5, seed=1)
        self.assertIn('A', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
