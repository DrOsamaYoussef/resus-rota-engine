"""A leave is read, a joiner's number is not pro-rated twice, an hour is not cut
to a whole one, and a holiday is spread like a weekend day.

Four defects this file pins, all measured on 29 December 2026:

1. The engine read `absent` and `unavailableDates` and never read `leave`, which is
   the shape the app sends an approved leave in, and `normalize_fixed` did not read
   `absent` either. A leave was in the request and no constraint saw it.
2. The app posts THIS month's number beside a start date, and `doctor_quota`
   pro-rated it again: a joiner's 10 arrived as 5. The payload now says which
   number it carries (`targetBasis`), and the result says what was taken
   (`quotaBasis`).
3. Shift lengths are minutes and the hours limits were compared in whole hours
   (`int(dur / 60)`), so an 8.5-hour shift counted as 8 and a 40-hour week carried
   42.5.
4. `holidays` was never read: a holiday is spread like a weekend day (rule 36) and
   the engine counted it nowhere.

Run with: python3 -m unittest test_leave_quota_hours_holidays -v
"""
import unittest

import cpsat_engine

TIME_LIMIT = 60.0

CODES = [
    {'code': 'A', 'start': '07:00', 'end': '15:00'},
    {'code': 'B', 'start': '15:00', 'end': '23:00'},
    {'code': 'C', 'start': '23:00', 'end': '07:00'},
]


def _config(doctors=3, posts=('A',), target=9):
    return {
        'id': 'test',
        'weekendDays': [5, 6],
        'coverage': {str(w): list(posts) for w in range(1, 8)},
        'shiftCodes': [dict(c) for c in CODES],
        'rules': {'maxConsecutiveShifts': 6, 'maxConsecutiveNights': 4,
                  'minRestHours': 11, 'noBackwardShiftWithoutDayOff': True},
        'doctors': [{'id': f'd{i}', 'name': f'D{i}', 'targetShifts': target}
                    for i in range(1, doctors + 1)],
    }


class LeaveTest(unittest.TestCase):
    def test_a_leave_takes_its_days_out_of_the_month(self):
        config = _config(doctors=1, target=31)
        # One doctor, one post a day, no run limit: the only thing that can leave a
        # post empty is the leave.
        config['rules']['maxConsecutiveShifts'] = 31
        config['doctors'][0]['leave'] = [
            {'from': '2027-02-10', 'to': '2027-02-12', 'type': 'annual'}]
        result = cpsat_engine.solve(config, 2027, 2, time_limit=TIME_LIMIT, seed=1)
        worked = {a['date'] for a in result['assignments']}
        for ds in ('2027-02-10', '2027-02-11', '2027-02-12'):
            self.assertNotIn(ds, worked)
        # The three days of the leave are the days nobody could take, and the result
        # names them as such instead of covering them.
        named = sorted(u['date'] for u in result['uncovered']
                       if u['reason'] == 'no eligible doctor')
        self.assertEqual(['2027-02-10', '2027-02-11', '2027-02-12'], named)

    def test_a_pin_on_a_leave_day_is_refused_and_says_which_record(self):
        config = _config(doctors=2, target=14)
        config['doctors'][0]['leave'] = [{'from': '2027-02-10', 'to': '2027-02-12'}]
        fixed = [{'date': '2027-02-11', 'code': 'A', 'doctorId': 'd1'}]
        with self.assertRaises(ValueError) as caught:
            cpsat_engine.solve(config, 2027, 2, time_limit=5, seed=1, fixed=fixed)
        self.assertIn('is on leave or absent that day', str(caught.exception))

    def test_an_absence_is_still_refused_with_its_own_wording(self):
        config = _config(doctors=2, target=14)
        config['doctors'][0]['absent'] = [{'from': '2027-02-10', 'to': '2027-02-12'}]
        fixed = [{'date': '2027-02-11', 'code': 'A', 'doctorId': 'd1'}]
        with self.assertRaises(ValueError) as caught:
            cpsat_engine.solve(config, 2027, 2, time_limit=5, seed=1, fixed=fixed)
        self.assertIn('is on leave or absent that day', str(caught.exception))


