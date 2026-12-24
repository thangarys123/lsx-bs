# SPDX-License-Identifier: GPL-2.0-only
"""A backup datastore: a directory with deduplicated chunks and snapshots that refer to them.

    .lsxbs-datastore                     marks the directory, holds the datastore's id
    .chunks/<4 hex>/<64 hex>             chunks (container format of lbtp.protocol), named by SHA-256
    .lock                                shared: chunks are being looked up; exclusive: garbage collection deletes
    .sessions/<id>                       one file per backup being written (locked by its writer, holds its start)
    .gc.json                             result of the last garbage collection
    vm/<id>/ or ct/<id>/                 a backup group: all backups of one VM or container
        owner.json                       the access token (or user) the group belongs to, and its notes
        <YYYYMMDDTHHMMSSZ>/              one snapshot
            manifest.json                what the snapshot consists of; never changed after the backup
            state.json                   notes, protection, result of the last verification
            <name>.lidx                  index of a disk or archive: end offset + SHA-256 of every chunk
            <name>.blob                  small files (VM definition, UEFI variables, ...)

A snapshot is written into <time>.partial and renamed when it is complete, so an interrupted backup never shows up
as a snapshot. Chunks are never changed; a chunk is written to a temporary file and renamed.
"""
from __future__ import annotations

import binascii
import json
import os
import re
import secrets
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from ..common import log
from ..common.locks import FileLock
from ..lbtp import protocol as lbtp
from ..lbtp.protocol import LbtpError

LOG = log.get("lsxbs.store")

MARKER = ".lsxbs-datastore"
TYPES = ("vm", "ct")
RE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RE_CHUNK = re.compile(r"^[0-9a-f]{64}$")
INDEX_MAGIC = b"LBI1"
MAX_BLOB = 4 * 1024 * 1024
GC_GRACE = 600                     # seconds kept in reserve for clock corrections


