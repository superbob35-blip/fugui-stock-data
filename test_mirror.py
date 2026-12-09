"""Offline synthetic payloads only; no market requests or strategy calculations."""
import copy
import hashlib
import json
import subprocess
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import mirror as m
import sync_reports as s


def fixture(day='2026-12-04', stamp='2026-12-04T21:00:00+08:00'):
    data = {k: {} for k in s.BASE}
    data.update(exported_at=stamp, mode='offline-test',
                stocks={'day': day, 'items': [{'code': str(i), 'day': day, 'close': 20}
                                             for i in range(1000, 2000)]},
                update_status={'expected_session': day, 'available_session': day,
                               'status': 'official_daily_ready'},
                six_patterns={'observations': [], 'island': {'items': []}},
                sp_patterns={'observations': []})
    for key in s.GROUPS:
        data[key] = {'day': day, 'items': []}
    data['preopen']['target'] = '2026-12-07'
    return data


def raw(data):
    return b'window.REPORTS = ' + json.dumps(data).encode() + b';'


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = datetime(2026, 12, 4, 21, 10, tzinfo=s.TZ)

    def check(self, data=None, now=None, expected=date(2026, 12, 4), closed=False, fetch=None):
        state, publish = m.check(self.root, now or self.now,
                                 fetch or (lambda: raw(data or fixture())),
                                 lambda _: expected, lambda _: closed)
        (self.root / 'sync-status.json').write_text(json.dumps(state), encoding='utf-8')
        return state, publish

    def old(self):
        return fixture('2026-12-03', '2026-12-03T22:00:00+08:00')

    def test_normal_atomic_pair_and_date(self):
        status, publish = self.check()
        self.assertEqual(status['status'], 'SUCCESS')
        self.assertTrue(publish)
        body = (self.root / 'reports.json').read_bytes()
        morning = json.loads((self.root / 'morning.json').read_bytes())
        self.assertEqual(morning['reports_sha256'], hashlib.sha256(body).hexdigest())
        self.assertEqual(morning['stocks']['day'], status['latest_data_day'])
        self.assertEqual(json.loads(body), fixture())

    def test_no_change(self):
        self.check()
        self.assertEqual(self.check()[0]['status'], 'NO_CHANGE')

    def test_early_source_schedule_not_fault(self):
        now = self.now.replace(hour=16)
        result, publish = self.check(self.old(), now)
        self.assertEqual(result['status'], 'WAITING_SOURCE')
        self.assertIsNone(result['retry_deadline'])
        self.assertFalse(publish)

    def test_delay_retry_success(self):
        status, _ = self.check(self.old())
        self.assertEqual(status['status'], 'WAITING_SOURCE')
        status, _ = self.check(self.old(), self.now + m.INTERVAL)
        self.assertEqual(status['status'], 'RETRYING')
        self.assertEqual(status['retry_count'], 1)
        status, _ = self.check(now=self.now + 2*m.INTERVAL)
        self.assertEqual(status['status'], 'SUCCESS')
        self.assertIsNone(status['retry_deadline'])

    def test_eighth_retry_fails_retains_reports(self):
        self.check(self.old(), expected=date(2026, 12, 3), closed=True)
        before = (self.root / 'reports.json').read_bytes()
        self.check(self.old())
        for index in range(1, 9):
            status, publish = self.check(self.old(), self.now + index*m.INTERVAL)
            self.assertEqual(status['status'], 'FAILED' if index == 8 else 'RETRYING')
            self.assertFalse(publish)
        self.assertEqual((self.root / 'reports.json').read_bytes(), before)

    def test_delayed_scheduler_obeys_wall_clock_deadline(self):
        self.check(self.old())
        status, _ = self.check(self.old(), self.now + timedelta(hours=3))
        self.assertEqual(status['status'], 'FAILED')

    def test_duplicate_triggers_do_not_consume_retries(self):
        self.check(self.old())
        status, _ = self.check(self.old(), self.now + timedelta(minutes=1))
        self.assertEqual(status['retry_count'], 0)
        self.assertEqual(status['next_check_at'], (self.now + m.INTERVAL).isoformat())

    def test_weekend_unchanged(self):
        self.check()
        state, _ = self.check(now=self.now + timedelta(days=1), closed=True)
        self.assertEqual(state['status'], 'MARKET_CLOSED')

    def test_calendar_holiday_year_and_reopening(self):
        payload = {'stat': 'ok', 'queryYear': 2026, 'fields': ['日期','名稱','說明'],
                   'total': 2, 'data': [['2026-12-25','行憲紀念日','放假'],
                                       ['2026-01-02','開始交易日','開始交易']]}
        self.assertTrue(m.calendar_closed(self.now.replace(day=25), lambda _: payload))
        self.assertFalse(m.calendar_closed(self.now.replace(month=1, day=2), lambda _: payload))
        payload['queryYear'] = 2027
        with self.assertRaises(s.Invalid):
            m.calendar_closed(self.now, lambda _: payload)

    def test_long_spring_holiday_not_rejected_by_calendar_age(self):
        old = fixture('2026-02-11', '2026-02-11T22:00:00+08:00')
        old['preopen']['target'] = '2026-02-23'
        status, publish = self.check(old, self.now.replace(month=2, day=22),
                                     expected=date(2026,2,11), closed=True)
        self.assertEqual(status['status'], 'SUCCESS')
        self.assertTrue(publish)

    def test_intraday_latest_previous_session(self):
        status, _ = self.check(self.old(), self.now.replace(hour=10), expected=date(2026,12,3))
        self.assertNotEqual(status['status'], 'FAILED')

    def test_unconfirmed_emergency_closure_not_invented(self):
        status, _ = self.check(self.old(), expected=date(2026,12,3))
        self.assertEqual(status['status'], 'WAITING_SOURCE')
        self.assertIn('unconfirmed', status['calendar_status'])

    def test_json_corruption_and_unknown_fields_fail(self):
        for value in [b'window.REPORTS = {bad};', raw(dict(fixture(), unknown=True))]:
            with self.subTest(value=value[:20]):
                status, publish = self.check(fetch=lambda: value)
                self.assertEqual(status['status'], 'FAILED')
                self.assertFalse(publish)

    def test_network_and_permission_failure(self):
        for error in [TimeoutError(), PermissionError()]:
            def failed():
                raise error
            status, publish = self.check(fetch=failed)
            self.assertEqual(status['status'], 'FAILED')
            self.assertFalse(publish)

    def test_request_retries_one_transient_network_error(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status, response.url = 200, s.SITE
        response.headers = {"Content-Length": "2"}
        response.read.return_value = b"ok"
        with patch.object(s, 'build_opener') as opener, patch.object(s.clock, 'sleep') as sleep:
            opener.return_value.open.side_effect = [URLError(TimeoutError("private")), response]
            self.assertEqual(s.fetch(), b"ok")
            self.assertEqual(opener.return_value.open.call_count, 2)
            sleep.assert_called_once_with(2)

    def test_request_retries_truncated_body(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status, response.url = 200, s.SITE
        response.headers = {"Content-Length": "2"}
        response.read.side_effect = [b"a", b"ok"]
        with patch.object(s, 'build_opener') as opener, patch.object(s.clock, 'sleep'):
            opener.return_value.open.return_value = response
            self.assertEqual(s.fetch(), b"ok")
            self.assertEqual(opener.return_value.open.call_count, 2)

    def test_request_does_not_retry_forbidden(self):
        with patch.object(s, 'build_opener') as opener, patch.object(s.clock, 'sleep') as sleep:
            opener.return_value.open.side_effect = HTTPError(s.SITE, 403, "private", {}, None)
            status, publish = self.check(fetch=s.fetch)
            self.assertFalse(publish)
            self.assertEqual(status["status"], "FAILED")
            self.assertEqual(status["error_stage"], "public_export")
            self.assertEqual(status["http_status"], 403)
            opener.return_value.open.assert_called_once()
            sleep.assert_not_called()

    def test_official_fetch_exhaustion_keeps_both_files_and_reports_stage(self):
        self.check()
        pair = [self.root / f for f in ('reports.json', 'morning.json')]
        before = [p.read_bytes() for p in pair]
        with patch.object(s, 'build_opener') as opener, patch.object(s.clock, 'sleep'):
            opener.return_value.open.side_effect = URLError(ConnectionResetError("private"))
            status, publish = m.check(self.root, self.now)
            self.assertEqual(opener.return_value.open.call_count, 2)
        self.assertEqual(status['status'], 'FAILED')
        self.assertEqual(status['error_stage'], 'twse_openapi_close')
        self.assertEqual(status['error_type'], 'URLError')
        self.assertNotIn('private', json.dumps(status))
        self.assertFalse(publish)
        self.assertEqual([p.read_bytes() for p in pair], before)
        (self.root / 'sync-status.json').write_text(json.dumps(status))
        status, _ = self.check()
        self.assertNotIn('error_stage', status)

    def test_old_source_cannot_replace_new(self):
        self.check()
        before = (self.root / 'reports.json').read_bytes()
        status, publish = self.check(self.old())
        self.assertEqual(status['status'], 'FAILED')
        self.assertFalse(publish)
        self.assertEqual((self.root / 'reports.json').read_bytes(), before)

    def test_projection_failure_cannot_commit_partial_pair(self):
        with patch.object(s, 'morning_snapshot', side_effect=s.Invalid('bad projection')):
            status, publish = self.check()
        self.assertFalse(publish)
        self.assertFalse((self.root/'reports.json').exists())
        self.assertEqual(status['status'], 'FAILED')

    def test_second_write_failure_never_authorizes_report_commit(self):
        original = s.write_atomic
        def write(path, data):
            if path.name == 'morning.json':
                raise OSError('disk')
            original(path, data)
        with patch.object(s, 'write_atomic', side_effect=write):
            status, publish = self.check()
        self.assertFalse(publish)
        self.assertNotIn('last_successful_sync_at', status)

    def test_blank_small_duplicate_secret_and_missing_date_rejected(self):
        for edit in [lambda d: d['stocks'].update(items=[]),
                     lambda d: d['stocks'].update(day=None),
                     lambda d: d['stocks']['items'].append(d['stocks']['items'][0]),
                     lambda d: d.update(password='test')]:
            value = fixture(); edit(value)
            self.assertEqual(self.check(value)[0]['status'], 'FAILED')

    def test_official_close_month_rollover(self):
        responses = [[{'Date':'1150130'}], {'stat':'很抱歉，沒有符合條件的資料!'},
                     {'stat':'OK','data':[['115/01/30',1,2,3,4,5]]}]
        with patch.object(s, 'exchange_json', side_effect=responses):
            self.assertEqual(s.official_close(self.now.replace(month=2,day=1)), date(2026,1,30))

    def test_workflow_serializes_and_atomically_stages(self):
        workflow = (Path(__file__).parent / '.github/workflows/sync-reports.yml').read_text()
        self.assertIn('group: public-stock-mirror', workflow)
        self.assertIn('cancel-in-progress: false', workflow)
        self.assertIn('git add -- reports.json morning.json', workflow)
        self.assertIn('if [ "$PUBLISH_REPORTS" = true ]', workflow)
        self.assertNotIn('git push --force', workflow)
        self.assertIn('public-reports-ready', workflow)

    def test_concurrent_git_publish_rejects_stale_writer_as_one_pair(self):
        def git(cwd, *args, success=True):
            result = subprocess.run(['git', *args], cwd=cwd, capture_output=True)
            if success:
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
            return result
        bare = self.root/'remote.git'
        git(self.root, 'init', '--bare', str(bare))
        writers = [self.root/'one', self.root/'two']
        for writer in writers:
            git(self.root, 'clone', str(bare), str(writer))
            git(writer, 'config', 'user.name', 'Offline Fixture')
            git(writer, 'config', 'user.email', 'fixture@example.invalid')
        for i, writer in enumerate(writers):
            (writer/'reports.json').write_text(json.dumps({'generation':i}))
            (writer/'morning.json').write_text(json.dumps({'generation':i}))
            git(writer, 'add', 'reports.json', 'morning.json')
            git(writer, 'commit', '-m', 'offline generation')
        git(writers[0], 'push', 'origin', 'HEAD:refs/heads/main')
        self.assertNotEqual(git(writers[1], 'push', 'origin', 'HEAD:refs/heads/main', success=False).returncode, 0)
        for name in ['reports.json','morning.json']:
            result = git(self.root, '--git-dir='+str(bare), 'show', 'main:'+name)
            self.assertEqual(json.loads(result.stdout)['generation'], 0)


if __name__ == '__main__':
    unittest.main()
