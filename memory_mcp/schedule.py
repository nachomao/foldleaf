"""Private, bounded daily review scheduler; never edits systemd units or archives."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, time as walltime, timedelta
import errno
import hmac
import json
import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .review import latest_path, private, refresh_review, write_private
from .store import read_bounded, regular_file


MAX_DELAY = 240
MAX_STATE = 4096
CLOCK = re.compile(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]')
ZONE = re.compile(r'[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*')


class Busy(OSError):
    pass


def minutes(value):
    if not isinstance(value, str) or not CLOCK.fullmatch(value):
        raise ValueError('expected HH:MM')
    return int(value[:2]) * 60 + int(value[3:])


def zone(key):
    if not isinstance(key, str) or len(key) > 96 or not ZONE.fullmatch(key):
        raise ValueError('expected IANA time zone')
    try:
        return ZoneInfo(key)
    except ZoneInfoNotFoundError:
        raise ValueError('unknown time zone') from None


def new_plan(time, timezone, random_delay_minutes):
    start = minutes(time)
    zone(timezone)
    if (type(random_delay_minutes) is not int or not 0 <= random_delay_minutes <= MAX_DELAY
            or start + random_delay_minutes >= 1440):
        raise ValueError('invalid delay')
    return {'time': time, 'timezone': timezone, 'random_delay_minutes': random_delay_minutes}


@dataclass(frozen=True)
class Policy:
    timezone: str | None = None
    window: str | None = None

    def __post_init__(self):
        if self.timezone is not None:
            zone(self.timezone)
        if self.window is not None:
            if not self.timezone or self.window.count('-') != 1:
                raise ValueError('schedule window requires a time zone')
            begin, end = map(minutes, self.window.split('-'))
            if begin > end:
                raise ValueError('schedule window crosses midnight')

    def permits(self, plan):
        if self.timezone and plan['timezone'] != self.timezone:
            return False
        if self.window:
            lo, hi = map(minutes, self.window.split('-'))
            start = minutes(plan['time'])
            return lo <= start and start + plan['random_delay_minutes'] <= hi
        return True

    def default(self):
        start, end = self.window.split('-') if self.window else ('00:00', '23:59')
        return new_plan(start, self.timezone or 'UTC', min(MAX_DELAY, minutes(end) - minutes(start)))

    def window_open(self, now):
        if not self.window:
            return True
        lo, hi = map(minutes, self.window.split('-'))
        return lo <= now.hour * 60 + now.minute <= hi


def policy_environment():
    return Policy(os.environ.get('MEMORY_SCHEDULE_TIMEZONE'), os.environ.get('MEMORY_SCHEDULE_WINDOW'))


def slot(plan, day, seed):
    message = f"{plan['timezone']}|{plan['time']}|{day.isoformat()}".encode('ascii')
    draw = int.from_bytes(hmac.digest(seed, message, 'sha256')[:8], 'big')
    offset = draw % (plan['random_delay_minutes'] + 1)
    base = datetime.combine(day, walltime.fromisoformat(plan['time'])) + timedelta(minutes=offset)
    # Fall back uses the first occurrence. Spring gap rolls forward by the gap.
    return base.replace(tzinfo=zone(plan['timezone']), fold=0).astimezone(UTC)


def utc(text):
    if not isinstance(text, str):
        raise ValueError('invalid schedule timestamp')
    value = datetime.fromisoformat(text)
    if value.utcoffset() != timedelta(0):
        raise ValueError('expected UTC schedule timestamp')
    return value.astimezone(UTC)


@contextmanager
def lock(store):
    path = latest_path(store, create=True).with_name('schedule.lock')
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    info = regular_file(path)
    private(path)
    fd = os.open(path, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
    try:
        opened = os.fstat(fd)
        if not os.path.samestat(info, opened) or opened.st_nlink != 1:
            raise OSError('schedule lock changed while opening')
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise Busy('schedule is busy') from None
            raise
        yield
    finally:
        os.close(fd)


class Scheduler:
    def __init__(self, store, policy=None):
        self.store = store
        self.policy = policy if policy is not None else Policy()
        self.seed = (store.secrets[0] if store.secrets else 'foldleaf-schedule').encode('utf-8')

    def read(self):
        try:
            path = latest_path(self.store).with_name('schedule.json')
            regular_file(path)
            private(path)
            state = json.loads(read_bounded(path, MAX_STATE))
        except FileNotFoundError:
            return {'plan': None, 'active_after': None, 'last_run': None}
        if not isinstance(state, dict) or state.keys() != {'plan', 'active_after', 'last_run'}:
            raise ValueError('invalid schedule state')
        if state['plan'] is not None:
            plan = state['plan']
            if not isinstance(plan, dict) or plan.keys() != {'time', 'timezone', 'random_delay_minutes'}:
                raise ValueError('invalid schedule plan')
            state['plan'] = new_plan(**plan)
        for name in ('active_after', 'last_run'):
            if state[name] is not None:
                utc(state[name])
        return state

    def write(self, state):
        path = latest_path(self.store).with_name('schedule.json')
        write_private(path, (json.dumps(state, sort_keys=True) + '\n').encode('ascii'))

    def timing(self, state, now):
        plan = state['plan'] or self.policy.default()
        if not self.policy.permits(plan):
            raise ValueError('stored schedule outside current policy')
        local = zone(plan['timezone'])
        today = now.astimezone(local).date()
        candidates = sorted({slot(plan, today + timedelta(days=i), self.seed) for i in range(-2, 3)})
        active = utc(state['active_after']) if state['active_after'] else now
        last = utc(state['last_run']) if state['last_run'] else None
        already_today = last is not None and last.astimezone(local).date() >= today
        missed = not already_today and any(active < t <= now and (last is None or t > last) for t in candidates)
        due = missed and self.policy.window_open(now.astimezone(local))
        next_run = next((t for t in candidates if t > max(now, active, last or now)
                         and (last is None or t.astimezone(local).date() > last.astimezone(local).date())), None)
        if missed and not due:
            # A wake-up outside the owner's window catches up in the next allowed window.
            start_time = self.policy.window.split('-')[0]
            start_plan = new_plan(start_time, plan['timezone'], 0)
            eligible = (slot(start_plan, today + timedelta(days=i), self.seed) for i in range(3))
            next_run = next((t for t in eligible if t > now and self.policy.window_open(t.astimezone(local))), next_run)
        return plan, due, (now if due else next_run)

    def view(self, state, now, status):
        plan, due, next_run = self.timing(state, now)
        return {'status': status, 'source': 'configured' if state['plan'] else 'default', 'schedule': plan,
                'policy': {'timezone': self.policy.timezone, 'window': self.policy.window}, 'due': due,
                'next_run_at': next_run.astimezone(zone(plan['timezone'])).isoformat(timespec='seconds') if next_run else None,
                'last_run_at': state['last_run']}

    def get(self, *, now=None):
        try:
            return self.view(self.read(), now or datetime.now(UTC), 'ready')
        except (OSError, ValueError, OverflowError, RecursionError):
            return {'status': 'schedule_error'}

    def set(self, *, time, timezone, confirmed, random_delay_minutes=0, now=None):
        try:
            if type(confirmed) is not bool:
                raise ValueError('expected confirmation')
            if not confirmed:
                return {'status': 'confirmation_required'}
            plan = new_plan(time, timezone, random_delay_minutes)
        except ValueError:
            return {'status': 'invalid_input'}
        if not self.policy.permits(plan):
            return {'status': 'outside_window'}
        try:
            with lock(self.store):
                now = now or datetime.now(UTC)
                state = self.read()
                if state['plan'] == plan:
                    return self.view(state, now, 'unchanged')
                state.update(plan=plan, active_after=now.isoformat())
                self.write(state)
                return self.view(state, now, 'saved')
        except Busy:
            return {'status': 'busy'}
        except (OSError, ValueError, OverflowError, RecursionError):
            return {'status': 'schedule_error'}

    def tick(self, *, now=None):
        try:
            with lock(self.store):
                checked = now or datetime.now(UTC)
                state = self.read()
                if state['active_after'] is None:
                    state['active_after'] = checked.isoformat()
                    self.write(state)
                    return 'waiting'
                if not self.timing(state, checked)[1]:
                    return 'waiting'
                result = refresh_review(self.store)
                state['last_run'] = (now or datetime.now(UTC)).isoformat()
                self.write(state)
                return result
        except Busy:
            return 'busy'

    def refresh(self):
        with lock(self.store):
            return refresh_review(self.store)