def time_to_epoch(t: str) -> float:
    return datetime.strptime(t, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()


def epoch_to_time(e: float) -> str:
    return datetime.fromtimestamp(e, timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def check_ref(btype: str, bid: str, when: Optional[str] = None) -> None:
    if btype not in TYPES or not isinstance(bid, str) or not RE_ID.match(bid):
        raise LbtpError("invalid", "invalid backup type or id")
    if when is not None and (not isinstance(when, str) or not lbtp.RE_SNAPSHOT_TIME.match(when)):
        raise LbtpError("invalid", "invalid backup time")


class Datastore:
    def __init__(self, name: str, path: str):
        self.name = name
        self.path = Path(path)
        self.chunks = self.path / ".chunks"
        self.lock_file = self.path / ".lock"
        self.sessions = self.path / ".sessions"
        self._dirs: set = set()

    # -- life cycle
    @classmethod
    def create(cls, name: str, path: str) -> "Datastore":
        ds = cls(name, path)
        ds.path.mkdir(parents=True, exist_ok=True)
        if ds.is_present():
            return ds                                       # an existing datastore is taken over with its backups
        left = [p.name for p in ds.path.iterdir() if p.name != "lost+found"]
        if left:
            raise LbtpError("conflict", f"{path} is not empty and is not an LSX-BS datastore")
        for d in (ds.chunks, ds.sessions, ds.path / "vm", ds.path / "ct"):
            d.mkdir(exist_ok=True)
        _write(ds.path / MARKER, json.dumps({"format": 1, "id": secrets.token_hex(16), "created": time.time()}).encode())
        return ds

    def is_present(self) -> bool:
        return (self.path / MARKER).is_file()

    def require(self) -> None:
        # a disk that is not mounted leaves an empty directory: never write a backup into it
        if not self.is_present():
            raise LbtpError("conflict", f"datastore {self.name} is not available (is its disk mounted?)")

    def usage(self) -> dict:
        out = {"available": self.is_present(), "capacity": 0, "used": 0, "free": 0}
        if out["available"]:
            try:
                du = shutil.disk_usage(self.path)
                out.update(capacity=du.total, used=du.used, free=du.free)
            except OSError:
                out["available"] = False
        return out

    # -- chunks
    def chunk_path(self, dig: bytes) -> Path:
        h = dig.hex()
        return self.chunks / h[:4] / h

    def touch(self, digests: List[bytes]) -> List[bool]:
        """Which chunks are present. Present ones get the current time, so that garbage collection keeps them."""
        out = []
        with FileLock(self.lock_file, shared=True):
            for d in digests:
                try:
                    os.utime(self.chunk_path(d))
                    out.append(True)
                except OSError:
                    out.append(False)
        return out

    def put_chunk(self, dig: bytes, blob, checked: bool = False) -> bool:
        """Store a chunk container. Its content must have the given SHA-256. False: it was already there."""
        if not checked:
            lbtp.unpack_checked(blob, dig)
        if self.touch([dig])[0]:
            return False
        p = self.chunk_path(dig)
        if p.parent.name not in self._dirs:
            p.parent.mkdir(parents=True, exist_ok=True)
            self._dirs.add(p.parent.name)
        tmp = p.parent / f".{p.name[:16]}.{secrets.token_hex(6)}.tmp"
        try:
            try:
                fh = open(tmp, "wb")
            except FileNotFoundError:                       # garbage collection removed the empty directory
                p.parent.mkdir(parents=True, exist_ok=True)
                fh = open(tmp, "wb")
            with fh:
                fh.write(blob)
            with FileLock(self.lock_file, shared=True):
                os.replace(tmp, p)
        except OSError as e:
            try:
                tmp.unlink()
            except OSError:
                pass
            if p.exists():
                return False
            raise LbtpError("internal", f"cannot write to datastore {self.name}: {e.strerror or e}")
        return True

    def read_chunk(self, dig: bytes) -> bytes:
        try:
            return self.chunk_path(dig).read_bytes()
        except FileNotFoundError:
            raise LbtpError("corrupt", f"chunk {dig.hex()[:16]} is missing in datastore {self.name}")
        except OSError as e:
            raise LbtpError("internal", f"cannot read from datastore {self.name}: {e.strerror or e}")

    # -- groups and snapshots
    def group_dir(self, btype: str, bid: str) -> Path:
        check_ref(btype, bid)
        return self.path / btype / bid

    def snapshot_dir(self, btype: str, bid: str, when: str) -> Path:
        check_ref(btype, bid, when)
        return self.path / btype / bid / when

    def group_info(self, btype: str, bid: str) -> dict:
        return _read_json(self.group_dir(btype, bid) / "owner.json")

    def set_group_info(self, btype: str, bid: str, **changes) -> dict:
        d = self.group_dir(btype, bid)
        if not d.is_dir():
            raise LbtpError("not_found", "no such backup group")
        info = {**_read_json(d / "owner.json"), **changes}
        _write(d / "owner.json", json.dumps(info).encode())
        return info

    def groups(self) -> List[Tuple[str, str]]:
        out = []
        for t in TYPES:
            try:
                out += [(t, e.name) for e in os.scandir(self.path / t) if e.is_dir() and RE_ID.match(e.name)]
            except OSError:
                pass
        return sorted(out)

    def times(self, btype: str, bid: str) -> List[str]:
        """Complete snapshots of a group, oldest first."""
        try:
            return sorted(e.name for e in os.scandir(self.group_dir(btype, bid))
                          if lbtp.RE_SNAPSHOT_TIME.match(e.name) and e.is_dir())
        except OSError:
            return []

    def snapshot(self, btype: str, bid: str, when: str) -> dict:
        d = self.snapshot_dir(btype, bid, when)
        m = _read_json(d / "manifest.json")
        if not m:
            raise LbtpError("not_found", f"backup {btype}/{bid}/{when} does not exist")
        st = _read_json(d / "state.json")
        return {**m, "type": btype, "id": bid, "time": when, "epoch": time_to_epoch(when),
                "notes": st.get("notes", ""), "protected": bool(st.get("protected")), "verify": st.get("verify")}

    def snapshots(self, btype: str, bid: str) -> List[dict]:
        out = []
        for t in self.times(btype, bid):
            try:
                out.append(self.snapshot(btype, bid, t))
            except LbtpError as e:
                LOG.warning("%s: %s", self.name, e.message)
        return out

    def set_state(self, btype: str, bid: str, when: str, **changes) -> dict:
        d = self.snapshot_dir(btype, bid, when)
        if not (d / "manifest.json").is_file():
            raise LbtpError("not_found", "no such backup")
        st = {**_read_json(d / "state.json"), **changes}
        _write(d / "state.json", json.dumps(st).encode())
        return self.snapshot(btype, bid, when)

    def delete_snapshot(self, btype: str, bid: str, when: str, force: bool = False) -> None:
        snap = self.snapshot(btype, bid, when)
        if snap["protected"] and not force:
            raise LbtpError("conflict", f"backup {when} is protected; remove the protection first")
        if any(s.get("kind") == "read" and (s.get("type"), s.get("backup_id"), s.get("time")) == (btype, bid, when)
               for s in self.active_sessions()):
            raise LbtpError("conflict", f"backup {when} is being restored or copied right now")
        d = self.snapshot_dir(btype, bid, when)
        trash = d.with_name(f"{when}.deleted")
        shutil.rmtree(trash, ignore_errors=True)
        os.rename(d, trash)                                 # gone at once, also when the removal is interrupted
        shutil.rmtree(trash, ignore_errors=True)
        LOG.info("%s: backup %s/%s/%s deleted", self.name, btype, bid, when)

    def delete_group(self, btype: str, bid: str) -> int:
        times = self.times(btype, bid)
        for t in times:
            if self.snapshot(btype, bid, t)["protected"]:
                raise LbtpError("conflict", f"backup {t} of the group is protected; remove the protection first")
        with self.group_lock(btype, bid):
            for t in times:
                self.delete_snapshot(btype, bid, t)
            shutil.rmtree(self.group_dir(btype, bid), ignore_errors=True)
        return len(times)

    def group_lock(self, btype: str, bid: str) -> "_GroupLock":
        return _GroupLock(self, btype, bid)

    # -- indexes and blobs
    def index_files(self, btype: str, bid: str, when: str) -> List[Path]:
        return sorted(self.snapshot_dir(btype, bid, when).glob("*.lidx"))

    @staticmethod
    def read_index(path: Path) -> List[Tuple[int, bytes]]:
        data = path.read_bytes()
        if data[:4] != INDEX_MAGIC or (len(data) - 8) % lbtp.ENTRY.size or \
                int.from_bytes(data[4:8], "big") != binascii.crc32(data[8:]):
            raise LbtpError("corrupt", f"index {path.name} is damaged")
        return list(lbtp.ENTRY.iter_unpack(data[8:]))

    def snapshot_file(self, btype: str, bid: str, when: str, name: str, ext: str) -> Path:
        if not lbtp.RE_FILE.match(name):
            raise LbtpError("invalid", "invalid file name")
        p = self.snapshot_dir(btype, bid, when) / (name + ext)
        if not p.is_file():
            raise LbtpError("not_found", f"the backup has no file {name}")
        return p

    # -- sessions
    def begin(self, btype: str, bid: str, when: str, meta: dict, owner: str) -> "Session":
        return Session(self, btype, bid, when, meta, owner)

    def register(self, kind: str, btype: str, bid: str, when: str, name: str, owner: str) -> "_Registration":
        return _Registration(self, kind, btype, bid, when, name, owner)

    def active_sessions(self) -> List[dict]:
        """Backups being written (kind write) or read now. Files of processes that no longer exist are removed."""
        out = []
        try:
            files = list(self.sessions.iterdir())
        except OSError:
            return out
        for f in files:
            lk = FileLock(f)
            try:
                free = lk.try_acquire()
            except OSError:
                continue
            if free:
                lk.release()
                if time.time() - f.stat().st_mtime > 30:    # not one that is being created right now
                    f.unlink(missing_ok=True)
                continue
            info = _read_json(f)
            out.append({"id": f.name, "started": f.stat().st_mtime, "kind": "write", **info})
        return out

    # -- status
    def gc_status(self) -> dict:
        return _read_json(self.path / ".gc.json")

    def counts(self) -> dict:
        groups = self.groups()
        n, last = 0, ""
        for g in groups:
            t = self.times(*g)
            n += len(t)
            if t:
                last = max(last, t[-1])
        return {"groups": len(groups), "snapshots": n, "last_backup": time_to_epoch(last) if last else None}


class _GroupLock:
    """One writer per group (backup, sync, deletion of the group)."""

    def __init__(self, ds: Datastore, btype: str, bid: str):
        locks = ds.path / ".locks"
        locks.mkdir(exist_ok=True)
        check_ref(btype, bid)
        self.lock = FileLock(locks / f"{btype}-{bid}")

    def __enter__(self):
        if not self.lock.try_acquire():
            raise LbtpError("conflict", "another backup of this machine is being written right now")
        return self

    def __exit__(self, *exc):
        self.lock.release()
        return False


class _Registration:
    """A file in .sessions, locked as long as the backup is being written or read."""

    def __init__(self, ds: Datastore, kind: str, btype: str, bid: str, when: str, name: str, owner: str):
        ds.sessions.mkdir(exist_ok=True)
        for _ in range(5):
            self.path = ds.sessions / secrets.token_hex(8)
            self.lock = FileLock(self.path)
            if self.lock.try_acquire():
                break
        else:
            raise LbtpError("internal", "cannot create a session")
        self.started = time.time()
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"started": self.started, "kind": kind, "type": btype, "backup_id": bid, "time": when,
                       "name": name[:200], "owner": owner}, fh)

    def close(self) -> None:
        self.lock.release()
        try:
            os.unlink(self.path)
        except OSError:
            pass


