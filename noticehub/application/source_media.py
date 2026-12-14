"""Bounded, message-scoped media. No network, client database, path input or OCR."""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import logging
import os
import re
import sqlite3
import stat
import time
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path

from PIL import Image

MAX_BYTES = 512 * 1024**2
MAX_IMAGE_BYTES = 8 * 1024**2
MAX_PIXELS = 12_000_000
MAX_FRAME_PIXELS = 32_000_000
MAX_FRAMES = 80
MAX_ITEMS = 20
CANDIDATE_SECONDS = 24 * 3600
# The small index is page-limited; leave room for both it and its rollback journal.
INDEX_BYTES = 8 * 1024**2
INDEX_RESERVE = 3 * INDEX_BYTES
_KINDS = ('image', 'sticker', 'animation')
_FORMATS = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'GIF': 'image/gif', 'WEBP': 'image/webp'}
_DIGEST = re.compile(r'[0-9a-f]{64}')
_LOG = logging.getLogger(__name__)


def _sources(values):
    if isinstance(values, str):
        values = [values]
    return list(dict.fromkeys(v for v in (values or ()) if isinstance(v, str) and 0 < len(v) <= 512))


def _safe_path(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise OSError('unexpected link in media cache')


def _validate(raw):
    if len(raw) > MAX_IMAGE_BYTES:
        return 'over_limit', 'byte_limit', '', False
    if not raw:
        return 'missing', 'no_bytes', '', False
    try:
        with Image.open(io.BytesIO(raw), formats=list(_FORMATS)) as image:
            if max(image.size) > 8192 or image.width * image.height > MAX_PIXELS:
                return 'over_limit', 'pixel_limit', '', False
            mime = _FORMATS[image.format]
            image.verify()
        with Image.open(io.BytesIO(raw), formats=list(_FORMATS)) as image:
            # Do not ask GIF for n_frames: it seeks through the entire input.
            pixels = 0
            for frame in range(MAX_FRAMES + 1):
                try:
                    image.seek(frame)
                except EOFError:
                    return 'ready', '', mime, frame > 1
                area = image.width * image.height
                pixels += area
                if frame >= MAX_FRAMES or max(image.size) > 8192 or area > MAX_PIXELS or pixels > MAX_FRAME_PIXELS:
                    return 'over_limit', 'decode_limit', '', False
                image.load()
    except Image.DecompressionBombError:
        return 'over_limit', 'pixel_limit', '', False
    except (OSError, ValueError, IndexError, SyntaxError, OverflowError, RuntimeError, EOFError):
        pass
    return 'missing', 'invalid', '', False


def _data(item):
    raw = item.get('bytes')
    if isinstance(raw, bytes):
        return raw, None
    encoded = item.get('base64')
    if not isinstance(encoded, str):
        return b'', None
    if len(encoded) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
        return b'', ('over_limit', 'byte_limit', '', False)
    try:
        return base64.b64decode(encoded, validate=True), None
    except (binascii.Error, ValueError):
        return b'', ('missing', 'invalid', '', False)


class SourceMediaCache:
    """Use after message admission. Task owners serialize retain/release against their reference writes."""

    def __init__(self, data_dir):
        self.root = Path(data_dir) / 'source-media'

    @contextmanager
    def _tx(self):
        _safe_path(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / 'index.sqlite3'
        for suffix in ('', '-journal', '-wal', '-shm'):
            _safe_path(Path(str(path) + suffix))
        db = sqlite3.connect(path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA temp_store=MEMORY')
            page = db.execute('PRAGMA page_size').fetchone()[0]
            db.execute(f'PRAGMA max_page_count={INDEX_BYTES // page}')
            db.execute('BEGIN IMMEDIATE')  # one writer, including file operations, across instances/processes
            db.execute('CREATE TABLE IF NOT EXISTS sources (sid TEXT PRIMARY KEY, expires REAL NOT NULL, kept INTEGER NOT NULL DEFAULT 0)')
            db.execute('CREATE INDEX IF NOT EXISTS expire ON sources(kept,expires)')
            db.execute('CREATE TABLE IF NOT EXISTS early_retain (sid TEXT PRIMARY KEY, expires REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS slots (sid TEXT NOT NULL, pos INTEGER NOT NULL, id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL, digest TEXT, mime TEXT NOT NULL, size INTEGER NOT NULL, PRIMARY KEY(sid,pos))')
            db.execute('CREATE INDEX IF NOT EXISTS shared ON slots(digest)')
            from noticehub.application.source_blocks import init_blocks
            init_blocks(db)
            yield db
            db.commit()
        finally:
            db.close()

    def _blob(self, digest):
        if not _DIGEST.fullmatch(digest):
            raise ValueError('invalid media digest')
        path = self.root / (digest + '.blob')
        _safe_path(path)
        return path

    def _delete(self, db, ids):
        from noticehub.application.source_blocks import delete_blocks
        for sid in ids:
            delete_blocks(db, sid)
            db.execute('DELETE FROM early_retain WHERE sid=?', (sid,))
            digests = [r[0] for r in db.execute('SELECT DISTINCT digest FROM slots WHERE sid=? AND digest IS NOT NULL', (sid,))]
            db.execute('DELETE FROM slots WHERE sid=?', (sid,))
            db.execute('DELETE FROM sources WHERE sid=?', (sid,))
            for digest in digests:
                if not db.execute('SELECT 1 FROM slots WHERE digest=? LIMIT 1', (digest,)).fetchone():
                    self._blob(digest).unlink(missing_ok=True)

    def _expire(self, db):
        now = time.time()
        db.execute('DELETE FROM early_retain WHERE expires<=?', (now,))
        rows = db.execute('SELECT sid FROM sources WHERE kept=0 AND expires<=?', (now,)).fetchall()
        self._delete(db, (row[0] for row in rows))

    def prune(self):
        if not self.root.exists():
            return
        with self._tx() as db:
            self._expire(db)
            # A crash after rename but before commit can leave only these owned files.
            for path in self.root.iterdir():
                if path.name == 'incoming.part' or (path.suffix == '.blob' and _DIGEST.fullmatch(path.stem)
                        and not db.execute('SELECT 1 FROM slots WHERE digest=? LIMIT 1', (path.stem,)).fetchone()):
                    path.unlink(missing_ok=True)

    def _store(self, db, raw, verdict, kind):
        state, reason, mime, animated = verdict
        if state != 'ready':
            return kind, state, reason, None, '', 0
        if animated and kind == 'image':
            kind = 'animation'
        digest = hashlib.sha256(raw).hexdigest()
        path = self._blob(digest)
        if not path.exists():
            tmp = self.root / 'incoming.part'
            tmp.unlink(missing_ok=True)
            used = sum(p.lstat().st_size for p in self.root.iterdir()
                       if p.name not in ('index.sqlite3', 'index.sqlite3-journal'))
            if INDEX_RESERVE + used + len(raw) > MAX_BYTES:
                return kind, 'over_limit', 'quota', None, '', 0
            try:
                with tmp.open('xb') as out:
                    out.write(raw)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        return kind, 'ready', '', digest, mime, len(raw)

    def capture_record(self, record):
        sid, group, source = record.get('msg_id'), record.get('group_id'), record.get('source')
        items = record.get('source_media') or []
        blocks = record.get('source_blocks') or []
        if (not _sources([sid]) or not isinstance(group, str) or not group or source not in
                ('onebot', 'qqbot', 'dingtalk', 'wechat') or not isinstance(items, (list, tuple)) or not (items or blocks)):
            return []
        if source != 'qqbot' and not (sid.startswith(f'{source}:{group}:') and len(sid) > len(f'{source}:{group}:')):
            return []
        with self._tx() as db:
            self._expire(db)
            if db.execute('SELECT 1 FROM sources WHERE sid=?', (sid,)).fetchone():
                return self._list(db, [sid])
            db.execute('INSERT INTO sources(sid,expires,kept) VALUES (?,?,EXISTS(SELECT 1 FROM early_retain WHERE sid=?))',
                       (sid, time.time() + CANDIDATE_SECONDS, sid))
            db.execute('DELETE FROM early_retain WHERE sid=?', (sid,))
            if blocks:
                from noticehub.application.source_blocks import save_blocks
                save_blocks(db, sid, blocks)
            for pos, item in enumerate(items[:MAX_ITEMS + 1]):
                if not isinstance(item, Mapping) or item.get('kind') not in _KINDS:
                    continue
                raw, verdict = (b'', ('over_limit', 'item_limit', '', False)) if pos == MAX_ITEMS else _data(item)
                fields = self._store(db, raw, verdict or _validate(raw), item['kind'])
                # A fresh slot incarnation prevents an old download completing after delete + re-admission.
                mid = os.urandom(32).hex()
                db.execute('INSERT INTO slots VALUES (?,?,?,?,?,?,?,?,?)', (sid, pos, mid, *fields))
            return self._list(db, [sid])

    def complete_missing(self, source_id, media_id, data):
        if not _sources([source_id]) or not isinstance(data, bytes) or not self.root.exists():
            return False
        with self._tx() as db:
            self._expire(db)
            row = db.execute("SELECT kind FROM slots WHERE sid=? AND id=? AND state='missing' AND reason='no_bytes'", (source_id, media_id)).fetchone()
            if not row:
                return False
            fields = self._store(db, data, _validate(data), row['kind'])
            db.execute('UPDATE slots SET kind=?,state=?,reason=?,digest=?,mime=?,size=? WHERE sid=? AND id=?', (*fields, source_id, media_id))
            return fields[1] == 'ready'

    def mark_over_limit(self, source_id, media_id):
        if not _sources([source_id]) or not self.root.exists():
            return False
        with self._tx() as db:
            self._expire(db)
            changed = db.execute("UPDATE slots SET state='over_limit',reason='byte_limit' WHERE sid=? AND id=? AND state='missing' AND reason='no_bytes'", (source_id, media_id))
            return bool(changed.rowcount)

    def _list(self, db, ids):
        result = []
        for sid in ids:
            for row in db.execute('SELECT sid AS source_id,pos AS "order",id,kind,state,reason,mime,size,digest FROM slots WHERE sid=? ORDER BY pos', (sid,)):
                entry = dict(row)
                digest = entry.pop('digest')
                if digest and not self._blob(digest).is_file():
                    entry.update(state='missing', reason='file_missing', mime='', size=0)
                result.append(entry)
        return result

    def list_for_sources(self, source_ids):
        ids = _sources(source_ids)
        if not ids or not self.root.exists():
            return []
        with self._tx() as db:
            self._expire(db)
            return self._list(db, ids)

    def list_blocks_for_sources(self, source_ids):
        from noticehub.application.source_blocks import list_blocks
        ids = _sources(source_ids)
        if not ids or not self.root.exists():
            return []
        with self._tx() as db:
            self._expire(db)
            return list_blocks(db, ids, self._list(db, ids))

    def read_for_sources(self, source_ids, media_id):
        ids = _sources(source_ids)
        if not ids or not isinstance(media_id, str) or not _DIGEST.fullmatch(media_id) or not self.root.exists():
            return None
        with self._tx() as db:
            self._expire(db)
            row = db.execute("SELECT sid,digest,mime,size FROM slots WHERE id=? AND state='ready'", (media_id,)).fetchone()
            if not row or row['sid'] not in ids or not (0 < row['size'] <= MAX_IMAGE_BYTES):
                return None
            try:
                with self._blob(row['digest']).open('rb') as stream:
                    raw = stream.read(row['size'] + 1)
            except FileNotFoundError:
                return None
            if len(raw) != row['size'] or hashlib.sha256(raw).hexdigest() != row['digest']:
                db.execute("UPDATE slots SET state='missing',reason='invalid' WHERE digest=?", (row['digest'],))
                return None
            return row['mime'], raw

    def retain(self, source_ids):
        ids = _sources(source_ids)
        if ids:
            with self._tx() as db:
                self._expire(db)
                for sid in ids:
                    updated = db.execute('UPDATE sources SET kept=1 WHERE sid=?', (sid,))
                    if not updated.rowcount:
                        db.execute('INSERT OR REPLACE INTO early_retain VALUES (?,?)', (sid, time.time() + CANDIDATE_SECONDS))

    def release_if_unreferenced(self, source_ids):
        """Caller supplies only sources no longer linked by any task, under its write lock."""
        ids = _sources(source_ids)
        if ids and self.root.exists():
            with self._tx() as db:
                self._delete(db, ids)
