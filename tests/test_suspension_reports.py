import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain import workflow, withdrawals
from service.errors import ServiceError


class SuspensionMonthlyReportTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'suspensions.sqlite3',
                               workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        packet = json.loads(Path('fixtures/river-ledger-folio.json').read_text())
        self.records = [entry['id'] for entry in packet['entries'][:2]]
        self.app.dispatch('stage-ledger-table', packet)
        self.app.dispatch('activate-ledger-table', {'packet': packet['packet'], 'expected_version': 0})
        self.head = 0

    def dispatch(self, action, data):
        return self.app.dispatch(action, data)[0]

    def next_head(self):
        self.head += 1
        return self.head

    def flag(self, incident, month, record=None, effect='block'):
        result = self.dispatch('flag-evidence', {
            'incident': incident, 'record': record or self.records[0], 'effect': effect,
            'cause': 'upstream stop', 'month': month,
            'expected_incident_sequence': self.head,
        })
        self.assertEqual(result['sequence'], self.next_head())
        return result

    def clear(self, incident, month, cause='restored'):
        result = self.dispatch('clear-evidence', {
            'incident': incident, 'cause': cause, 'month': month,
            'expected_incident_sequence': self.head,
        })
        self.assertEqual(result['cleared_at'], self.next_head())
        return result

    def report(self, month):
        return self.dispatch('suspension-monthly-report', {'month': month})

    def close(self, month):
        return self.dispatch('close-suspension-month', {'month': month})

    def test_flag_and_clear_default_to_the_current_month(self):
        result = self.dispatch('flag-evidence', {
            'incident': 'no-month', 'record': self.records[0], 'cause': 'x',
            'expected_incident_sequence': 0})
        self.assertEqual(result['month'], withdrawals.current_month())

    def test_invalid_month_is_rejected_without_advancing_sequence(self):
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('flag-evidence', {
                'incident': 'bad-month', 'record': self.records[0], 'cause': 'x',
                'month': '2026-13', 'expected_incident_sequence': 0})
        self.assertEqual(caught.exception.status, 422)
        with self.app.storage.connection() as db:
            self.assertEqual(withdrawals.sequence(db), 0)

    def test_same_month_flag_and_clear_counts_once_for_each_operator(self):
        self.flag('case-a', '2026-01')
        self.clear('case-a', '2026-01')
        report = self.report('2026-01')
        self.assertEqual(report['started_cases'], 1)
        self.assertEqual(report['restored_cases'], 1)
        self.assertEqual(report['still_suspended_at_month_end'], 0)
        self.assertEqual(report['carried_from_earlier_months'], 0)
        fault = report['reconciliation']['fault_operator']
        restoration = report['reconciliation']['restoration_operator']
        self.assertEqual([item['incident'] for item in fault['cases']], ['case-a'])
        self.assertEqual([item['incident'] for item in restoration['cases']], ['case-a'])
        self.assertEqual(fault['cases'][0]['attributed_month'], '2026-01')
        self.assertFalse(fault['cases'][0]['cross_month'])

    def test_cross_month_suspension_is_counted_once_and_attributed_to_the_flag_month(self):
        self.flag('case-b', '2026-01')
        self.clear('case-b', '2026-02')
        january = self.report('2026-01')
        february = self.report('2026-02')
        # The fault operator reconciles by suspension month: one case in January, nothing new in February.
        self.assertEqual(january['started_cases'], 1)
        self.assertEqual(february['started_cases'], 0)
        # The restoration operator reconciles by the unsealing month.
        self.assertEqual(january['restored_cases'], 0)
        self.assertEqual(february['restored_cases'], 1)
        # It is one single case even though it spans two months.
        self.assertEqual(january['still_suspended_at_month_end'], 1)
        self.assertEqual(february['still_suspended_at_month_end'], 0)
        self.assertEqual(january['reconciliation']['fault_operator']['cases'][0]['cross_month'], True)
        self.assertEqual(february['reconciliation']['restoration_operator']['cases'][0]['cross_month'], True)
        self.assertEqual(february['reconciliation']['restoration_operator']['cases'][0]['attributed_month'], '2026-02')

    def test_month_end_report_lists_cases_still_suspended_including_carried_over(self):
        self.flag('old-case', '2025-12')
        self.flag('new-case', '2026-01')
        self.clear('new-case', '2026-01')
        report = self.report('2026-01')
        self.assertEqual(report['still_suspended_at_month_end'], 1)
        self.assertEqual(report['carried_from_earlier_months'], 1)
        open_case = report['reconciliation']['fault_operator']['cases']
        self.assertEqual([item['incident'] for item in open_case], ['new-case'])

    def test_closing_a_month_freezes_the_report_and_blocks_late_events(self):
        self.flag('case-c', '2026-01')
        frozen = self.close('2026-01')
        self.assertTrue(frozen['closed'])
        self.assertFalse(frozen['already_closed'])
        report = self.report('2026-01')
        self.assertTrue(report['closed'])
        self.assertEqual(report['frozen_incident_sequence'], frozen['incident_sequence'])
        with self.assertRaises(ServiceError) as caught:
            self.flag('late-flag', '2026-01')
        self.assertEqual(caught.exception.code, 'month_closed')
        with self.assertRaises(ServiceError) as caught:
            self.clear('case-c', '2026-01')
        self.assertEqual(caught.exception.code, 'month_closed')

    def test_closing_is_idempotent_and_a_retry_adds_no_report_or_sequence(self):
        self.flag('case-d', '2026-01')
        first = self.close('2026-01')
        second = self.close('2026-01')
        self.assertEqual(first['incident_sequence'], second['incident_sequence'])
        self.assertFalse(first['already_closed'])
        self.assertTrue(second['already_closed'])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM monthly_report').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM service_receipt').fetchone()[0], 0)

    def test_cross_month_clear_before_any_close_is_attributed_without_correction(self):
        self.flag('case-cross', '2026-01')
        result = self.clear('case-cross', '2026-02')
        self.assertIsNone(result['late_correction'])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM report_correction').fetchone()[0], 0)
        february = self.report('2026-02')
        self.assertEqual(february['restored_cases'], 1)
        self.assertEqual(february['late_corrections'], 0)

    def test_late_clear_after_close_splits_into_two_periods_and_carries_the_correction(self):
        self.flag('case-e', '2026-01')
        self.close('2026-01')
        original = self.report('2026-01')
        # The original period keeps the counts that were issued at that time.
        self.assertEqual(original['started_cases'], 1)
        self.assertEqual(original['still_suspended_at_month_end'], 1)
        self.assertEqual(original['restored_cases'], 0)
        # The late unsealing lands in the next, open period.
        result = self.clear('case-e', '2026-02')
        self.assertEqual(result['late_correction'],
                         {'incident': 'case-e', 'original_month': '2026-01', 'posted_to': '2026-02'})
        february = self.report('2026-02')
        self.assertEqual(february['started_cases'], 0)
        self.assertEqual(february['restored_cases'], 1)
        self.assertEqual(february['late_corrections'], 1)
        self.assertEqual(february['corrections'][0]['incident'], 'case-e')
        self.assertEqual(february['corrections'][0]['event_month'], '2026-01')
        # Re-reading the frozen period still shows the originally issued counts.
        reissued = self.report('2026-01')
        self.assertEqual(reissued['started_cases'], 1)
        self.assertEqual(reissued['still_suspended_at_month_end'], 1)
        self.assertEqual(reissued['restored_cases'], 0)
        self.assertEqual(reissued['frozen_incident_sequence'], original['frozen_incident_sequence'])

    def test_same_month_clear_after_close_creates_no_correction_entry(self):
        self.flag('case-f', '2026-01')
        self.clear('case-f', '2026-01')
        self.close('2026-01')
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM report_correction').fetchone()[0], 0)

    def test_clear_before_its_flag_month_is_rejected(self):
        self.flag('case-g', '2026-03')
        with self.assertRaises(ServiceError) as caught:
            self.clear('case-g', '2026-02')
        self.assertEqual(caught.exception.code, 'month_out_of_order')
        with self.app.storage.connection() as db:
            self.assertEqual(withdrawals.sequence(db), 1)

    def test_retrying_flag_and_clear_does_not_duplicate_cases_or_report_rows(self):
        first = self.flag('case-h', '2026-01')
        again = self.dispatch('flag-evidence', {
            'incident': 'case-h', 'record': self.records[0], 'effect': 'block',
            'cause': 'upstream stop', 'month': '2026-01',
            'expected_incident_sequence': 1})
        self.assertEqual(first['sequence'], again['sequence'])
        clear_first = self.clear('case-h', '2026-01')
        clear_again = self.dispatch('clear-evidence', {
            'incident': 'case-h', 'cause': 'restored', 'month': '2026-01',
            'expected_incident_sequence': 2})
        self.assertEqual(clear_first['cleared_at'], clear_again['cleared_at'])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM suspension_case').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM incident_event').fetchone()[0], 2)
        report = self.report('2026-01')
        self.assertEqual(report['started_cases'], 1)
        self.assertEqual(report['restored_cases'], 1)

    def test_warning_cases_are_reported_alongside_blocking_ones(self):
        self.flag('warn-case', '2026-01', effect='warn')
        self.flag('block-case', '2026-01', effect='block')
        report = self.report('2026-01')
        self.assertEqual(report['started_cases'], 2)
        effects = {item['incident']: item['effect']
                   for item in report['reconciliation']['fault_operator']['cases']}
        self.assertEqual(effects, {'warn-case': 'warn', 'block-case': 'block'})

    def test_twelve_cases_report_well_under_300_milliseconds(self):
        for index in range(12):
            self.flag(f'case-{index:02d}', '2026-01', record=self.records[index % len(self.records)])
        for index in range(6):
            self.clear(f'case-{index:02d}', '2026-01')
        started = time.perf_counter()
        report = self.report('2026-01')
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.assertEqual(report['started_cases'], 12)
        self.assertEqual(report['restored_cases'], 6)
        self.assertEqual(report['still_suspended_at_month_end'], 6)
        self.assertLess(elapsed_ms, 300)

    def test_previous_database_without_month_column_is_upgraded(self):
        import sqlite3
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        legacy = Path(directory.name) / 'legacy.sqlite3'
        with sqlite3.connect(legacy) as db:
            db.execute('''CREATE TABLE incident_event(
                sequence INTEGER PRIMARY KEY, incident TEXT NOT NULL,
                record TEXT NOT NULL, change TEXT NOT NULL, effect TEXT NOT NULL,
                cause TEXT NOT NULL, active_version INTEGER NOT NULL,
                applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(incident,change))''')
            db.execute('''CREATE TABLE published_record(
                version INTEGER, record TEXT, packet TEXT, origin INTEGER, payload TEXT)''')
            db.execute("INSERT INTO published_record VALUES(1,?,?,1,'{}')", (self.records[0], 'first-issue'))
            db.execute("INSERT INTO incident_event VALUES(1,'old','" + self.records[0]
                       + "','flag','block','historic',1,CURRENT_TIMESTAMP)")
        reopened = Application(legacy, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        answer = reopened.dispatch('suspension-monthly-report', {'month': '2026-01'})[0]
        self.assertEqual(answer['started_cases'], 0)  # legacy rows carry no month and stay out of reports
        with reopened.storage.connection() as db:
            columns = {row[1] for row in db.execute('PRAGMA table_info(incident_event)')}
            self.assertIn('month', columns)


if __name__ == '__main__':
    unittest.main()