class Session:
    """A snapshot being written. Every chunk an index refers to must have been looked up or stored in this session:
    that gives it a time after the session's start, and garbage collection never removes such chunks."""

    def __init__(self, ds: Datastore, btype: str, bid: str, when: str, meta: dict, owner: str):
        ds.require()
        self.ds, self.btype, self.bid, self.when, self.owner = ds, btype, bid, when, owner
        self.final = ds.snapshot_dir(btype, bid, when)
        if self.final.exists():
            raise LbtpError("conflict", f"a backup of {when} already exists")
        last = ds.times(btype, bid)
        if last and last[-1] > when and not meta.get("sync"):
            raise LbtpError("conflict", "a newer backup exists; check the clock of the host")
        self.known: set = set()
        self._lock = threading.Lock()
        self.files: List[dict] = []
        self.open: Dict[int, dict] = {}
        self._no = 0
        self.closed = False
        self.group = ds.group_lock(btype, bid)
        self.group.__enter__()
        self.reg: Optional[_Registration] = None
        try:
            self.reg = ds.register("write", btype, bid, when, str(meta.get("name", "")), owner)
            new = not self.final.parent.is_dir()
            self.final.parent.mkdir(parents=True, exist_ok=True)
            if new or not (self.final.parent / "owner.json").is_file():
                _write(self.final.parent / "owner.json", json.dumps({"owner": owner, "notes": ""}).encode())
            self.dir = self.final.with_name(when + ".partial")
            shutil.rmtree(self.dir, ignore_errors=True)
            self.dir.mkdir()
        except BaseException:
            self._release()
            raise
        self.meta = meta

    def _release(self) -> None:
        self.closed = True
        if self.reg is not None:
            self.reg.close()
        self.group.__exit__()

    def have(self, digests: List[bytes]) -> List[bool]:
        res = self.ds.touch(digests)
        with self._lock:
            self.known.update(d for d, ok in zip(digests, res) if ok)
        return res

    def put_chunk(self, dig: bytes, blob) -> bool:
        new = self.ds.put_chunk(dig, blob)
        with self._lock:
            self.known.add(dig)
        return new

    def _check_name(self, name) -> str:
        if not isinstance(name, str) or not lbtp.RE_FILE.match(name):
            raise LbtpError("invalid", "invalid file name")
        if any(f["name"] == name for f in self.files) or any(f["name"] == name for f in self.open.values()):
            raise LbtpError("conflict", f"file {name} was already sent")
        return name

    def index_open(self, name: str, kind: str, size: int) -> int:
        if kind not in ("disk", "archive") or not isinstance(size, int) or size < 0:
            raise LbtpError("invalid", "invalid index")
        self._no += 1
        self.open[self._no] = {"name": self._check_name(name), "kind": kind, "size": size, "entries": bytearray(),
                               "end": 0, "count": 0}
        return self._no

    def index_append(self, no: int, page) -> None:
        f = self.open.get(no)
        if f is None or len(page) % lbtp.ENTRY.size:
            raise LbtpError("invalid", "invalid index data")
        end = f["end"]
        for e, d in lbtp.ENTRY.iter_unpack(bytes(page)):
            if not end < e <= end + lbtp.CHUNK_SIZE:
                raise LbtpError("invalid", "invalid offset in the index")
            if d not in self.known:
                raise LbtpError("invalid", f"the index refers to chunk {d.hex()[:16]}, which was not sent")
            end = e
        f["end"] = end
        f["count"] += len(page) // lbtp.ENTRY.size
        f["entries"] += page

    def index_close(self, no: int, count: int) -> dict:
        f = self.open.get(no)
        if f is None or f["count"] != count or f["end"] != f["size"]:
            raise LbtpError("invalid", "the index is incomplete")
        body = bytes(f["entries"])
        _write(self.dir / f"{f['name']}.lidx", INDEX_MAGIC + binascii.crc32(body).to_bytes(4, "big") + body)
        info = {"name": f["name"], "kind": f["kind"], "size": f["size"], "chunks": count, "sha256": lbtp.digest(body).hex()}
        self.files.append(info)
        del self.open[no]
        return info

    def blob(self, name: str, container) -> dict:
        name = self._check_name(name)
        data = lbtp.unpack(container, MAX_BLOB)
        _write(self.dir / f"{name}.blob", bytes(container))
        info = {"name": name, "kind": "blob", "size": len(data), "sha256": lbtp.digest(data).hex()}
        self.files.append(info)
        return info

    def finish(self, stats: Optional[dict] = None) -> dict:
        if self.open or not self.files:
            raise LbtpError("invalid", "the backup is incomplete")
        st = {k: v for k, v in (stats or {}).items() if isinstance(v, (int, float))}
        manifest = {"format": 1, "meta": self.meta, "owner": self.owner, "files": self.files, "stats": st,
                    "size": sum(f["size"] for f in self.files if f["kind"] != "blob"), "finished": time.time()}
        if hasattr(os, "sync"):
            os.sync()                                      # the chunks first, then the manifest that needs them
        _write(self.dir / "manifest.json", json.dumps(manifest).encode())
        notes = str(self.meta.get("notes", ""))[:1000]
        if notes or self.meta.get("protected"):
            _write(self.dir / "state.json", json.dumps({"notes": notes, "protected": bool(self.meta.get("protected"))}).encode())
        os.rename(self.dir, self.final)
        self._release()
        LOG.info("%s: backup %s/%s/%s complete (%s bytes)", self.ds.name, self.btype, self.bid, self.when, manifest["size"])
        return self.ds.snapshot(self.btype, self.bid, self.when)

    def abort(self) -> None:
        if self.closed:
            return
        shutil.rmtree(self.dir, ignore_errors=True)
        if not self.ds.times(self.btype, self.bid):         # the group was created by this backup
            shutil.rmtree(self.final.parent, ignore_errors=True)
        self._release()


