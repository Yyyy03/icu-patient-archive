"""Retry policy for the daily job; no model verdicts are generated here."""
import datetime as dt

TZ = dt.timezone(dt.timedelta(hours=8))
SUCCESS = 'published_verified'

def now():
    return dt.datetime.now(dt.timezone.utc)

def runtime_budget_seconds(timestamp, hours):
    """A late manual catch-up must leave time for tomorrow's scheduled cutoff."""
    local=timestamp.astimezone(TZ)
    next_run=local.replace(hour=8,minute=0,second=0,microsecond=0)
    if next_run<=local:
        next_run+=dt.timedelta(days=1)
    available=(next_run-local).total_seconds()-3600
    if available<=0:  # An overdue job starting just before 08:00 covers the same source cutoff.
        available+=86400
    return min(hours*3600,available)

def source_blocked(event):
    return bool(event.get('requires_source_confirmation') or '要求待核' in event.get('reason', ''))

def attempts_today(event, timestamp):
    return int(event.get('attempts_today', 0)) if event.get('attempt_date') == timestamp.astimezone(TZ).date().isoformat() else 0

def retryable(event, timestamp, maximum):
    if not event:
        return True
    if event.get('status') in {SUCCESS, 'readback_failed'} or source_blocked(event):
        return False
    if attempts_today(event, timestamp) >= maximum:
        return False
    return True

def eligible(event, timestamp, maximum):
    if not retryable(event, timestamp, maximum):
        return False
    after = (event or {}).get('next_attempt_after')
    if after and timestamp < dt.datetime.fromisoformat(after):
        return False
    return True

def record_attempt(previous, event, timestamp, retry_seconds):
    count = attempts_today(previous or {}, timestamp) + 1
    event.update(attempt_date=timestamp.astimezone(TZ).date().isoformat(), attempts_today=count,
                 last_attempt_at=timestamp.isoformat(), requires_source_confirmation=source_blocked(event))
    if event['status'] != SUCCESS and not event['requires_source_confirmation'] and event['status'] != 'readback_failed':
        event['next_attempt_after'] = (timestamp + dt.timedelta(seconds=min(900, retry_seconds * 2 ** (count - 1)))).isoformat()
    return event

def exit_code(complete, readback_failed=False):
    return 0 if complete and not readback_failed else 2
