"""Read committed archives and publish a bounded, deterministic review snapshot."""

from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from typing import Annotated, Literal
import unicodedata

from pydantic import BaseModel, ConfigDict, Field

from .store import (FENCE, ID, FileTooLarge, UnsafeFile, check_directory, key,
                    open_regular, publish, read_bounded, regular_file, sync_directory)


MAX_SCAN = 5000
MAX_REPORT = 64 * 1024
MAX_THEMES, MAX_SOURCES = 12, 6
MAX_DUPLICATES, MAX_IDS = 20, 8
MAX_ANOMALIES = 30
MARKER = re.compile(r'^(?:[-*+]\s+)?(?:[*_]{1,2})?(日期|date|状态|status|completion)(?:[*_]{1,2})?\s*[:：]\s*(?:[*_]{1,2})?\s*(.*?)\s*$', re.I)
ISO_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
CHECKBOX = re.compile(r'^[-*+]\s+\[[ xX]\]')
BULLET = re.compile(r'^[-*+]\s+(.*)$')
UNSAFE_EXCERPT = re.compile(r'[<>\x00-\x1f\x7f\\]|://')
Count = Annotated[int, Field(ge=0)]
ShortId = Annotated[str, Field(pattern=r'^m_[0-9a-f]{16}$', min_length=18, max_length=18)]
Label = Annotated[str, Field(min_length=1, max_length=192)]
Completion = Literal['completed', 'open', 'unspecified']