# --------------------------------------------------------------------------- retention
KEEP = ("last", "hourly", "daily", "weekly", "monthly", "yearly")
_PERIOD = {"hourly": "%Y-%m-%d %H", "daily": "%Y-%m-%d", "weekly": "%G-%V", "monthly": "%Y-%m", "yearly": "%Y"}


def prune_plan(snaps: List[dict], keep: dict) -> List[dict]:
    """Which snapshots to keep, newest first: [{time, keep, reason}]. Like Proxmox: every rule keeps the newest
    snapshot of each of its last N periods that no earlier rule already covers. Local time of the server."""
    order = sorted(snaps, key=lambda s: s["time"], reverse=True)
    reason: Dict[str, str] = {}
    n = int(keep.get("last") or 0)
    for s in order[:n]:
        reason[s["time"]] = "last"
    for rule, fmt in _PERIOD.items():
        n = int(keep.get(rule) or 0)
        if n <= 0:
            continue
        label = {s["time"]: datetime.fromtimestamp(time_to_epoch(s["time"])).strftime(fmt) for s in order}
        covered = {label[t] for t in reason}
        seen: set = set()
        for s in order:
            t = s["time"]
            if t in reason or label[t] in covered:
                continue
            if label[t] in seen:
                continue
            if len(seen) >= n:
                break
            seen.add(label[t])
            reason[t] = rule
    active = any(int(keep.get(k) or 0) > 0 for k in KEEP)
    out = []
    for s in order:
        r = reason.get(s["time"])
        if s.get("protected"):
            r = "protected"
        elif not active:
            r = "no rule set"                                # without any rule nothing is removed
        out.append({"time": s["time"], "keep": bool(r), "reason": r or ""})
    return out