class QuotaTest(unittest.TestCase):
    def test_a_number_that_arrives_with_a_start_date_is_not_prorated_again(self):
        dates = cpsat_engine.month_dates(2027, 2)
        doc = {'id': 'd1', 'targetShifts': 10, 'startDate': '2027-02-22'}
        self.assertEqual(10, cpsat_engine.doctor_quota(doc, 2027, 2, dates))
        self.assertEqual(10, cpsat_engine.doctor_quota(
            dict(doc, targetBasis='prorated'), 2027, 2, dates))
        # The department's flat number is the one the engine pro-rates: 10 over
        # the 7 days from the 22nd of a 28-day month is 2.5, rounded to 3.
        self.assertEqual(3, cpsat_engine.doctor_quota(
            dict(doc, targetBasis='department'), 2027, 2, dates))

    def test_a_basis_that_is_neither_is_refused_by_name(self):
        dates = cpsat_engine.month_dates(2027, 2)
        doc = {'id': 'd1', 'targetShifts': 10, 'startDate': '2027-02-22',
               'targetBasis': 'half'}
        with self.assertRaises(ValueError) as caught:
            cpsat_engine.doctor_quota(doc, 2027, 2, dates)
        self.assertIn('targetBasis', str(caught.exception))

    def test_the_result_says_how_each_number_was_reached(self):
        config = _config(doctors=2, target=14)
        config['doctors'][0].update({'startDate': '2027-02-15', 'targetShifts': 7})
        result = cpsat_engine.solve(config, 2027, 2, time_limit=TIME_LIMIT, seed=1)
        self.assertEqual(7, result['quotaPerDoctor']['d1'])
        self.assertIn('taken as prorated', result['quotaBasis']['d1'])
        self.assertIn('flat', result['quotaBasis']['d2'])


class HoursTest(unittest.TestCase):
    def test_an_eight_and_a_half_hour_shift_does_not_fit_a_40_hour_week(self):
        config = _config(doctors=1, target=18)
        config['shiftCodes'] = [{'code': 'A', 'start': '07:00', 'end': '15:30'}]
        config['rules']['maxHoursPerWeek'] = 40
        result = cpsat_engine.solve(config, 2027, 2, time_limit=TIME_LIMIT, seed=1)
        worked = sorted(int(a['date'][-2:]) - 1 for a in result['assignments'])
        # 8.5 hours a day against 40 a week: four days fit, the fifth does not.
        worst = max((sum(1 for n in worked if s <= n < s + 7)
                     for s in range(0, 22)), default=0)
        self.assertLessEqual(worst, 4)
        self.assertLessEqual(len(worked), 16)


class HolidayTest(unittest.TestCase):
    HOLIDAYS = ['2027-02-01', '2027-02-02', '2027-02-03',
                '2027-02-08', '2027-02-09', '2027-02-10']

    def _weekday_config(self, holidays):
        # Nothing is asked for at the weekend, so every post of the month falls on a
        # weekday and the only days that carry both a post and a fairness count are
        # the holidays. The count is then the holiday count.
        config = _config(doctors=3, target=9)
        for wd in ('5', '6'):
            config['coverage'][wd] = []
        for i, target in enumerate((7, 7, 6)):
            config['doctors'][i]['targetShifts'] = target
        config['holidays'] = holidays
        return config

    def test_a_holiday_is_spread_like_a_weekend_day(self):
        config = self._weekday_config(list(self.HOLIDAYS))
        result = cpsat_engine.solve(config, 2027, 2, time_limit=TIME_LIMIT, seed=1)
        self.assertEqual(self.HOLIDAYS, result['holidayDays'])
        per = {d['id']: 0 for d in config['doctors']}
        for a in result['assignments']:
            if a['date'] in self.HOLIDAYS:
                per[a['doctorId']] += 1
        # Six holidays, three doctors, one post a day: the spread is nil.
        self.assertEqual({2}, set(per.values()))

    def test_a_holiday_range_is_read_as_the_days_it_covers(self):
        config = self._weekday_config([{'from': '2027-02-01', 'to': '2027-02-03'},
                                       {'from': '2027-02-08', 'to': '2027-02-10'}])
        result = cpsat_engine.solve(config, 2027, 2, time_limit=TIME_LIMIT, seed=1)
        self.assertEqual(self.HOLIDAYS, result['holidayDays'])

    def test_a_holiday_that_is_not_a_date_is_refused_by_name(self):
        with self.assertRaises(ValueError) as caught:
            cpsat_engine.holiday_days({'holidays': ['2027-02-30']}, 2027, 2,
                                      cpsat_engine.month_dates(2027, 2))
        self.assertIn('holiday', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
