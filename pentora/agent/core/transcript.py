"""本地合成历史。独占锁跨越整个打开周期，每条最终记录原子提交。"""

import fcntl
import hashlib
import json
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .models import CoreError, SessionScope, TurnRecord


@dataclass(slots=True)
class _Lease:
    scope: SessionScope
    path: Path
    fd: int
    records: tuple[TurnRecord, ...] = ()
    blocked: bool = False


def _unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError
    return obj


def _encode(scope, records):
    data = dict(format_version=1, scope=scope.model_dump(), revision=len(records),
                records=[r.model_dump(mode="json") for r in records])
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def _private(info, mode):
    if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode
            or (mode == 0o700 and not stat.S_ISDIR(info.st_mode))
            or (mode == 0o600 and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
        raise CoreError("unsafe_path")


def _sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _validate(scope, records):
    seen = set()
    successful = set()
    for i, row in enumerate(records, 1):
        if (row.source != scope.source or row.sequence != i or row.request_id in seen or row.template_version != scope.template_version
                or (scope.role != "main" and row.turn_id is not None)
                or (row.outcome == "history_full" and i != len(records))
                or tuple(sorted(set(row.omitted_sequences))) != row.omitted_sequences
                or not set(row.omitted_sequences) <= successful):
            raise CoreError("invalid_history")
        seen.add(row.request_id)
        if row.outcome == "success":
            successful.add(i)


@dataclass(frozen=True, slots=True)
class TranscriptStore:
    root: Path
    max_snapshot_bytes: int = 4 * 1024 * 1024
    max_records: int = 128

    def __post_init__(self):
        root = Path(self.root).absolute()
        if (root.resolve() != root or root.is_relative_to(Path(__file__).resolve().parents[3])
                or any(type(n) is not int or n <= 0 for n in (self.max_snapshot_bytes, self.max_records))):
            raise CoreError("invalid_store")
        object.__setattr__(self, "root", root)

    def create(self, scope):
        return self._open(scope, False)

    def restore(self, scope):
        return self._open(scope, True)

    def _open(self, scope, restore):
        if scope.source not in ("mock", "openai"):
            raise CoreError("history_unavailable")
        fd = None
        try:
            self.root.mkdir(mode=0o700, exist_ok=True)
            _private(self.root.lstat(), 0o700)
            if self.root.resolve() != self.root:
                raise CoreError("unsafe_path")
            key = hashlib.sha256(scope.model_dump_json().encode()).hexdigest()
            path = self.root / (key + ".json")
            fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            _private(os.fstat(fd), 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CoreError("busy") from None
            lease = _Lease(scope, path, fd)
            if restore:
                data = self._read(path)
                raw = json.loads(data, object_pairs_hook=_unique)
                if type(raw["records"]) is not list or len(raw["records"]) > self.max_records:
                    raise CoreError("invalid_history")
                rows = tuple(TurnRecord.model_validate_json(json.dumps(r)) for r in raw["records"])
                _validate(scope, rows)
                # 只接受本版本的规范编码，同时检查归属、版本和所有字段类型。
                if _encode(scope, rows) != data:
                    raise CoreError("invalid_history")
                try:
                    _sync_dir(self.root)
                except OSError:
                    raise CoreError("commit_unknown") from None
                lease.records = rows
                lease.blocked = self.full(rows, len(data))
            else:
                if os.path.lexists(path):
                    raise CoreError("already_exists")
                data = _encode(scope, ())
                if len(data) > self.max_snapshot_bytes:
                    raise CoreError("history_full")
                self._write(path, data)
                lease.blocked = self.full((), len(data))
            fd = None
            return lease
        except CoreError:
            raise
        except FileNotFoundError:
            raise CoreError("history_unavailable") from None
        except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
            raise CoreError("invalid_history") from None
        finally:
            if fd is not None:
                os.close(fd)

    def _read(self, path):
        _private(path.lstat(), 0o600)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as file:
            _private(os.fstat(file.fileno()), 0o600)
            data = file.read(self.max_snapshot_bytes + 1)
        if len(data) > self.max_snapshot_bytes:
            raise CoreError("invalid_history")
        return data

    def _write(self, path, data):
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as out:
                temp = Path(out.name)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, path)
            _sync_dir(self.root)
        except OSError:
            # 替换可能已成功。只有重新同步目录并核对完整候选后才确认。
            try:
                if self._read(path) == data:
                    _sync_dir(self.root)
                    return
            except (OSError, CoreError):
                raise CoreError("commit_unknown") from None
            raise CoreError("write_failed") from None
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def full(self, rows, size):
        return (len(rows) >= self.max_records or size >= self.max_snapshot_bytes
                or bool(rows and rows[-1].outcome == "history_full"))

    def fits(self, lease, row):
        return not lease.blocked and len(_encode(lease.scope, lease.records + (row,))) <= self.max_snapshot_bytes

    def append_turn(self, lease, expected, row):
        if lease.fd < 0 or len(lease.records) != expected:
            raise CoreError("revision_conflict")
        rows = lease.records + (row,)
        _validate(lease.scope, rows)
        data = _encode(lease.scope, rows)
        if lease.blocked or len(data) > self.max_snapshot_bytes:
            raise CoreError("history_full")
        try:
            if self._read(lease.path) != _encode(lease.scope, lease.records):
                raise CoreError("revision_conflict")
            self._write(lease.path, data)
        except OSError:
            raise CoreError("storage_error") from None
        lease.records = rows
        lease.blocked = self.full(rows, len(data))
        return len(rows)

    def release(self, lease):
        if lease.fd >= 0:
            os.close(lease.fd)
            lease.fd = -1
