# Mirror coordination

## Verified incident (2026-12-04)

Runs 47300129226, 47321746540 and 47325956945 were scheduled runs at
16:44, 19:04 and 19:31 Taipei. The last failure log shows TWSE OpenAPI=12/03,
RWD=12/04, selected=12/04, source=12/03. The local producer starts at 20:00
and repeats through 22:00. Its verified receipt is 22:01:26; the public export
is 22:00:05.783700. Run 47421129773 at 04:41 next day succeeded.
This proves a producer/mirror timing mismatch, not corrupted source JSON.
The precise reason GitHub ran these cron jobs outside the documented window
is not established; scheduled Actions are not a precision scheduler.

## Operation

- `repository_dispatch: public-reports-ready` is the preferred trigger. Never trust
  event payload dates or bytes: always refetch the fixed public URL and verify TWSE.
- Publisher `mirror_dispatch.py` is called **after** `verify_public`. It requires
  a securely provisioned `FUGUI_MIRROR_DISPATCH_TOKEN` (Contents:write). No token is
  stored in this repository. Until configured, event delivery is NOT activated;
  the 15-minute scheduled fallback remains operational. Accepted dispatch does
  not mean successful mirror execution; check the Actions result.
- One concurrency group, no cancellation. Every job checks out current main.
  Reports, morning projection and status share one normal fast-forward commit.
  No force push, merge or rebase of generated reports on conflict. A stale push
  fails without overwriting newer data; the next job refetches everything.
- One attempt per runner, no sleeping. Status persists in `sync-status.json`.
  Before the existing publisher's 20:00 start plus 20-minute processing allowance,
  lag is WAITING_SOURCE without consuming retries. `READY_AFTER` is an operational
  constant in mirror.py, not a stock strategy setting.
- Afterwards, initial lag starts a two-hour deadline. Eight additional checks
  are due 15 minutes apart. Repeated early triggers do not consume retries or
  extend the deadline. Source ready always runs validation immediately. A delayed
  scheduler checks the wall-clock deadline at its next actual invocation; it
  cannot promise a notification exactly at the two-hour mark.
- Failed JSON, schema, HTTP, permission, time regression and program errors are
  FAILED immediately. Expired lag is FAILED. Workflow persists safe status then
  fails the job, preserving GitHub's normal failure notification mechanism.
- WAITING_SOURCE, RETRYING, NO_CHANGE, MARKET_CLOSED are non-failure outcomes.
  Recovery remains possible after expiration, but the original deadline is not
  silently reset for the same expected close.

## Calendar and limits

The actual latest published TWSE session is the mandatory equality target;
today's calendar date is never substituted. Annual holiday responses must match
the requested year and schema. Reopening markers are not holidays. The previous
month is queried for an explicit official no-data response at month rollover.
Long Lunar New Year closures are not rejected merely for exceeding 10 days.

Annual calendars alone cannot certify an unannounced typhoon closure. When a
scheduled session has no published close, status says
`current_session_or_emergency_closure_unconfirmed`; it does NOT infer closure or
invent a current close. A dedicated authoritative emergency-announcement feed
has not been established. Network/calendar corruption still fails. The 40-day
maximum official quote age is a sanity limit, not a guessed holiday calendar.

`last_successful_sync_at` records a verified successful reconciliation (including
the initial check of an already identical pair); subsequent NO_CHANGE checks
retain it and update `last_verified_at`. Git commit/push is the publication boundary.
If any file-write step fails, only failure status can be staged. No partial report
pair is published. Local runner workspaces are disposable, not public releases.

## Verification

`python3 -m unittest -v test_mirror` uses synthetic, offline fixtures. It covers
normal/date/hash consistency, wait/retry/success/deadline, weekends, annual holidays,
long Spring Festival, intraday, unconfirmed closure, malformed JSON/schema,
network/permission errors, regression, projection/write failure, month rollover,
and workflow concurrency/staging guards. Workflow concurrency is also configured
on GitHub; the static assertion alone is not a live simultaneous-run stress test.

Checkout is pinned to v6.1.0 commit
`d23441a48e516b6c34aea4fa41551a30e30af803`, whose action.yml declares node24.
Minimum runner 2.327.1; observed runner 2.338.2 satisfies it.
Official source: https://github.com/actions/checkout/tree/v6.1.0

No selection logic, source reports schema, stock values or trading systems changed.