def prune_group(ds: Datastore, btype: str, bid: str, keep: dict, dry_run: bool = False) -> List[dict]:
    snaps = ds.snapshots(btype, bid)
    plan = prune_plan(snaps, keep)
    if not dry_run:
        for p in plan:
            if not p["keep"]:
                try:
                    ds.delete_snapshot(btype, bid, p["time"])
                except LbtpError as e:                       # being restored right now: the next run removes it
                    p.update(keep=True, reason=e.message)
    return plan


# --------------------------------------------------------------------------- garbage collection
def collect_garbage(ds: Datastore, progress: Callable[[int, str], None] = lambda p, m: None,
                    grace: float = GC_GRACE) -> dict:
    """Remove chunks no snapshot refers to: mark (touch every referenced chunk), then sweep the older ones."""
    ds.require()
    lk = FileLock(ds.path / ".gc-running")
    if not lk.try_acquire():
        raise LbtpError("conflict", f"garbage collection of {ds.name} is already running")
    try:
        started = time.time()
        # sessions first, then the list of snapshots: a backup that finishes in between is in both
        cutoff = min([started] + [s["started"] for s in ds.active_sessions() if s["kind"] == "write"]) - grace
        indexes = []
        for g in ds.groups():
            for e in list(os.scandir(ds.group_dir(*g))):
                if e.is_dir() and e.name.endswith((".partial", ".deleted")) and \
                        time.time() - e.stat().st_mtime > 86400 and not _group_busy(ds, *g):
                    shutil.rmtree(e.path, ignore_errors=True)
            for t in ds.times(*g):
                indexes += ds.index_files(*g, t)
        marked: set = set()
        missing: set = set()
        logical = 0
        for i, p in enumerate(indexes):
            progress(int(50 * i / max(1, len(indexes))), f"Marking the chunks of backup {i + 1} of {len(indexes)}")
            try:
                entries = ds.read_index(p)
            except FileNotFoundError:                       # pruned meanwhile
                continue
            logical += entries[-1][0] if entries else 0
            todo = [d for d in {d for _, d in entries} if d not in marked]
            for k in range(0, len(todo), 256):
                part = todo[k:k + 256]
                for d, ok in zip(part, ds.touch(part)):
                    (marked if ok else missing).add(d)
        # A damaged index stops here (read_index raises): without it the referenced chunks are not known.
        st = {"started": started, "chunks": 0, "bytes": 0, "removed": 0, "removed_bytes": 0, "pending": 0,
              "pending_bytes": 0, "missing": len(missing), "logical_bytes": logical, "bad": 0}
        dirs = sorted(e.name for e in os.scandir(ds.chunks) if e.is_dir())
        for i, name in enumerate(dirs):
            if i % 256 == 0:
                progress(50 + int(50 * i / max(1, len(dirs))), "Removing unused chunks")
            d = ds.chunks / name
            # exclusive only for one small directory: a backup that asks for these chunks waits a moment
            with FileLock(ds.lock_file):
                for e in list(os.scandir(d)):
                    try:
                        s = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if RE_CHUNK.match(e.name) and bytes.fromhex(e.name) in marked:
                        st["chunks"] += 1
                        st["bytes"] += s.st_size
                    elif s.st_mtime < cutoff:
                        os.unlink(e.path)
                        st["removed"] += 1
                        st["removed_bytes"] += s.st_size
                    elif e.name.endswith(".bad"):
                        st["bad"] += 1
                    else:
                        st["pending"] += 1
                        st["pending_bytes"] += s.st_size
        st["finished"] = time.time()
        st["dedup"] = round(logical / st["bytes"], 2) if st["bytes"] else None
        _write(ds.path / ".gc.json", json.dumps(st).encode())
        LOG.info("%s: garbage collection removed %s chunks (%s bytes)", ds.name, st["removed"], st["removed_bytes"])
        return st
    finally:
        lk.release()