class Shape(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Source(Shape):
    id: ShortId
    title: Label
    protected: bool
    completion: Completion
    date: Annotated[str, Field(pattern=r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$')] | None = None
    excerpt: Annotated[str, Field(min_length=1, max_length=81)] | None = None


class Theme(Shape):
    topic: Label
    count: Count
    completed: Count
    open: Count
    unspecified: Count
    dated: Count
    sources: Annotated[list[Source], Field(max_length=MAX_SOURCES)]


class Duplicate(Shape):
    ids: Annotated[list[ShortId], Field(min_length=2, max_length=MAX_IDS)]
    count: Annotated[int, Field(ge=2)]


class Anomaly(Shape):
    id: ShortId | None = None
    code: Literal['invalid_index_entry', 'missing_file', 'unsafe_file', 'file_too_large',
                  'unreadable_file', 'invalid_markdown', 'sensitive_content']


class Stats(Shape):
    indexed: Count
    scanned: Count
    readable: Count
    protected: Count
    themes: Count
    completed: Count
    open: Count
    unspecified: Count
    dated: Count
    duplicate_groups: Count
    anomalies: Count


class Report(Shape):
    status: Literal['ready']
    schema_version: Literal[1]
    content_trust: Literal['untrusted_data']
    truncated: bool
    stats: Stats
    themes: Annotated[list[Theme], Field(max_length=MAX_THEMES)]
    duplicates: Annotated[list[Duplicate], Field(max_length=MAX_DUPLICATES)]
    anomalies: Annotated[list[Anomaly], Field(max_length=MAX_ANOMALIES)]


def private(path):
    if os.name != 'nt':
        info = path.lstat()
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise UnsafeFile('review permissions are not private')
        return
    import pywintypes
    import win32api
    import win32security as acl

    try:
        token = acl.OpenProcessToken(win32api.GetCurrentProcess(), acl.TOKEN_QUERY)
        try:
            current = acl.ConvertSidToStringSid(acl.GetTokenInformation(token, acl.TokenUser)[0])
        finally:
            token.Close()
        allowed = {current, 'S-1-5-18', 'S-1-5-32-544', 'S-1-3-4'}  # user, SYSTEM, admins, owner rights
        sd = acl.GetNamedSecurityInfo(str(path), acl.SE_FILE_OBJECT,
                                      acl.OWNER_SECURITY_INFORMATION | acl.DACL_SECURITY_INFORMATION)
        dacl = sd.GetSecurityDescriptorDacl()
        if dacl is None or acl.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner()) not in allowed:
            raise UnsafeFile('review permissions are not private')
        for i in range(dacl.GetAceCount()):
            ace = dacl.GetAce(i)
            if ace[0][0] == acl.ACCESS_DENIED_ACE_TYPE:
                continue
            if ace[0][0] != acl.ACCESS_ALLOWED_ACE_TYPE or acl.ConvertSidToStringSid(ace[-1]) not in allowed:
                raise UnsafeFile('review permissions are not private')
    except pywintypes.error:
        raise UnsafeFile('review permissions could not be checked') from None


def lock_private_dir(path):
    if os.name != 'nt':
        return
    import ntsecuritycon as con
    import pywintypes
    import win32api
    import win32security as acl

    try:
        token = acl.OpenProcessToken(win32api.GetCurrentProcess(), acl.TOKEN_QUERY)
        try:
            user_sid = acl.GetTokenInformation(token, acl.TokenUser)[0]
        finally:
            token.Close()
        dacl = acl.ACL()
        flags = con.OBJECT_INHERIT_ACE | con.CONTAINER_INHERIT_ACE
        for sid in (
            user_sid,
            acl.ConvertStringSidToSid('S-1-5-18'),
            acl.ConvertStringSidToSid('S-1-5-32-544'),
        ):
            dacl.AddAccessAllowedAceEx(acl.ACL_REVISION, flags, con.FILE_ALL_ACCESS, sid)
        acl.SetNamedSecurityInfo(
            str(path),
            acl.SE_FILE_OBJECT,
            acl.DACL_SECURITY_INFORMATION | acl.PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            dacl,
            None,
        )
    except pywintypes.error:
        raise UnsafeFile('review permissions could not be set') from None


def latest_path(store, *, create=False):
    check_directory(store.root)
    directory = store.root / '.review'
    if create:
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            try:
                lock_private_dir(directory)
            except BaseException:
                try:
                    directory.rmdir()
                except OSError:
                    pass
                raise
            sync_directory(store.root)
    check_directory(directory)
    private(directory)
    return directory / 'latest.json'


def contents(path):
    regular_file(path)
    private(path)
    return read_bounded(path, MAX_REPORT)


def load_review(store):
    try:
        report = Report.model_validate_json(contents(latest_path(store)))
        texts = [t.topic for t in report.themes]
        for theme in report.themes:
            for source in theme.sources:
                texts.extend(s for s in (source.id, source.title, source.date, source.excerpt) if s)
        texts.extend(id for group in report.duplicates for id in group.ids)
        texts.extend(entry.id for entry in report.anomalies if entry.id)
        if any(store.has_secret(value) for value in texts):
            return {'status': 'review_error'}
        return report.model_dump(exclude_none=True)
    except FileNotFoundError:
        return {'status': 'no_report'}
    except (OSError, ValueError):
        return {'status': 'review_error'}


def read_index(store):
    """Use one read transaction; refuse WAL rather than creating SQLite sidecars."""
    check_directory(store.root)
    if any(os.path.lexists(store.index.with_name(store.index.name + ext)) for ext in ('-wal', '-shm')):
        raise UnsafeFile('WAL indices are not supported for review')
    journal = store.index.with_name(store.index.name + '-journal')
    try:
        regular_file(journal)
    except FileNotFoundError:
        pass
    with open_regular(store.index) as file:
        header = file.read(100)
    if not header.startswith(b'SQLite format 3\0') or header[18:20] != b'\1\1':
        raise UnsafeFile('expected V1 rollback-journal index')
    with closing(sqlite3.connect(store.index.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.execute('PRAGMA query_only = ON')
        db.execute('PRAGMA trusted_schema = OFF')
        db.execute('BEGIN')
        expected = db.execute("SELECT type FROM sqlite_master WHERE name = 'memories'").fetchone()
        if expected != ('table',):
            raise UnsafeFile('expected V1 index table')
        count, = db.execute("SELECT count(*) FROM memories WHERE state = 'archived'").fetchone()
        rows = db.execute("""SELECT CASE WHEN length(CAST(id AS BLOB)) = 18 THEN id END,
                            CASE WHEN length(CAST(title AS BLOB)) BETWEEN 1 AND 192 THEN title END,
                            CASE WHEN length(CAST(topic AS BLOB)) BETWEEN 1 AND 192 THEN topic END,
                            protected, version FROM memories WHERE state = 'archived'
                            ORDER BY rowid DESC LIMIT ?""", (MAX_SCAN,)).fetchall()
    return count, rows


def duplicate_digest(markdown):
    normalized = unicodedata.normalize('NFKC', markdown).replace('\r\n', '\n').replace('\r', '\n')
    lines = [line.rstrip(' \t') for line in normalized.split('\n')]
    collapsed = []
    blank = False
    for line in lines:
        if not line:
            if not blank and collapsed:
                collapsed.append('')
            blank = True
        else:
            collapsed.append(line)
            blank = False
    while collapsed and not collapsed[-1]:
        collapsed.pop()
    return hashlib.sha256('\n'.join(collapsed).encode('utf-8')).digest()


def facts(markdown):
    dates, states = set(), set()
    fence, plain_excerpt, bullet_excerpt, comment = None, None, None, False
    whole = markdown.strip()
    for line in markdown.split('\n'):
        bare = line.rstrip('\r')
        marker = FENCE.fullmatch(bare)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            continue
        if marker and (marker[1][0] == '~' or '`' not in marker[2]):
            fence = marker[1]
            continue
        if comment:
            comment = '-->' not in bare
            continue
        if '<!--' in bare:
            comment = '-->' not in bare.split('<!--', 1)[1]
            continue
        if bare.startswith(('    ', '\t')):
            continue
        raw_line = bare.strip()
        field = MARKER.fullmatch(raw_line)
        if field:
            label, value = key(field[1]), key(field[2]).strip('*_` ')
            if label in ('日期', 'date'):
                if ISO_DATE.fullmatch(value):
                    try:
                        dates.add(date.fromisoformat(value).isoformat())
                    except ValueError:
                        pass
            elif value in ('已完成', 'completed', 'done'):
                states.add('completed')
            elif value in ('未完成', 'open', 'pending'):
                states.add('open')
            continue
        if not raw_line or raw_line == whole or raw_line.startswith(('#', '>', '|', '/')) or CHECKBOX.match(raw_line):
            continue
        bullet_match = BULLET.match(raw_line)
        candidate = bullet_match[1].strip() if bullet_match else raw_line
        candidate = re.sub(r'[ \t]+', ' ', candidate.replace('`', '')).strip()
        if (candidate and candidate != whole and not candidate.startswith('/')
                and not UNSAFE_EXCERPT.search(candidate) and any(c.isalnum() for c in candidate)):
            clipped = candidate[:80] + ('…' if len(candidate) > 80 else '')
            if bullet_match:
                if bullet_excerpt is None:
                    bullet_excerpt = clipped
            elif plain_excerpt is None:
                plain_excerpt = clipped
    excerpt = plain_excerpt if plain_excerpt is not None else bullet_excerpt
    return (max(dates) if dates else None,
            next(iter(states)) if len(states) == 1 else 'unspecified', excerpt)


def build_report(store):
    indexed, rows = read_index(store)
    stats = Counter(indexed=indexed, scanned=len(rows), protected=0, readable=0,
                    themes=0, completed=0, open=0, unspecified=0, dated=0, duplicate_groups=0, anomalies=0)
    themes, groups, anomalies = {}, defaultdict(list), []

    def anomaly(id, code):
        stats['anomalies'] += 1
        if len(anomalies) < MAX_ANOMALIES:
            anomalies.append({'code': code, 'id': id})

    for ident, title, topic, protected, version in rows:
        valid_id = isinstance(ident, str) and ID.fullmatch(ident) and not store.has_secret(ident)
        if not valid_id or not all(isinstance(text, str) and 0 < len(text) <= 192 for text in (title, topic)):
            anomaly(ident if valid_id else None, 'invalid_index_entry')
            continue
        stats['protected'] += int(bool(protected))
        try:
            body = store.read_archive(ident, version)
            markdown = body.decode('utf-8')
        except FileNotFoundError:
            anomaly(ident, 'missing_file')
        except UnsafeFile:
            anomaly(ident, 'unsafe_file')
        except FileTooLarge:
            anomaly(ident, 'file_too_large')
        except UnicodeError:
            anomaly(ident, 'invalid_markdown')
        except (OSError, ValueError):
            anomaly(ident, 'unreadable_file')
        else:
            if not markdown.strip() or '\x00' in markdown:
                anomaly(ident, 'invalid_markdown')
                continue
            if any(store.has_secret(text) for text in (title, topic, markdown)):
                anomaly(ident, 'sensitive_content')
                continue
            dated, completion, excerpt = facts(markdown)
            if any(store.has_secret(text) for text in (dated, excerpt) if text):
                anomaly(ident, 'sensitive_content')
                continue
            theme = themes.setdefault(key(topic), {'topic': topic, 'count': 0, 'completed': 0,
                                                   'open': 0, 'unspecified': 0, 'dated': 0, 'sources': []})
            theme['count'] += 1
            stats['readable'] += 1
            theme[completion] += 1
            stats[completion] += 1
            theme['dated'] += int(dated is not None)
            stats['dated'] += int(dated is not None)
            if len(theme['sources']) < MAX_SOURCES:
                theme['sources'].append({'id': ident, 'title': title, 'protected': bool(protected),
                                         'completion': completion, 'date': dated, 'excerpt': excerpt})
            if not protected:
                groups[duplicate_digest(markdown)].append(ident)

    categories = sorted(themes.values(), key=lambda t: (-t['count'], key(t['topic'])))
    duplicates = sorted((sorted(ids) for ids in groups.values() if len(ids) > 1), key=lambda ids: (-len(ids), ids[0]))
    stats['themes'], stats['duplicate_groups'] = len(categories), len(duplicates)
    truncated = (indexed > len(rows) or len(categories) > MAX_THEMES or len(duplicates) > MAX_DUPLICATES
                 or stats['anomalies'] > MAX_ANOMALIES or any(len(ids) > MAX_IDS for ids in duplicates)
                 or any(theme['count'] > MAX_SOURCES for theme in categories))
    return Report.model_validate({'status': 'ready', 'schema_version': 1, 'content_trust': 'untrusted_data',
                                  'truncated': truncated, 'stats': dict(stats), 'themes': categories[:MAX_THEMES],
                                  'duplicates': [{'ids': ids[:MAX_IDS], 'count': len(ids)}
                                                 for ids in duplicates[:MAX_DUPLICATES]], 'anomalies': anomalies})


def write_private(path, encoded):
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.pending-', delete=False) as file:
            temp = Path(file.name)
            file.write(encoded)
            file.flush()
            os.fsync(file.fileno())
        private(temp)
        publish(temp, path, replace=True)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def encode_report(report):
    return (json.dumps(report.model_dump(exclude_none=True), ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def fit_report(report, limit):
    encoded = encode_report(report)
    if len(encoded) <= limit:
        return encoded
    data = report.model_dump(exclude_none=True)
    data['truncated'] = True

    def current():
        return encode_report(Report.model_validate(data))

    for theme in data['themes']:
        for source in theme['sources']:
            source.pop('excerpt', None)
    encoded = current()
    while len(encoded) > limit and data['anomalies']:
        data['anomalies'].pop()
        encoded = current()
    while len(encoded) > limit and data['duplicates']:
        data['duplicates'].pop()
        encoded = current()
    while len(encoded) > limit and any(theme['sources'] for theme in data['themes']):
        for theme in reversed(data['themes']):
            if theme['sources']:
                theme['sources'].pop()
                encoded = current()
                if len(encoded) <= limit:
                    return encoded
    while len(encoded) > limit and data['themes']:
        data['themes'].pop()
        encoded = current()
    if len(encoded) > limit:
        raise FileTooLarge('review exceeds limit')
    return encoded


def refresh_review(store):
    report = build_report(store)
    encoded = fit_report(report, MAX_REPORT)
    path = latest_path(store, create=True)
    try:
        if contents(path) == encoded:
            return 'unchanged'
    except (FileNotFoundError, FileTooLarge):
        pass
    write_private(path, encoded)
    return 'updated'
