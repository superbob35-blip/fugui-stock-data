"""Non-blocking mirror coordinator. Only verified report bytes can be published.

Each invocation makes one check. The workflow persists status with the report
pair in one Git commit; it never sleeps while waiting for the next attempt.
"""
import json
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

import sync_reports as source

INTERVAL = timedelta(minutes=15)
WINDOW = timedelta(hours=2)
MAX_RETRIES = 8
# Existing publisher starts at 20:00; allow its bounded collection and publish.
READY_AFTER = time(20, 20)
HOLIDAYS = 'https://www.twse.com.tw/holidaySchedule/holidaySchedule'


def calendar_closed(now, get=source.exchange_json):
    value = get(f'{HOLIDAYS}?response=json&date={now.year}0101')
    if (not isinstance(value, dict) or value.get('queryYear') != now.year
            or value.get('stat', '').lower() != 'ok'
            or value.get('fields') != ['日期', '名稱', '說明']
            or not isinstance(value.get('data'), list)
            or value.get('total') != len(value['data'])):
        raise source.Invalid('official calendar schema or year mismatch')
    closed = set()
    for row in value['data']:
        if not isinstance(row, list) or len(row) != 3:
            raise source.Invalid('official calendar row malformed')
        dt = source.day(row[0])
        if dt.year != now.year:
            raise source.Invalid('official calendar contains another year')
        # The calendar also contains explicit reopening/last trading dates.
        if '開始交易' in row[1] or '最後交易' in row[1]:
            continue
        closed.add(dt)
    return now.weekday() >= 5 or now.date() in closed


def waiting(previous, now, expected, published):
    target = expected.isoformat()
    state = dict(previous, status='WAITING_SOURCE', checked_at=now.isoformat(),
                 expected_close=target, source_close=published.isoformat())
    for key in ('error_type', 'error_stage', 'http_status'):
        state.pop(key, None)
    ready = datetime.combine(expected, READY_AFTER, source.TZ)
    if now < ready:
        state.update(next_check_at=ready.isoformat(), reason='publisher_window_not_complete',
                     retry_count=0, waiting_since=None, retry_deadline=None)
        return state
    if previous.get('expected_close') != target or not previous.get('waiting_since'):
        state.update(waiting_since=now.isoformat(), retry_deadline=(now + WINDOW).isoformat(),
                     next_check_at=(now + INTERVAL).isoformat(), retry_count=0,
                     reason='source_behind_official_close')
        return state
    deadline = datetime.fromisoformat(previous['retry_deadline'])
    due = datetime.fromisoformat(previous['next_check_at']) if previous.get('next_check_at') else deadline
    count = previous.get('retry_count', 0)
    if now >= due:
        count += 1
    expired = now >= deadline or count >= MAX_RETRIES
    state.update(status='FAILED' if expired else 'RETRYING',
                 retry_count=min(count, MAX_RETRIES),
                 next_check_at=None if expired else min(now + INTERVAL, deadline).isoformat(),
                 reason='source_retry_expired' if expired else 'source_behind_official_close')
    if now < due and not expired:
        state['next_check_at'] = previous['next_check_at']
    return state


def check(root, now, fetch=source.fetch, official=source.official_close,
          closed=calendar_closed):
    status_path = root / 'sync-status.json'
    previous_status = source.read_json(status_path.read_bytes()) if status_path.exists() else {}
    state = dict(previous_status, checked_at=now.isoformat())
    # Do not convert transport, permission, schema or programming failures to waiting.
    stage = 'official_close'
    try:
        expected = official(now)
        stage = 'twse_calendar'
        is_closed = closed(now)
        stage = 'public_export'
        raw = fetch()
        stage = 'validate_and_publish'
        if len(raw) > source.LIMIT:
            raise source.Invalid('source exceeds publication limit')
        match = source.WRAPPER.fullmatch(raw)
        if not match:
            raise source.Invalid('source is not the expected reports.js export')
        payload = match.group(1) + b'\n'
        data = source.read_json(payload)
        current = source.validate(data, now)
        path = root / 'reports.json'
        old = path.read_bytes() if path.exists() else None
        previous = source.validate(source.read_json(old), now) if old else None
        # Regression is a genuine fault, even when the source is behind TWSE.
        changed = source.compare(current, previous, payload, old, now)
        if current[0] > expected:
            raise source.Invalid('source close is ahead of official close')
        if current[0] < expected:
            return waiting(previous_status, now, expected, current[0]), False
        morning = source.morning_snapshot(data, payload)
        morning_path = root / 'morning.json'
        projection_changed = not morning_path.exists() or morning_path.read_bytes() != morning
        state.update(status='SUCCESS' if changed or projection_changed else
                     'MARKET_CLOSED' if is_closed else 'NO_CHANGE',
                     latest_data_day=current[0].isoformat(), expected_close=expected.isoformat(),
                     source_close=current[0].isoformat(), source_exported_at=data['exported_at'],
                     reports_sha256=source.hashlib.sha256(payload).hexdigest(),
                     retry_count=0, waiting_since=None, retry_deadline=None,
                     next_check_at=None, reason='verified_against_official_close',
                     calendar_status='closed' if is_closed else 'scheduled_session')
        for key in ('error_type', 'error_stage', 'http_status'):
            state.pop(key, None)
        state['last_verified_at'] = now.isoformat()
        if expected < now.date() and not is_closed and now.time() >= time(13, 30):
            # Neither a missing quote nor the annual calendar proves an emergency
            # closure. Keep last confirmed session, disclose unknown publication.
            state.update(status='WAITING_SOURCE', reason='official_current_close_not_published',
                         next_check_at=(now + INTERVAL).isoformat(),
                         calendar_status='current_session_or_emergency_closure_unconfirmed')
        if changed or projection_changed:
            source.write_atomic(path, payload)
            source.write_atomic(morning_path, morning)
            state['last_successful_sync_at'] = now.isoformat()
        elif not state.get('last_successful_sync_at'):
            # First run reconciles an already identical committed pair.
            state['last_successful_sync_at'] = now.isoformat()
        return state, True
    except Exception as exc:
        # No raw exception strings from network responses or payloads in public state.
        state = dict(previous_status, checked_at=now.isoformat())
        state.update(status='FAILED', reason='validation_or_transport_failure',
                     error_type=type(exc).__name__, next_check_at=None)
        fetch_stage = getattr(exc, 'fetch_stage', None)
        state['error_stage'] = fetch_stage if fetch_stage in {
            'twse_openapi_close', 'twse_rwd_close', 'twse_calendar', 'public_export'
        } else stage
        state.pop('http_status', None)
        if isinstance(exc, source.HTTPError):
            state['http_status'] = exc.code
        return state, False


def main():
    root = Path('.')
    state, publish_reports = check(root, datetime.now(source.TZ))
    source.write_atomic(root / 'sync-status.json',
                        (json.dumps(state, ensure_ascii=False, indent=2) + '\n').encode())
    # Workflow only stages reports when every check and both writes succeeded.
    output = source.os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as stream:
            stream.write(f"publish_reports={str(publish_reports).lower()}\n")
            stream.write(f"failed={str(state['status'] == 'FAILED').lower()}\n")
    summary = source.os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write('## Public mirror\n\n```json\n' + json.dumps(state, indent=2) + '\n```\n')
    print(state['status'], state.get('reason'))
    return 1 if state['status'] == 'FAILED' else 0


if __name__ == '__main__':
    sys.exit(main())