def _group_busy(ds: Datastore, btype: str, bid: str) -> bool:
    try:
        with ds.group_lock(btype, bid):
            return False
    except LbtpError:
        return True


# --------------------------------------------------------------------------- verification
def verify(ds: Datastore, snaps: List[Tuple[str, str, str]], progress: Callable[[int, str], None] = lambda p, m: None,
           cancelled: Callable[[], bool] = lambda: False) -> dict:
    """Read every chunk and compare it with its SHA-256. A damaged chunk is set aside as <name>.bad, so that the
    next backup of the same data stores it again."""
    ds.require()
    good: set = set()
    bad: set = set()
    res = {"checked": 0, "ok": 0, "failed": [], "chunks": 0, "bytes": 0}
    for i, (t, b, when) in enumerate(snaps):
        errors: List[str] = []
        base = 100 * i / max(1, len(snaps))
        try:
            m = ds.snapshot(t, b, when)
        except LbtpError:
            continue                                        # pruned meanwhile
        for f in m["files"]:
            try:
                if f["kind"] == "blob":
                    data = lbtp.unpack(ds.snapshot_file(t, b, when, f["name"], ".blob").read_bytes(), MAX_BLOB)
                    if lbtp.digest(data).hex() != f["sha256"]:
                        raise LbtpError("corrupt", "content does not match the manifest")
                    continue
                entries = ds.read_index(ds.snapshot_file(t, b, when, f["name"], ".lidx"))
                if lbtp.digest(b"".join(lbtp.ENTRY.pack(*e) for e in entries)).hex() != f["sha256"]:
                    raise LbtpError("corrupt", "the index does not match the manifest")
            except (LbtpError, OSError) as e:
                errors.append(f"{f['name']}: {e}")
                continue
            damaged = 0
            for k, (_end, d) in enumerate(entries):
                if cancelled():
                    raise LbtpError("cancelled", "cancelled")
                if k % 64 == 0:
                    progress(int(base + 100 / max(1, len(snaps)) * k / max(1, len(entries))),
                             f"Verifying {m['meta'].get('name') or b} {when} ({i + 1} of {len(snaps)}): {f['name']}")
                if d in good:
                    continue
                if d in bad:
                    damaged += 1
                    continue
                try:
                    blob = ds.read_chunk(d)
                    lbtp.unpack_checked(blob, d)
                    good.add(d)
                    res["chunks"] += 1
                    res["bytes"] += len(blob)
                except LbtpError as e:
                    bad.add(d)
                    damaged += 1
                    LOG.error("%s: %s/%s/%s %s: %s", ds.name, t, b, when, f["name"], e.message)
                    if e.code == "corrupt":
                        p = ds.chunk_path(d)
                        try:
                            os.replace(p, p.with_name(p.name + ".bad"))
                        except OSError:
                            pass
            if damaged:
                errors.append(f"{f['name']}: {damaged} of {len(entries)} chunks are damaged or missing")
        res["checked"] += 1
        state = {"state": "failed" if errors else "ok", "time": time.time(), "errors": errors[:20]}
        try:
            ds.set_state(t, b, when, verify=state)
        except LbtpError:
            continue
        if errors:
            res["failed"].append({"type": t, "id": b, "time": when, "name": m["meta"].get("name", ""), "errors": errors[:20]})
        else:
            res["ok"] += 1
    return res


