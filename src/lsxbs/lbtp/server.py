# SPDX-License-Identifier: GPL-2.0-only
"""lsxbs-lbtp: receives backups from LSX-VE hosts and serves restores (LBTP/1, see protocol.py).

A process of its own, so that hashing and compression never slow the web console down. Accounts are the access
tokens of the console's database. What a token may do on its datastore (``rights``):

    backup    write backups, list and restore its own ones
    prune     backup + delete and prune its own ones
    read      list and restore every backup (for the sync of another LSX-BS)
    admin     everything on every backup
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import hmac
import json
import signal
import socket
import ssl
import struct
import sys
import threading
import time
from typing import Dict, List, Optional

from .. import __version__
from ..common import config, db as dbm, log
from ..store import datastore as store
from . import protocol as p
from .protocol import LbtpError

LOG = log.setup("lsxbs.lbtp")

RIGHTS = ("backup", "prune", "read", "admin")
MAX_CONNECTIONS = 128
IDLE = 3600                        # a connection without any message for an hour is closed
WORKERS = 4
IN_FLIGHT = 12                     # chunks of one connection held in memory


class Service:
    def __init__(self, db: dbm.Database, cert: Optional[str] = None, key: Optional[str] = None):
        self.db = db
        self._cert = (cert, key)
        self._ctx: Optional[ssl.SSLContext] = None
        self._ctx_key = None
        self._fails: Dict[str, List[float]] = {}
        self._lock = threading.Lock()
        self.connections: set = set()
        self.stopping = False
        # transfers that were running when the service stopped
        db.execute("UPDATE tasks SET state='error', message='Interrupted by service restart', finished=? "
                   "WHERE kind LIKE 'lbtp.%' AND state IN ('queued','running')", (time.time(),))

    def ssl_context(self) -> ssl.SSLContext:
        """Read again when the console installed another certificate."""
        import os
        cert, key = self._cert
        stamp = tuple(os.stat(f).st_mtime_ns for f in (cert, key))
        if self._ctx is None or stamp != self._ctx_key:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.options |= ssl.OP_NO_COMPRESSION
            ctx.load_cert_chain(cert, key)
            self._ctx, self._ctx_key = ctx, stamp
        return self._ctx

    # -- accounts
    def blocked(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._fails.get(ip, []) if t > now - 300]
            if hits:
                self._fails[ip] = hits
            else:
                self._fails.pop(ip, None)
            return len(hits) >= 10

    def authenticate(self, hello: dict, ip: str) -> dict:
        if self.blocked(ip):
            raise LbtpError("auth", "too many failed logins from this address; try again in 5 minutes")
        name, secret = hello.get("token"), hello.get("secret")
        row = None
        if isinstance(name, str) and isinstance(secret, str) and len(name) <= 64 and len(secret) <= 200:
            row = self.db.one("SELECT * FROM tokens WHERE name=?", (name,))
        want = row["secret_hash"] if row else "0" * 64
        ok = hmac.compare_digest(hashlib.sha256(str(secret).encode()).hexdigest(), want)
        why = None
        if not row or not ok:
            why = "unknown access token or wrong secret"
        elif not row["enabled"]:
            why = "the access token is disabled"
        elif row["expires"] and row["expires"] < time.time():
            why = "the access token has expired"
        if why:
            with self._lock:
                self._fails.setdefault(ip, []).append(time.monotonic())
            self.db.audit(str(name)[:64], ip, "lbtp.login", str(name)[:64], "failure", {"reason": why})
            raise LbtpError("auth", why)
        self.db.execute("UPDATE tokens SET last_used=?, last_ip=?, last_client=? WHERE id=?",
                        (time.time(), ip, str(hello.get("client", ""))[:200], row["id"]))
        return row

    def datastore(self, name) -> store.Datastore:
        r = self.db.one("SELECT * FROM datastores WHERE name=?", (name,)) if isinstance(name, str) else None
        if not r:
            raise LbtpError("not_found", f"datastore {name} does not exist")
        if r["maintenance"]:
            raise LbtpError("conflict", f"datastore {name} is in maintenance mode")
        ds = store.Datastore(r["name"], r["path"])
        ds.require()
        return ds

    # -- server
    def serve(self, address: str, port: int, ready: Optional[threading.Event] = None) -> None:
        self.ssl_context()
        fam = socket.AF_INET6 if ":" in address else socket.AF_INET
        srv = socket.socket(fam, socket.SOCK_STREAM)
        if sys.platform != "win32":
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((address, port))
        srv.listen(64)
        self.listener = srv
        self.port = srv.getsockname()[1]
        LOG.info("LBTP/1 listening on %s port %s", address, self.port)
        if ready:
            ready.set()
        while not self.stopping:
            try:
                sock, peer = srv.accept()
            except OSError:
                if self.stopping:
                    break
                time.sleep(0.2)
                continue
            if len(self.connections) >= MAX_CONNECTIONS:
                sock.close()
                continue
            threading.Thread(target=self._client, args=(sock, peer[0]), name=f"lbtp-{peer[0]}", daemon=True).start()

    def _client(self, sock, ip: str) -> None:
        conn = None
        try:
            sock.settimeout(20)
            p.keepalive(sock)
            tls = self.ssl_context().wrap_socket(sock, server_side=True)
            conn = Connection(self, p.Channel(tls), ip)
            self.connections.add(conn)
            conn.run()
        except (OSError, ssl.SSLError) as e:
            if ip not in ("127.0.0.1", "::1"):              # the console looks every 30 s whether this port answers
                LOG.info("connection from %s: %s", ip, e)
        except LbtpError as e:
            LOG.info("connection from %s ended: %s", ip, e.message)
        except Exception:  # noqa: BLE001
            LOG.exception("connection from %s failed", ip)
        finally:
            if conn:
                self.connections.discard(conn)
                conn.cleanup()
            sock.close()

    def stop(self) -> None:
        self.stopping = True
        try:
            self.listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.listener.close()
        for c in list(self.connections):
            c.ch.close()


class Connection:
    def __init__(self, svc: Service, ch: p.Channel, ip: str):
        self.svc, self.ch, self.ip = svc, ch, ip
        self.token: dict = {}
        self.client = ""
        self.session: Optional[store.Session] = None
        self.task: Optional[str] = None
        self.reading: Optional[tuple] = None               # (datastore, type, id, time)
        self.reg = None                                     # registration of the snapshot being read
        self.allowed: set = set()                           # chunks this connection may read
        self.pool = concurrent.futures.ThreadPoolExecutor(WORKERS, thread_name_prefix="lbtp-io")
        self.slots = threading.BoundedSemaphore(IN_FLIGHT)
        self._last_progress = 0.0
        self._received = 0

    # -- protocol
    def run(self) -> None:
        if self.ch.read_exact(len(p.PREAMBLE), 20) != p.PREAMBLE:
            raise LbtpError("protocol", "not an LBTP/1 client")
        self.ch.send_raw(p.PREAMBLE)
        f = self.ch.recv(20)
        if not f or f[0] != p.HELLO:
            raise LbtpError("protocol", "HELLO expected")
        try:
            hello = self._json(f[2])
            self.token = self.svc.authenticate(hello, self.ip)
            self.client = str(hello.get("client", ""))[:200]
        except LbtpError as e:
            time.sleep(1)
            self._error(f[1], e)
            raise
        self.ch.send_json(p.WELCOME, f[1], {"version": p.VERSION, "server": f"LSX-BS {__version__}",
                                            "hostname": socket.gethostname(), "rights": self.token["rights"],
                                            "datastore": self.token["datastore"], "chunk_size": p.CHUNK_SIZE})
        while True:
            f = self.ch.recv(IDLE)
            if f is None:
                return
            ftype, rid, body = f
            if ftype in (p.CHUNK, p.GET_CHUNK):
                self.slots.acquire()
                self.pool.submit(self._chunk, ftype, rid, body)
                continue
            try:
                self._handle(ftype, rid, body)
            except LbtpError as e:
                if e.code == "connection":
                    raise
                self._error(rid, e)
            except (OSError, ValueError, KeyError, TypeError) as e:
                LOG.warning("request of %s failed: %r", self.token["name"], e)
                self._error(rid, LbtpError("internal", str(e) if isinstance(e, OSError) else f"invalid request ({e!r})"))

    def _error(self, rid: int, e: LbtpError) -> None:
        self.ch.send_json(p.ERROR, rid, {"code": e.code, "message": e.message})

    @staticmethod
    def _json(body) -> dict:
        try:
            d = json.loads(bytes(body))
        except ValueError:
            d = None
        if not isinstance(d, dict):
            raise LbtpError("protocol", "invalid message")
        return d

    def _chunk(self, ftype: int, rid: int, body) -> None:
        try:
            try:
                dig = bytes(body[:32])
                if len(dig) != 32:
                    raise LbtpError("protocol", "invalid chunk message")
                if ftype == p.CHUNK:
                    if self.session is None:
                        raise LbtpError("protocol", "no backup is open")
                    self.session.put_chunk(dig, memoryview(body)[32:])
                    self._received += len(body) - 32
                    self._progress()
                    self.ch.send(p.ACK, rid)
                else:
                    if self.reading is None or (dig not in self.allowed and self.token["rights"] not in ("read", "admin")):
                        raise LbtpError("forbidden", "this chunk is not part of the opened backup")
                    self.ch.send(p.CHUNK, rid, self.reading[0].read_chunk(dig))
            except LbtpError as e:
                if e.code != "connection":
                    self._error(rid, e)
            except Exception as e:  # noqa: BLE001
                LOG.exception("chunk request failed")
                self._error(rid, LbtpError("internal", str(e)))
        except LbtpError:
            pass                                            # the connection is gone: the reader ends it
        finally:
            self.slots.release()

    def _handle(self, ftype: int, rid: int, body) -> None:
        if ftype == p.QUERY:
            if self.session is None or not body or len(body) % 32 or len(body) > 32 * 4096:
                raise LbtpError("protocol", "invalid query")
            res = self.session.have([bytes(body[i:i + 32]) for i in range(0, len(body), 32)])
            bits = bytearray((len(res) + 7) // 8)
            for i, ok in enumerate(res):
                if ok:
                    bits[i // 8] |= 1 << (i % 8)
            self.ch.send(p.HAVE, rid, bits)
        elif ftype == p.INDEX:
            if self.session is None or len(body) < 2:
                raise LbtpError("protocol", "no backup is open")
            self.session.index_append(struct.unpack_from("!H", body)[0], memoryview(body)[2:])
            self.ch.send(p.ACK, rid)
        elif ftype == p.BLOB:
            if self.session is None or len(body) < 2:
                raise LbtpError("protocol", "no backup is open")
            n = struct.unpack_from("!H", body)[0]
            self.session.blob(bytes(body[2:2 + n]).decode("ascii", "replace"), memoryview(body)[2 + n:])
            self.ch.send(p.ACK, rid)
        elif ftype == p.CALL:
            args = self._json(body)
            op = args.pop("op", None)
            fn = getattr(self, f"op_{op}", None) if isinstance(op, str) else None
            if fn is None:
                raise LbtpError("protocol", f"unknown operation {str(op)[:40]!r}")
            res = fn(**args)
            if isinstance(res, (bytes, bytearray)):
                self.ch.send(p.BLOB, rid, res)
            else:
                self.ch.send_json(p.REPLY, rid, res)
        else:
            raise LbtpError("protocol", "unexpected message")

    # -- access
    def _store(self, name) -> store.Datastore:
        if self.token["datastore"] not in ("*", name):
            raise LbtpError("forbidden", f"the access token is not valid for datastore {name}")
        return self.svc.datastore(name)

    def _own(self, ds: store.Datastore, btype: str, bid: str) -> bool:
        return ds.group_info(btype, bid).get("owner") == self.token["name"]

    def _may_read(self, ds: store.Datastore, btype: str, bid: str) -> None:
        store.check_ref(btype, bid)
        if self.token["rights"] not in ("read", "admin") and not self._own(ds, btype, bid):
            raise LbtpError("forbidden", "this backup belongs to another access token")

    def _may_delete(self, ds: store.Datastore, btype: str, bid: str) -> None:
        store.check_ref(btype, bid)
        r = self.token["rights"]
        if r != "admin" and not (r == "prune" and self._own(ds, btype, bid)):
            raise LbtpError("forbidden", "the access token may not delete this backup")

    # -- operations
    def op_ping(self) -> dict:
        return {"time": time.time()}

    def op_status(self, datastore: str) -> dict:
        ds = self._store(datastore)
        gc = ds.gc_status()
        return {**ds.usage(), "name": ds.name, "dedup": gc.get("dedup"), "rights": self.token["rights"]}

    def op_groups(self, datastore: str) -> dict:
        ds = self._store(datastore)
        out = []
        for t, b in ds.groups():
            info = ds.group_info(t, b)
            if self.token["rights"] in ("read", "admin") or info.get("owner") == self.token["name"]:
                times = ds.times(t, b)
                if times:
                    out.append({"type": t, "id": b, "owner": info.get("owner", ""), "notes": info.get("notes", ""),
                                "count": len(times), "last": times[-1]})
        return {"groups": out}

    def op_snapshots(self, datastore: str, type: str, id: str) -> dict:  # noqa: A002
        ds = self._store(datastore)
        self._may_read(ds, type, id)
        return {"snapshots": ds.snapshots(type, id)}

    def op_begin(self, datastore: str, type: str, id: str, time: str, meta: dict) -> dict:  # noqa: A002
        if self.token["rights"] == "read":
            raise LbtpError("forbidden", "the access token may not write backups")
        if self.session is not None or not isinstance(meta, dict) or len(json.dumps(meta)) > 65536:
            raise LbtpError("protocol", "a backup is already open, or its description is too large")
        meta.pop("sync", None)
        ds = self._store(datastore)
        store.check_ref(type, id, time)
        owner = ds.group_info(type, id).get("owner")
        if owner and owner != self.token["name"] and self.token["rights"] != "admin":
            raise LbtpError("forbidden", f"the backup group {type}/{id} belongs to the access token {owner}")
        meta["client_ip"] = self.ip
        self.session = ds.begin(type, id, time, meta, owner or self.token["name"])
        name = str(meta.get("name") or id)[:120]
        self._received = 0
        self._task("lbtp.backup", f"Backup of {name} to {ds.name}", f"ds:{ds.name}", name)
        return {"session": self.session.when}

    def _need(self) -> store.Session:
        if self.session is None:
            raise LbtpError("protocol", "no backup is open")
        return self.session

    def op_index_open(self, name: str, kind: str, size: int) -> dict:
        return {"file": self._need().index_open(name, kind, size)}

    def op_index_close(self, file: int, count: int) -> dict:
        return self._need().index_close(file, count)

    def op_finish(self, stats: Optional[dict] = None) -> dict:
        s = self._need()
        snap = s.finish(stats if isinstance(stats, dict) else {})
        self.session = None
        self._task_end("success", f"{snap['size'] / 1024 ** 3:.1f} GiB, {self._received / 1024 ** 2:.0f} MiB received")
        self.svc.db.execute("INSERT INTO events(ts, severity, category, message, target, target_name, username) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (time.time(), "info", "backup", f"Backup of {snap['meta'].get('name') or snap['id']} to "
                             f"datastore {s.ds.name} completed", f"ds:{s.ds.name}", s.ds.name, self.token["name"]))
        return snap

    def op_abort(self) -> dict:
        if self.session is not None:
            self.session.abort()
            self.session = None
            self._task_end("error", "Cancelled by the host")
        return {}

    def op_open(self, datastore: str, type: str, id: str, time: str) -> dict:  # noqa: A002
        ds = self._store(datastore)
        self._may_read(ds, type, id)
        m = ds.snapshot(type, id, time)
        if self.reg:
            self.reg.close()
            self.reg = None
        self.reg = ds.register("read", type, id, time, str(m["meta"].get("name", "")), self.token["name"])
        self.reading = (ds, type, id, time)
        self.allowed = set()
        return m

    def _reading(self) -> tuple:
        if self.reading is None:
            raise LbtpError("protocol", "no backup is open for reading")
        return self.reading

    def op_blob_read(self, name: str) -> bytes:
        ds, t, b, when = self._reading()
        return ds.snapshot_file(t, b, when, name, ".blob").read_bytes()

    def op_index_read(self, name: str, start: int, count: int) -> bytes:
        ds, t, b, when = self._reading()
        if not 0 <= start or not 1 <= count <= p.INDEX_PAGE:
            raise LbtpError("invalid", "invalid range")
        part = ds.read_index(ds.snapshot_file(t, b, when, name, ".lidx"))[start:start + count]
        if self.token["rights"] not in ("read", "admin"):
            self.allowed.update(d for _, d in part)
        return b"".join(p.ENTRY.pack(*e) for e in part)

    def op_delete(self, datastore: str, type: str, id: str, time: str) -> dict:  # noqa: A002
        ds = self._store(datastore)
        self._may_delete(ds, type, id)
        ds.delete_snapshot(type, id, time)
        self.svc.db.audit(self.token["name"], self.ip, "backup.delete", f"{type}/{id}/{time}", "success", {"datastore": ds.name})
        return {}

    def op_prune(self, datastore: str, type: str, id: str, keep: dict, dry_run: bool = False) -> dict:  # noqa: A002
        ds = self._store(datastore)
        self._may_delete(ds, type, id)
        keep = {k: int(keep.get(k) or 0) for k in store.KEEP}
        plan = store.prune_group(ds, type, id, keep, bool(dry_run))
        if not dry_run and any(not x["keep"] for x in plan):
            self.svc.db.audit(self.token["name"], self.ip, "backup.prune", f"{type}/{id}", "success",
                              {"datastore": ds.name, "removed": [x["time"] for x in plan if not x["keep"]]})
        return {"plan": plan}

    def op_set_notes(self, datastore: str, type: str, id: str, time: str, notes: str) -> dict:  # noqa: A002
        ds = self._store(datastore)
        if not self._own(ds, type, id) and self.token["rights"] != "admin":
            raise LbtpError("forbidden", "this backup belongs to another access token")
        return ds.set_state(type, id, time, notes=str(notes)[:1000])

    def op_set_protected(self, datastore: str, type: str, id: str, time: str, protected: bool) -> dict:  # noqa: A002
        ds = self._store(datastore)
        self._may_read(ds, type, id)
        if self.token["rights"] == "read":
            raise LbtpError("forbidden", "the access token may only read")
        if not protected:                                   # removing the protection is as strong as deleting
            self._may_delete(ds, type, id)
        return ds.set_state(type, id, time, protected=bool(protected))

    # -- the console's task list
    def _task(self, kind: str, description: str, target: str, name: str) -> None:
        import uuid
        self.task = uuid.uuid4().hex[:16]
        now = time.time()
        self.svc.db.execute("INSERT INTO tasks(id, kind, description, target, target_name, username, state, progress, "
                            "created, started) VALUES(?,?,?,?,?,?,'running',0,?,?)",
                            (self.task, kind, description, target, name, self.token["name"], now, now))

    def _progress(self) -> None:
        now = time.monotonic()
        if self.task and now - self._last_progress > 2:
            self._last_progress = now
            self.svc.db.execute("UPDATE tasks SET message=? WHERE id=?",
                                (f"{self._received / 1024 ** 2:.0f} MiB received from {self.client or self.ip}", self.task))

    def _task_end(self, state: str, message: str) -> None:
        if self.task:
            self.svc.db.execute("UPDATE tasks SET state=?, message=?, progress=?, finished=? WHERE id=?",
                                (state, message, 100 if state == "success" else 0, time.time(), self.task))
            self.task = None

    def cleanup(self) -> None:
        self.ch.close()
        self.pool.shutdown(wait=True)
        if self.reg:
            self.reg.close()
        if self.session is not None:
            name = self.session.meta.get("name") or self.session.bid
            self.session.abort()
            self.session = None
            self._task_end("error", "The connection to the host was lost before the backup was complete")
            LOG.warning("backup of %s from %s was not completed", name, self.ip)


def main() -> None:
    from ..api import tls
    cfg = config.load()
    config.ensure_dirs()
    for _ in range(120):                                    # the console creates the certificate at the first start
        if tls.CERT.exists() and tls.KEY.exists() and config.DB_FILE.exists():
            break
        time.sleep(1)
    svc = Service(dbm.Database(config.DB_FILE), str(tls.CERT), str(tls.KEY))

    def stop(*_a) -> None:
        threading.Thread(target=svc.stop, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    svc.serve(cfg["listen_address"], cfg["lbtp_port"])
    end = time.monotonic() + 10
    while svc.connections and time.monotonic() < end:       # let the connections remove their unfinished backups
        time.sleep(0.1)


if __name__ == "__main__":
    main()
