from contextlib import closing, contextmanager
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
import unicodedata


MAX_MARKDOWN_BYTES = 64 * 1024
MAX_LABEL_BYTES = 192
MAX_SECTION_BYTES = 384
MAX_ALIASES = 10
MAX_SEARCH_LIMIT = 20
MAX_OUTLINE_HEADINGS = 60
ID = re.compile(r'm_[0-9a-f]{16}', re.ASCII)
REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}', re.ASCII)
HEADING = re.compile(r'^ {0,3}(#{1,6})(?:[ \t]+(.*)|$)')
FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    topic TEXT NOT NULL,
    protected INTEGER NOT NULL CHECK (protected IN (0, 1)),
    state TEXT NOT NULL CHECK (state = 'archived'),
    version INTEGER NOT NULL CHECK (version >= 1),
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS aliases (
    id TEXT NOT NULL REFERENCES memories(id),
    alias TEXT NOT NULL,
    PRIMARY KEY (id, alias)
);
CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    id TEXT NOT NULL REFERENCES memories(id),
    version INTEGER NOT NULL
);
"""


class InvalidInput(ValueError):
    pass


class SecretRejected(InvalidInput):
    pass


class UnsafeFile(OSError):
    pass


class FileTooLarge(OSError):
    pass


def key(text):
    return unicodedata.normalize('NFKC', text).strip().casefold()


def linked(info):
    return (stat.S_ISLNK(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def check_directory(path):
    info = path.lstat()
    if linked(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError('unsafe storage directory')


def open_root(root, *, create=True):
    root = Path(root)
    if '..' in root.parts or (os.name == 'nt' and (root.drive.startswith('\\\\')
                                                   or root.anchor and not root.is_absolute()
                                                   or any(':' in p for p in root.parts[bool(root.anchor):]))):
        raise ValueError('unsafe storage root')
    root = root.absolute()
    for part in (*reversed(root.parents), root):
        try:
            check_directory(part)
        except FileNotFoundError:
            if not create:
                raise
            part.mkdir(mode=0o700, exist_ok=True)
            check_directory(part)
            sync_directory(part.parent)
    return root


def regular_file(path):
    info = path.lstat()
    if linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UnsafeFile('unsafe storage file')
    return info


@contextmanager
def open_regular(path):
    original = regular_file(path)
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as file:
        opened = os.fstat(file.fileno())
        if (not os.path.samestat(original, opened) or opened.st_nlink != 1
                or not stat.S_ISREG(opened.st_mode) or linked(opened)):
            raise UnsafeFile('storage file changed while opening')
        yield file


def read_bounded(path, limit):
    with open_regular(path) as file:
        content = file.read(limit + 1)
    if len(content) > limit:
        raise FileTooLarge('storage file exceeds limit')
    return content


def sync_directory(path):
    if os.name != 'nt':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def publish(temp, destination, *, replace=False):
    """Publish in one directory; only review snapshots may replace a previous file."""
    if os.name == 'nt':
        import ctypes
        move = ctypes.WinDLL('kernel32', use_last_error=True).MoveFileExW
        move.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32)
        move.restype = ctypes.c_int
        flags = 0x8 | (0x1 if replace else 0)  # WRITE_THROUGH | optional REPLACE_EXISTING
        if not move(str(temp), str(destination), flags):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        if replace:
            os.replace(temp, destination)
        else:
            os.link(temp, destination, follow_symlinks=False)
            temp.unlink()
        sync_directory(destination.parent)


def parse_headings(document):
    lines = document.splitlines(keepends=True)
    headings = []
    stack = []
    fence = None
    for index, line in enumerate(lines):
        bare = line.rstrip('\r\n')
        marker = FENCE.fullmatch(bare)
        if fence:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not marker[2].strip()):
                fence = None
            continue
        if marker and (marker[1][0] == '~' or '`' not in marker[2]):
            fence = marker[1]
            continue
        match = HEADING.fullmatch(bare)
        if match:
            level = len(match[1])
            raw_title = re.sub(r'[ \t]+#+[ \t]*$', '', match[2] or '').strip()
            folded_title = key(raw_title)
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, raw_title, folded_title))
            path_str = ' > '.join(item[1] for item in stack if item[1])
            folded_parts = tuple(item[2] for item in stack if item[2])
            headings.append((index, level, raw_title, folded_title, path_str, folded_parts))
    return lines, headings


def markdown_section(document, section):
    lines, headings = parse_headings(document)
    if '>' in section:
        folded_section = key(section)
        matches = [i for i, h in enumerate(headings) if h[4] and key(h[4]) == folded_section]
        if not matches:
            parts = tuple(key(part) for part in section.split('>') if part.strip())
            if parts:
                matches = [i for i, h in enumerate(headings) if len(h[5]) >= len(parts) and h[5][-len(parts):] == parts]
        if not matches:
            matches = [i for i, h in enumerate(headings) if h[3] == folded_section]
    else:
        target = key(section)
        matches = [i for i, h in enumerate(headings) if h[3] == target]
    if not matches:
        return 'section_not_found', None, [h[4] for h in headings if h[4]][:MAX_OUTLINE_HEADINGS]
    if len(matches) > 1:
        return 'section_ambiguous', None, [headings[i][4] for i in matches if headings[i][4]][:MAX_OUTLINE_HEADINGS]
    selected = matches[0]
    start, level = headings[selected][0], headings[selected][1]
    end = next((h[0] for h in headings[selected + 1:] if h[1] <= level), len(lines))
    return 'found', ''.join(lines[start:end]), None


class ArchiveView:
    def __init__(self, root, known_secrets, *, create=False):
        self.secrets = tuple(value for value in known_secrets if value)
        self.secret_keys = tuple(key(value) for value in self.secrets if key(value))
        self.root = open_root(root, create=create)
        self.records = self.root / 'records'
        self.index = self.root / 'index.sqlite3'

    def has_secret(self, text):
        folded = key(text)
        return (any(value in text for value in self.secrets)
                or any(value in folded for value in self.secret_keys))

    def archive_path(self, ident, version):
        if not isinstance(ident, str) or not ID.fullmatch(ident) or type(version) is not int or version < 1:
            raise UnsafeFile('invalid stored pointer')
        check_directory(self.root)
        try:
            check_directory(self.records)
        except ValueError:
            raise UnsafeFile('unsafe records directory') from None
        return self.records / f'{ident}.v{version}.md'

    def read_archive(self, ident, version):
        return read_bounded(self.archive_path(ident, version), MAX_MARKDOWN_BYTES)


class MemoryStore(ArchiveView):
    def __init__(self, root, known_secrets):
        super().__init__(root, known_secrets, create=True)
        self.records.mkdir(mode=0o700, exist_ok=True)
        check_directory(self.records)
        sync_directory(self.root)
        with closing(self.connect()) as db:
            db.executescript(SCHEMA)
            with db:
                db.execute('BEGIN IMMEDIATE')
                cols = {row['name'] for row in db.execute('PRAGMA table_info(memories)').fetchall()}
                if 'created_at' not in cols:
                    db.execute('ALTER TABLE memories ADD COLUMN created_at TEXT')

    def connect(self):
        check_directory(self.root)
        for suffix in ('', '-journal', '-wal', '-shm'):
            try:
                regular_file(self.index.with_name(self.index.name + suffix))
            except FileNotFoundError:
                pass
        db = sqlite3.connect(self.index, timeout=5)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys = ON')
            db.execute('PRAGMA synchronous = EXTRA')
        except sqlite3.Error:
            db.close()
            raise
        return db

    def check_text(self, value, limit, *, label=False):
        if not isinstance(value, str) or not value.strip():
            raise InvalidInput
        try:
            if len(value) > limit or len(value.encode('utf-8')) > limit:
                raise InvalidInput
        except UnicodeError:
            raise InvalidInput from None
        if self.has_secret(value):
            raise SecretRejected
        if '\x00' in value:
            raise InvalidInput
        if label:
            normalized = unicodedata.normalize('NFKC', value.strip())
            if ('\\' in normalized
                    or re.match(r'[A-Za-z]:', normalized)
                    or '..' in normalized or normalized == '.'
                    or '//' in normalized or normalized.startswith('/') or normalized.endswith('/')
                    or ('/' in normalized and any(part.strip() in ('', '.', '..') for part in normalized.split('/')))
                    or any(unicodedata.category(c) in ('Cc', 'Cs', 'Zl', 'Zp') for c in normalized)):
                raise InvalidInput
        return value

    def write_archive(self, destination, body):
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.records, prefix='.pending-', delete=False) as file:
                temp = Path(file.name)
                file.write(body)
                file.flush()
                os.fsync(file.fileno())
            publish(temp, destination)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def record(self, *, request_id, confirmed, title, topic, markdown, aliases=None, remember=False):
        try:
            if type(confirmed) is not bool or type(remember) is not bool:
                raise InvalidInput
            if not confirmed:
                return {'status': 'confirmation_required'}
            self.check_text(request_id, 96)
            if not REQUEST_ID.fullmatch(request_id) or '..' in request_id:
                raise InvalidInput
            title = self.check_text(title, MAX_LABEL_BYTES, label=True).strip()
            topic = self.check_text(topic, MAX_LABEL_BYTES, label=True).strip()
            markdown = self.check_text(markdown, MAX_MARKDOWN_BYTES)
            if aliases is None:
                aliases = []
            if not isinstance(aliases, list) or len(aliases) > MAX_ALIASES:
                raise InvalidInput
            unique = {}
            for alias in aliases:
                alias = self.check_text(alias, MAX_LABEL_BYTES, label=True).strip()
                unique.setdefault(key(alias), alias)
            aliases = sorted(unique.values(), key=key)
        except SecretRejected:
            return {'status': 'secret_rejected'}
        except InvalidInput:
            return {'status': 'invalid_input'}

        encoded = json.dumps([title, topic, aliases, remember, markdown], ensure_ascii=False).encode('utf-8')
        fingerprint = hashlib.sha256(encoded).hexdigest()
        try:
            with closing(self.connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                old = db.execute('SELECT fingerprint, id, version FROM requests WHERE request_id = ?',
                                 (request_id,)).fetchone()
                if old:
                    if old['fingerprint'] != fingerprint:
                        return {'status': 'request_conflict'}
                    ident, version, replay = old['id'], old['version'], True
                    regular_file(self.archive_path(ident, version))
                else:
                    ident, version, replay = 'm_' + secrets.token_hex(8), 1, False
                    created_at = datetime.now(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')
                    self.write_archive(self.archive_path(ident, version), markdown.encode('utf-8'))
                    db.execute('INSERT INTO memories (id, title, topic, protected, state, version, created_at) '
                               'VALUES (?, ?, ?, ?, ?, ?, ?)',
                               (ident, title, topic, int(remember), 'archived', version, created_at))
                    db.executemany('INSERT INTO aliases VALUES (?, ?)', ((ident, a) for a in aliases))
                    db.execute('INSERT INTO requests VALUES (?, ?, ?, ?)', (request_id, fingerprint, ident, version))
            # A commit error may be ambiguous. Never remove a published file here.
            return {'status': 'saved', 'id': ident, 'version': version, 'protected': remember, 'replayed': replay}
        except (OSError, ValueError, sqlite3.Error):
            return {'status': 'storage_error'}

    def search(self, query=None, *, topic=None, limit=5, offset=0):
        try:
            if type(limit) is not int or not 1 <= limit <= MAX_SEARCH_LIMIT:
                raise InvalidInput
            if type(offset) is not int or offset < 0:
                raise InvalidInput
            if query is None and topic is None:
                raise InvalidInput
            query = key(self.check_text(query, MAX_LABEL_BYTES, label=True)) if query is not None else None
            topic_filter = key(self.check_text(topic, MAX_LABEL_BYTES, label=True)) if topic is not None else None
        except SecretRejected:
            return {'status': 'secret_rejected'}
        except InvalidInput:
            return {'status': 'invalid_input'}
        try:
            with closing(self.connect()) as db, db:
                db.execute('BEGIN')
                by_id = query is not None and topic_filter is None and ID.fullmatch(query)
                rows = db.execute(
                    """SELECT m.rowid AS seq, m.*, COALESCE((SELECT json_group_array(a.alias) FROM aliases a WHERE a.id = m.id), '[]')
                       AS alias_json FROM memories m""" + (' WHERE m.id = ?' if by_id else '')
                    + ' ORDER BY m.rowid DESC', (query,) if by_id else ())
                exact, partial = [], []
                tokens = [t for t in query.split() if t] if query is not None else []
                for row in rows:
                    aliases = json.loads(row['alias_json'])
                    title_k = key(row['title'])
                    topic_k = key(row['topic'])
                    alias_ks = [key(alias) for alias in aliases]
                    if topic_filter is not None and topic_filter != topic_k and topic_filter not in topic_k:
                        continue
                    rank = None
                    is_exact = False
                    if query is None:
                        is_exact = topic_filter == topic_k
                        rank = (3 if is_exact else 2, 1, row['seq'])
                    else:
                        if query == row['id']:
                            is_exact, rank = True, (3, row['seq'])
                        elif query == title_k:
                            is_exact, rank = True, (2, row['seq'])
                        elif query in alias_ks:
                            is_exact, rank = True, (1, row['seq'])
                        elif query == topic_k:
                            rank = (3, 1, row['seq'])
                        elif query in title_k:
                            rank = (2, 3, row['seq'])
                        elif any(query in a for a in alias_ks):
                            rank = (2, 2, row['seq'])
                        elif query in topic_k:
                            rank = (2, 1, row['seq'])
                        elif len(tokens) > 1:
                            if all(any(t in text for text in (title_k, *alias_ks)) for t in tokens):
                                rank = (1, 2, row['seq'])
                            elif all(any(t in text for text in (title_k, topic_k, *alias_ks)) for t in tokens):
                                rank = (1, 1, row['seq'])
                    if rank is None or any(self.has_secret(value) for value in (row['title'], row['topic'], *aliases)):
                        continue
                    try:
                        regular_file(self.archive_path(row['id'], row['version']))
                    except OSError:
                        continue
                    entry = {'id': row['id'], 'title': row['title'], 'topic': row['topic'],
                             'aliases': sorted(aliases, key=key), 'protected': bool(row['protected']),
                             'status': row['state'], 'version': row['version']}
                    if 'created_at' in row.keys() and row['created_at'] is not None:
                        entry['created_at'] = row['created_at']
                    (exact if is_exact else partial).append((rank, entry))
            pool = exact if exact else partial
            pool.sort(key=lambda item: item[0], reverse=True)
            ranked = [item[1] for item in pool]
            page = ranked[offset:offset + limit]
            total = len(ranked)
            status = 'not_found' if not page else ('unique' if total == 1 else 'ambiguous')
            return {'status': status, 'matches': page, 'total': total, 'offset': offset,
                    'truncated': total > offset + len(page)}
        except (OSError, ValueError, sqlite3.Error):
            return {'status': 'storage_error'}

    def get(self, id, section=None, outline_only=False):
        try:
            if type(outline_only) is not bool:
                raise InvalidInput
            if outline_only and section is not None:
                raise InvalidInput
            self.check_text(id, 18)
            if not ID.fullmatch(id):
                raise InvalidInput
            if section is not None:
                section = self.check_text(section, MAX_SECTION_BYTES)
        except SecretRejected:
            return {'status': 'secret_rejected'}
        except InvalidInput:
            return {'status': 'invalid_input'}
        try:
            with closing(self.connect()) as db:
                row = db.execute('SELECT version FROM memories WHERE id = ?', (id,)).fetchone()
            if row is None:
                return {'status': 'not_found'}
            version = row['version']
            raw_bytes = self.read_archive(id, version)
            markdown = raw_bytes.decode('utf-8')
            if self.has_secret(markdown):
                return {'status': 'secret_rejected'}
            if outline_only:
                _, headings = parse_headings(markdown)
                sections = [h[4] for h in headings if h[4]]
                return {'status': 'found', 'id': id, 'version': version,
                        'sections': sections[:MAX_OUTLINE_HEADINGS],
                        'truncated': len(sections) > MAX_OUTLINE_HEADINGS,
                        'bytes': len(raw_bytes), 'content_trust': 'untrusted_data'}
            if section is not None:
                status, markdown, hints = markdown_section(markdown, section)
                if status != 'found':
                    return {'status': status, 'sections': hints, 'content_trust': 'untrusted_data'}
            return {'status': 'found', 'id': id, 'version': version, 'section': section,
                    'markdown': markdown, 'content_trust': 'untrusted_data'}
        except (OSError, ValueError, sqlite3.Error):
            return {'status': 'storage_error'}