def verify_candidates(ds: Datastore, reverify_days: int = 30, group: Optional[Tuple[str, str]] = None) -> List[Tuple[str, str, str]]:
    """Snapshots never verified, verified with errors, or verified longer ago than reverify_days (0: all)."""
    out = []
    for g in ([group] if group else ds.groups()):
        for s in ds.snapshots(*g):
            vf = s["verify"] or {}
            if reverify_days == 0 or vf.get("state") != "ok" or time.time() - vf.get("time", 0) > reverify_days * 86400:
                out.append((*g, s["time"]))
    return out


# --------------------------------------------------------------------------- sync (pull from another LSX-BS)
def pull(ds: Datastore, client: "lbtp.Client", remote_store: str, owner: str,
         progress: Callable[[int, str], None] = lambda p, m: None, remove_vanished: bool = False,
         cancelled: Callable[[], bool] = lambda: False) -> dict:
    """Copy the snapshots this datastore does not have yet; only chunks it lacks are transferred."""
    from concurrent.futures import ThreadPoolExecutor
    ds.require()
    res = {"copied": 0, "present": 0, "removed": 0, "chunks": 0, "bytes": 0, "failed": []}
    todo = []
    remote: Dict[Tuple[str, str], set] = {}
    for g in client.call("groups", datastore=remote_store)["groups"]:
        ref = (g["type"], g["id"])
        check_ref(*ref)
        snaps = client.call("snapshots", datastore=remote_store, type=ref[0], id=ref[1])["snapshots"]
        remote[ref] = {s["time"] for s in snaps}
        have = set(ds.times(*ref))
        for s in snaps:
            check_ref(ref[0], ref[1], s["time"])
            if s["time"] in have:
                res["present"] += 1
            elif (s.get("verify") or {}).get("state") == "failed":
                res["failed"].append(f"{ref[0]}/{ref[1]}/{s['time']}: failed its verification on the remote server")
            else:
                todo.append((ref, s))
    for i, ((t, b), s) in enumerate(todo):
        if cancelled():
            raise LbtpError("cancelled", "cancelled")
        name = s["meta"].get("name") or b
        progress(int(100 * i / len(todo)), f"Copying {name} {s['time']} ({i + 1} of {len(todo)})")
        meta = {**s["meta"], "sync": True, "notes": s.get("notes", ""), "protected": False}
        sess = None
        try:
            sess = ds.begin(t, b, s["time"], meta, owner)
            m = client.call("open", datastore=remote_store, type=t, id=b, time=s["time"])
            with ThreadPoolExecutor(6, thread_name_prefix="sync") as pool:
                for f in m["files"]:
                    if f["kind"] == "blob":
                        sess.blob(f["name"], lbtp.pack(client.get_blob(f["name"])))
                        continue
                    entries = client.get_index(f["name"])
                    digs = list({d for _, d in entries})

                    def fetch(d: bytes) -> int:
                        if cancelled():
                            raise LbtpError("cancelled", "cancelled")
                        blob = client.get_chunk(d)
                        sess.put_chunk(d, blob)
                        return len(blob)
                    for k in range(0, len(digs), 512):
                        part = digs[k:k + 512]
                        for n in pool.map(fetch, [d for d, ok in zip(part, sess.have(part)) if not ok]):
                            res["chunks"] += 1
                            res["bytes"] += n
                    no = sess.index_open(f["name"], f["kind"], f["size"])
                    page = b"".join(lbtp.ENTRY.pack(*e) for e in entries)
                    sess.index_append(no, page)
                    sess.index_close(no, len(entries))
            sess.finish(m.get("stats"))
            res["copied"] += 1
        except LbtpError as e:
            if sess:
                sess.abort()
            if e.code in ("connection", "cancelled", "auth"):
                raise
            res["failed"].append(f"{t}/{b}/{s['time']}: {e.message}")
        except BaseException:
            if sess:
                sess.abort()
            raise
    if remove_vanished:
        for ref, times in remote.items():
            for t in ds.times(*ref):
                if t not in times and not ds.snapshot(*ref, t)["protected"] and ds.group_info(*ref).get("owner") == owner:
                    ds.delete_snapshot(*ref, t)
                    res["removed"] += 1
    return res


def find_snapshots(ds: Datastore, newest_only: bool = False) -> Iterator[dict]:
    for g in ds.groups():
        times = ds.times(*g)
        for t in (times[-1:] if newest_only else times):
            try:
                yield ds.snapshot(*g, t)
            except LbtpError:
                continue
