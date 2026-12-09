"""Mirror the public export without running any website or trading code."""
import argparse
import errno
import http.client
import hashlib
import json
import math
import os
import re
import socket
import sys
import time as clock
import tempfile
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

SITE = "https://fugui-stock-observatory.pages.dev/reports.js"
TWSE = "https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK"
TWSE_RWD = "https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK"
TZ = ZoneInfo("Asia/Taipei")
LIMIT = 25 * 1024 * 1024
WRAPPER = re.compile(rb"\s*window\.REPORTS\s*=\s*(\{.*\})\s*;\s*", re.S)
BASE = {"exported_at", "mode", "strong", "preopen", "stocks", "potential", "low_volume",
        "intraday", "three_line", "six_patterns", "update_status", "bollinger",
        "warrant_research", "sp_patterns", "divergence"}
GROUPS = ("strong", "preopen", "potential", "low_volume", "three_line", "bollinger")
SENSITIVE = {"holdings", "holdingdetails", "portfolio", "personalpositions", "password",
             "certpassword", "userid", "accesstoken", "refreshtoken", "channelsecret",
             "accountid", "accountnumber", "credentials", "apikey", "apisecret",
             "clientsecret", "privatekey", "authorization", "passwordhash", "credential",
             "brokertoken", "brokeraccount", "secretkey", "strategycode", "sourcecode"}
SECRET_VALUE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:gh[pousr]_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{30,}|AKIA[A-Z0-9]{16})\b")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}\Z")


class Invalid(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def reject_constant(_):
    raise Invalid("non-finite JSON number")


def public_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Invalid("duplicate JSON key")
        if re.sub(r"[^a-z0-9]", "", key.lower()) in SENSITIVE:
            raise Invalid("private field rejected")
        if isinstance(value, str) and SECRET_VALUE.search(value):
            raise Invalid("credential-shaped value rejected")
        result[key] = value
    return result


def read_json(body):
    result = json.loads(body.decode("utf-8"), object_pairs_hook=public_object,
                        parse_constant=reject_constant)
    def verify(value):
        if isinstance(value, list):
            for child in value:
                verify(child)
        elif isinstance(value, dict):
            for child in value.values():
                verify(child)
        elif isinstance(value, str) and SECRET_VALUE.search(value):
            raise Invalid("credential-shaped value rejected")
        elif isinstance(value, float) and not math.isfinite(value):
            raise Invalid("non-finite JSON number")
    if not isinstance(result, dict):
        raise Invalid("root must be a JSON object")
    verify(result)
    return result


def day(value):
    if not isinstance(value, str) or not DAY.fullmatch(value):
        raise Invalid("missing or malformed market date")
    return date.fromisoformat(value)


def obj(value):
    if not isinstance(value, dict):
        raise Invalid("expected object")
    return value


def rows(value):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise Invalid("expected list of objects")
    return value


def validate(data, now):
    if set(data) != BASE:
        raise Invalid("export sections changed; review before mirroring")
    value = data["exported_at"]
    if not isinstance(value, str):
        raise Invalid("missing export timestamp")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp > now + timedelta(minutes=5):
        raise Invalid("missing time zone or future export timestamp")
    close = day(obj(data["stocks"]).get("day"))
    if close.weekday() >= 5 or close > stamp.astimezone(TZ).date():
        raise Invalid("invalid close date")
    if close == now.date() and now.time() < time(13, 30):
        raise Invalid("current session has not closed")
    status = obj(data["update_status"])
    if (day(status.get("expected_session")) != close or
            day(status.get("available_session")) != close or
            status.get("status") != "official_daily_ready"):
        raise Invalid("market source not ready for the exported close")
    stocks = rows(data["stocks"].get("items"))
    if len(stocks) < 1000:
        raise Invalid("stock snapshot is unexpectedly small")
    seen = set()
    valid_prices = 0
    for row in stocks:
        code = row.get("code", row.get("stock_id", row.get("symbol")))
        if not isinstance(code, str) or not re.fullmatch(r"[0-9A-Za-z]{3,12}", code) or code in seen:
            raise Invalid("missing, invalid or duplicate stock code")
        seen.add(code)
        price = row.get("close", row.get("close_price"))
        if isinstance(price, (float, int)) and not isinstance(price, bool) and price > 0:
            valid_prices += 1
    if valid_prices < len(stocks) * 0.9:
        raise Invalid("too many missing close prices")
    for key in GROUPS:
        group = obj(data[key])
        rows(group.get("items"))
        if group.get("day") is not None and day(group["day"]) > close:
            raise Invalid("category market date exceeds stock close")
    preopen = data["preopen"]
    target = day(preopen.get("target"))
    if target <= day(preopen["day"]) or target.weekday() >= 5:
        raise Invalid("invalid pre-open target")
    six = obj(data["six_patterns"])
    rows(six.get("observations"))
    rows(obj(six.get("island")).get("items"))
    rows(obj(data["sp_patterns"]).get("observations"))
    coverage = {}
    for key in GROUPS:
        group = data[key]
        coverage[key] = (group.get("day"), group.get("target"), group.get("status"),
                         len(group["items"]))
    return close, stamp, target, len(stocks), coverage


def compare(current, previous, new_body, old_body, now):
    close, stamp, target, count, coverage = current
    if previous is None:
        return True
    old_close, old_stamp, old_target, old_count, old_coverage = previous
    if close < old_close or stamp < old_stamp:
        raise Invalid("source regressed; previous backup retained")
    if target < old_target:
        raise Invalid("pre-open target regressed; previous backup retained")
    for key, (new_day, new_target, new_status, new_count) in coverage.items():
        prev_day, prev_target, prev_status, prev_count = old_coverage[key]
        if prev_day and (not new_day or day(new_day) < day(prev_day)):
            raise Invalid("a category date regressed")
        if (new_day, new_target) == (prev_day, prev_target) and prev_count and not new_count:
            if new_status not in {"complete", "completed", "ready", "no_signal"}:
                raise Invalid("an existing same-date category became empty")
    if count < old_count * 0.9:
        raise Invalid("stock universe shrank unexpectedly")
    if new_body == old_body:
        return False
    if stamp == old_stamp:
        raise Invalid("payload changed without a new export timestamp")
    return True


def transient_fetch_error(exc):
    if isinstance(exc, HTTPError):
        return exc.code in {408, 500, 502, 503, 504}
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, socket.gaierror):
        return reason.errno == socket.EAI_AGAIN
    return (isinstance(reason, (TimeoutError, ConnectionError, http.client.IncompleteRead,
                                http.client.RemoteDisconnected))
            or isinstance(reason, OSError)
            and reason.errno in {errno.ETIMEDOUT, errno.ENETUNREACH, errno.EHOSTUNREACH})


def fetch_bytes(url, *, stage, timeout, limit, identity=False):
    headers = {"User-Agent": "Fugui-Public-Snapshot/1.0", "Cache-Control": "no-cache"}
    if identity:
        headers["Accept-Encoding"] = "identity"
    request = Request(url, headers=headers)
    for attempt in (1, 2):
        try:
            with build_opener(NoRedirect).open(request, timeout=timeout) as response:
                if response.status != 200 or response.url != url:
                    raise Invalid("public endpoint did not return direct HTTP 200")
                body = response.read(limit + 1)
                if len(body) > limit:
                    raise Invalid("public response exceeded size limit")
                length = response.headers.get("Content-Length")
                if length and len(body) != int(length):
                    raise http.client.IncompleteRead(body, int(length) - len(body))
                return body
        except (OSError, http.client.HTTPException, Invalid, ValueError) as exc:
            exc.fetch_stage = stage
            if isinstance(exc, HTTPError):
                exc.close()
            if attempt == 2 or not transient_fetch_error(exc):
                raise
            # Log only fixed stage labels, exception types and numeric status.
            code = f" http_status={exc.code}" if isinstance(exc, HTTPError) else ""
            print(f"Transient public fetch: stage={stage} error={type(exc).__name__}{code}; retrying once",
                  flush=True)
            clock.sleep(2)


def fetch():
    return fetch_bytes(SITE, stage="public_export", timeout=35, limit=LIMIT, identity=True)


def exchange_json(url):
    if url == TWSE:
        stage = "twse_openapi_close"
    elif url.startswith(TWSE_RWD + "?"):
        stage = "twse_rwd_close"
    else:
        stage = "twse_calendar"
    return json.loads(fetch_bytes(url, stage=stage, timeout=20, limit=256 * 1024))


def close_dates(values, cutoff):
    dates = []
    for value in values:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{7}", value):
            raise Invalid("unexpected TWSE close-date row")
        dt = date(int(value[:3]) + 1911, int(value[3:5]), int(value[5:]))
        if dt <= cutoff and dt.weekday() < 5:
            dates.append(dt)
    return dates


def official_close(now):
    cutoff = now.date() if now.time() >= time(13, 30) else now.date() - timedelta(days=1)
    openapi = exchange_json(TWSE)
    rwd = exchange_json(f"{TWSE_RWD}?date={cutoff:%Y%m%d}&response=json")
    # Month rollover/long holidays: query the previous month only for the
    # official explicit no-data response, never for malformed JSON or HTTP errors.
    if isinstance(rwd, dict) and rwd.get("stat") == "很抱歉，沒有符合條件的資料!":
        prior = cutoff.replace(day=1) - timedelta(days=1)
        rwd = exchange_json(f"{TWSE_RWD}?date={prior:%Y%m%d}&response=json")
    if not isinstance(openapi, list) or not all(isinstance(row, dict) for row in openapi):
        raise Invalid("unexpected TWSE OpenAPI close-date response")
    if (not isinstance(rwd, dict) or rwd.get("stat") != "OK"
            or not isinstance(rwd.get("data"), list)
            or not rwd["data"]
            or not all(isinstance(row, list) and len(row) == 6 and isinstance(row[0], str)
                       for row in rwd["data"])):
        raise Invalid("unexpected TWSE RWD close-date response")
    a = close_dates((row.get("Date") for row in openapi), cutoff)
    b = close_dates((row[0].replace("/", "") for row in rwd["data"]), cutoff)
    dates = a + b
    if not dates or (cutoff - max(dates)).days > 40:
        raise Invalid("latest official TWSE close date is unavailable")
    last = max(dates)
    print(f"TWSE close dates: openapi={max(a, default='none')} "
          f"rwd={max(b, default='none')} selected={last}", flush=True)
    return last

def morning_snapshot(data, payload):
    """Project only the source categories and fields used by the morning report."""
    meta = ("day", "target", "status", "prepared_at", "expected_day", "checked",
            "missing", "api_missing", "qualified", "candidate_count",
            "incomplete_count", "formal_ready", "scan_status", "checked_at",
            "expected_session", "available_session", "pattern_id", "name")
    fields = ("code", "name", "day", "close", "price", "category", "status", "signal",
              "evaluation_day", "d1_day")
    def project(row, keys):
        return {key: row[key] for key in keys if key in row}

    universe = {row.get("code", row.get("stock_id", row.get("symbol"))): row
                for row in data["stocks"]["items"]}
    def group(source):
        result = project(source, meta)
        result["items"] = []
        for row in rows(source["items"]):
            code = row.get("code")
            if not isinstance(code, str) or not re.fullmatch(r"[0-9A-Za-z]{3,12}", code):
                raise Invalid("invalid morning category stock code")
            item = project(row, fields)
            # Only a same-session official stock quote can supply the table close.
            item.pop("close", None)
            item.pop("price", None)
            quote = universe.get(code)
            if quote and quote.get("day") == data["stocks"]["day"]:
                price = quote.get("close")
                if type(price) in (int, float) and price > 0:
                    item["close"] = price
                    item["close_day"] = quote["day"]
            result["items"].append(item)
        return result

    out = {key: group(data[key]) for key in GROUPS}
    out.update({
        "schema": "fugui-morning-1",
        "exported_at": data["exported_at"],
        "stocks": {"day": data["stocks"]["day"]},
        "update_status": project(data["update_status"], meta),
        "reports_sha256": hashlib.sha256(payload).hexdigest(),
    })
    for key in ("six_patterns", "sp_patterns"):
        source = data[key]
        out[key] = project(source, meta)
        out[key]["observations"] = [group(obs) for obs in source["observations"]]
    out["six_patterns"]["island"] = group(data["six_patterns"]["island"])
    result = (json.dumps(out, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(result) > 192 * 1024:
        raise Invalid("morning projection exceeded size limit")
    read_json(result)
    return result


def write_atomic(path, payload):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(payload)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--fixture", type=Path, help="local test input only")
    p.add_argument("--expected-close", type=day, help="fixed expected date for fixture tests")
    p.add_argument("--output", type=Path, default=Path("reports.json"))
    p.add_argument("--morning-output", type=Path, default=Path("morning.json"))
    args = p.parse_args()
    if args.expected_close and not args.fixture:
        p.error("--expected-close requires --fixture")
    now = datetime.now(TZ)
    raw = args.fixture.read_bytes() if args.fixture else fetch()
    if len(raw) > LIMIT:
        raise Invalid("source exceeds the known publication limit")
    match = WRAPPER.fullmatch(raw)
    if not match:
        raise Invalid("source is not the expected reports.js export")
    # Preserve the exact original JSON bytes, including order and numeric precision.
    payload = match.group(1) + b"\n"
    current = validate(read_json(payload), now)
    expected = args.expected_close if args.fixture else official_close(now)
    if expected is not None and current[0] != expected:
        raise Invalid(f"source close {current[0]} does not match official close {expected}")
    path = args.output
    old = path.read_bytes() if path.exists() else None
    previous = validate(read_json(old), now) if old is not None else None
    changed = compare(current, previous, payload, old, now)
    morning = morning_snapshot(read_json(payload), payload)
    # The workflow commits both files only after this process succeeds.
    if changed:
        write_atomic(path, payload)
    if not args.morning_output.exists() or args.morning_output.read_bytes() != morning:
        write_atomic(args.morning_output, morning)
    if not changed:
        print("Full backup unchanged; morning projection verified.")
    close, stamp, target, count, _ = current
    print(f"Validated close={close} exported_at={stamp.isoformat()} preopen_target={target} "
          f"stocks={count} sha256={hashlib.sha256(payload).hexdigest()}")


if __name__ == "__main__":
    try:
        main()
    except Invalid as exc:
        # Fixed validation messages only: never log payloads or secrets.
        sys.exit(f"Mirror failed: {exc}")
    except Exception as exc:
        sys.exit(f"Mirror failed: {type(exc).__name__}")
