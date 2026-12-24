# SPDX-License-Identifier: GPL-2.0-only
"""Datastore, retention, garbage collection, verification, LBTP (real TLS connection) and sync.
Run: python -m unittest tests/test_backup.py"""
import hashlib
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
_tmp = tempfile.mkdtemp(prefix="lsxbs-test-")
os.environ.update(LSXBS_DEV="1", LSXBS_DEV_ROOT=_tmp)

from lsxbs.common import db as dbm, schedule  # noqa: E402
from lsxbs.lbtp import protocol as p  # noqa: E402
from lsxbs.lbtp.server import Service  # noqa: E402
from lsxbs.store import datastore as store  # noqa: E402

M = p.CHUNK_SIZE
rnd = random.Random(1)


def tearDownModule():
    shutil.rmtree(_tmp, ignore_errors=True)


def blocks(n, seed=0):
    r = random.Random(seed)
    return [r.randbytes(M) for _ in range(n)]


def snap_time(ago=0.0):
    return store.epoch_to_time(time.time() - ago)


def local_backup(ds, bid, when, data, owner="t"):
    s = ds.begin("vm", bid, when, {"name": bid}, owner)
    entries, end = b"", 0
    for d in data:
        dig = p.digest(d)
        if not s.have([dig])[0]:
            s.put_chunk(dig, p.pack(d))
        end += len(d)
        entries += p.ENTRY.pack(end, dig)
    n = s.index_open("disk-vda", "disk", end)
    s.index_append(n, entries)
    s.index_close(n, len(data))
    s.blob("domain.xml", p.pack(b"<domain/>"))
    return s.finish({"sent": 1})


class Containers(unittest.TestCase):
    def test_roundtrip(self):
        for data in (b"", b"a" * 100000, bytes(M), rnd.randbytes(M)):
            b = p.pack(data)
            self.assertEqual(p.unpack(b), data)
        self.assertLess(len(p.pack(bytes(M))), 60000)
        self.assertLessEqual(len(p.pack(rnd.randbytes(M))), M + 16)

    def test_damage_is_found(self):
        b = bytearray(p.pack(b"hello world" * 1000))
        b[-1] ^= 1
        with self.assertRaises(p.LbtpError):
            p.unpack(b)
        with self.assertRaises(p.LbtpError):
            p.unpack_checked(p.pack(b"x"), p.digest(b"y"))
        with self.assertRaises(p.LbtpError):           # a header that lies about the size
            z = p.pack(bytes(M))
            p.unpack(p.CONTAINER.pack(p.CONTAINER_MAGIC, 1, 10, p.CONTAINER.unpack_from(z)[3]) + z[16:])

    def test_uri(self):
        fp = "ab" * 32
        u = p.make_uri("fd00::1", 8471, "host 1", "s/e:c@r", "main", p.fingerprint_text(fp))
        self.assertEqual(p.parse_uri(u), {"address": "fd00::1", "port": 8471, "token": "host 1", "secret": "s/e:c@r",
                                          "datastore": "main", "fingerprint": fp})
        for bad in ("http://x", "lbtp://a@b/c", "lbtp://a:b@c/d#12"):
            with self.assertRaises(p.LbtpError):
                p.parse_uri(bad)


class Prune(unittest.TestCase):
    def snaps(self, days, per_day=1):
        base = time.mktime((2026, 3, 15, 12, 0, 0, 0, 0, -1))
        return [{"time": store.epoch_to_time(base - d * 86400 - h * 3600)} for d in range(days) for h in range(per_day)]

    def kept(self, snaps, **keep):
        return [x["time"] for x in store.prune_plan(snaps, keep) if x["keep"]]

    def test_no_rule_keeps_all(self):
        self.assertEqual(len(self.kept(self.snaps(5))), 5)

    def test_last_and_daily(self):
        s = self.snaps(10, 3)
        k = self.kept(s, last=2, daily=3)
        self.assertEqual(len(k), 5)                    # 2 newest of today + one of each of the 3 days before
        self.assertEqual(k[:2], sorted((x["time"] for x in s), reverse=True)[:2])

    def test_weekly_monthly(self):
        k = self.kept(self.snaps(800), daily=7, weekly=4, monthly=6, yearly=1)
        self.assertEqual(len(k), 7 + 4 + 6 + 1)

    def test_protected(self):
        s = self.snaps(5)
        s[-1]["protected"] = True
        self.assertIn(s[-1]["time"], self.kept(s, last=1))


class Schedules(unittest.TestCase):
    def at(self, *a):
        return time.mktime((*a, 0, 0, 0, -1))

    def test_next(self):
        t = self.at(2026, 1, 30, 1, 0)                 # a Friday
        n = lambda s: time.strftime("%Y-%m-%d %H:%M", time.localtime(schedule.next_run(s, t)))  # noqa: E731
        self.assertEqual(n({"every": "day", "at": "02:00"}), "2026-01-30 02:00")
        self.assertEqual(n({"every": "day", "at": "00:30"}), "2026-01-31 00:30")
        self.assertEqual(n({"every": "week", "at": "02:00", "days": [0]}), "2026-02-02 02:00")
        self.assertEqual(n({"every": "month", "at": "02:00", "day": 31}), "2026-01-31 02:00")
        self.assertEqual(n({"every": "hour", "minute": 15}), "2026-01-30 01:15")
        self.assertIsNone(schedule.next_run({"every": "never"}, t))
        feb = self.at(2026, 2, 1, 1, 0)
        self.assertEqual(time.strftime("%m-%d", time.localtime(schedule.next_run({"every": "month", "at": "02:00", "day": 31}, feb))), "02-28")


class Store(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=_tmp)
        self.ds = store.Datastore.create("main", self.dir)

    def test_refuses_foreign_directory(self):
        d = tempfile.mkdtemp(dir=_tmp)
        Path(d, "x").write_text("x")
        with self.assertRaises(p.LbtpError):
            store.Datastore.create("x", d)
        gone = store.Datastore("gone", str(Path(d, "nothing")))
        with self.assertRaises(p.LbtpError):           # disk not mounted: no backup into the empty directory
            gone.begin("vm", "a", snap_time(), {}, "t")

    def test_backup_dedup_gc(self):
        a, b, c = blocks(3)
        local_backup(self.ds, "vm1", snap_time(200), [a, b, a])
        local_backup(self.ds, "vm1", snap_time(100), [a, c])
        st = store.collect_garbage(self.ds, grace=0)
        self.assertEqual((st["chunks"], st["removed"], st["missing"]), (3, 0, 0))
        self.assertEqual(st["logical_bytes"], 5 * M)
        t = self.ds.times("vm", "vm1")
        self.ds.delete_snapshot("vm", "vm1", t[0])
        time.sleep(0.05)
        self.assertEqual(store.collect_garbage(self.ds)["pending"], 1)          # still within the grace time
        st = store.collect_garbage(self.ds, grace=0)
        self.assertEqual((st["chunks"], st["removed"]), (2, 1))
        self.assertEqual(store.verify(self.ds, store.verify_candidates(self.ds))["ok"], 1)

    def test_gc_keeps_chunks_of_running_backup(self):
        a, = blocks(1, 5)
        s = self.ds.begin("vm", "vm2", snap_time(), {}, "t")
        s.put_chunk(p.digest(a), p.pack(a))
        time.sleep(0.05)
        self.assertEqual(store.collect_garbage(self.ds, grace=0)["removed"], 0)
        s.abort()
        self.assertEqual(self.ds.groups(), [])
        time.sleep(0.05)
        self.assertEqual(store.collect_garbage(self.ds, grace=0)["removed"], 1)

    def test_index_needs_sent_chunks(self):
        s = self.ds.begin("vm", "vm3", snap_time(), {}, "t")
        n = s.index_open("d", "disk", 10)
        with self.assertRaises(p.LbtpError):
            s.index_append(n, p.ENTRY.pack(10, b"\1" * 32))
        with self.assertRaises(p.LbtpError):
            s.put_chunk(b"\1" * 32, p.pack(b"other"))
        with self.assertRaises(p.LbtpError):           # one writer per group
            self.ds.begin("vm", "vm3", snap_time(-5), {}, "t")
        s.abort()

    def test_verify_sets_damaged_chunk_aside(self):
        a, b = blocks(2, 7)
        local_backup(self.ds, "v", snap_time(100), [a, b])
        path = self.ds.chunk_path(p.digest(a))
        raw = bytearray(path.read_bytes())
        raw[5000] ^= 0xFF
        path.write_bytes(raw)
        res = store.verify(self.ds, store.verify_candidates(self.ds))
        self.assertEqual(len(res["failed"]), 1)
        self.assertFalse(path.exists())
        self.assertEqual(self.ds.snapshots("vm", "v")[0]["verify"]["state"], "failed")
        local_backup(self.ds, "v", snap_time(50), [a, b])                       # stores the chunk again
        self.assertEqual(store.verify(self.ds, store.verify_candidates(self.ds))["ok"], 2)

    def test_protected_and_reading(self):
        a, = blocks(1, 9)
        w = snap_time(100)
        local_backup(self.ds, "q", w, [a])
        self.ds.set_state("vm", "q", w, protected=True, notes="x")
        with self.assertRaises(p.LbtpError):
            self.ds.delete_snapshot("vm", "q", w)
        self.ds.set_state("vm", "q", w, protected=False)
        reg = self.ds.register("read", "vm", "q", w, "q", "t")
        with self.assertRaises(p.LbtpError):
            self.ds.delete_snapshot("vm", "q", w)
        reg.close()
        self.ds.delete_snapshot("vm", "q", w)

    def test_paths(self):
        for bad in ("../x", "", "a/b", ".hidden", "a" * 200):
            with self.assertRaises(p.LbtpError):
                self.ds.group_dir("vm", bad)
        with self.assertRaises(p.LbtpError):
            self.ds.snapshot_dir("vm", "a", "../../etc")


@unittest.skipUnless(shutil.which("openssl"), "openssl not found")
class Transfer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(dir=_tmp)
        cls.cert, cls.key = os.path.join(cls.dir, "c.pem"), os.path.join(cls.dir, "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout", cls.key, "-out",
                        cls.cert, "-subj", "/CN=lsxbs"], check=True, capture_output=True, env={**os.environ, "MSYS_NO_PATHCONV": "1"})
        cls.db = dbm.Database(Path(cls.dir, "t.db"))
        cls.ds = store.Datastore.create("main", os.path.join(cls.dir, "main"))
        cls.db.execute("INSERT INTO datastores(name, path, created) VALUES('main',?,0)", (str(cls.ds.path),))
        for n, r in (("h1", "backup"), ("h2", "prune"), ("ro", "read"), ("adm", "admin")):
            cls.db.execute("INSERT INTO tokens(name, secret_hash, datastore, rights, created) VALUES(?,?,'main',?,0)",
                           (n, hashlib.sha256(b"secret").hexdigest(), r))
        cls.svc = Service(cls.db, cls.cert, cls.key)
        ready = threading.Event()
        cls.thread = threading.Thread(target=cls.svc.serve, args=("127.0.0.1", 0, ready), daemon=True)
        cls.thread.start()
        ready.wait(10)
        cls.fp = p.server_fingerprint("127.0.0.1", cls.svc.port)

    @classmethod
    def tearDownClass(cls):
        cls.svc.stop()
        cls.thread.join(5)

    def client(self, token="h1", secret="secret", fp=None):
        self.svc._fails.clear()
        c = p.Client("127.0.0.1", self.svc.port, fp or self.fp, token, secret, "test")
        self.addCleanup(c.close)
        return c

    def backup(self, c, bid, when, data, name="vm"):
        w = p.BackupWriter(c, "main", "vm", bid, when, {"name": name})
        w.blob("domain.xml", b"<domain/>")
        w.stream("disk-vda", "disk", iter(data))
        return w, w.finish()

    def test_backup_restore(self):
        a, b, c3, d = blocks(4, 21)
        c = self.client()
        stream = [a, b, M, M, a, c3, M, b"tail" * 1000]
        w, snap = self.backup(c, "x1", snap_time(100), stream)
        self.assertEqual(w.stats["new_chunks"], 5)     # a, b, zeros, c3, tail
        self.assertEqual(snap["size"], 7 * M + 4000)
        w, _ = self.backup(c, "x1", snap_time(50), [a, d, M, M, a, c3, M, b"tail" * 1000])
        self.assertEqual(w.stats["new_chunks"], 1)     # only the changed one travels
        self.assertLess(w.stats["sent"], M + 100)
        snaps = c.call("snapshots", datastore="main", type="vm", id="x1")["snapshots"]
        r = p.BackupReader(c, "main", "vm", "x1", snaps[0]["time"])
        self.assertEqual(r.blob("domain.xml"), b"<domain/>")
        got = b"".join(x if x is not None else bytes(n) for _, n, x in r.chunks("disk-vda"))
        want = b"".join(bytes(x) if isinstance(x, int) else x for x in stream)
        self.assertEqual(hashlib.sha256(got).digest(), hashlib.sha256(want).digest())
        t = self.db.one("SELECT * FROM tasks WHERE kind='lbtp.backup' ORDER BY created DESC")
        self.assertEqual(t["state"], "success")

    def test_login(self):
        with self.assertRaises(p.LbtpError) as e:
            self.client(secret="wrong")
        self.assertEqual(e.exception.code, "auth")
        with self.assertRaises(p.LbtpError) as e:
            self.client(fp="00" * 32)
        self.assertEqual(e.exception.code, "fingerprint")

    def test_rights(self):
        a, = blocks(1, 31)
        w1 = snap_time(300)
        self.backup(self.client("h1"), "own1", w1, [a])
        h2, ro, adm, h1 = self.client("h2"), self.client("ro"), self.client("adm"), self.client("h1")

        def denied(fn, *args, **kw):
            with self.assertRaises(p.LbtpError) as e:
                fn(*args, **kw)
            self.assertEqual(e.exception.code, "forbidden")
        ref = dict(datastore="main", type="vm", id="own1")
        denied(h2.call, "snapshots", **ref)
        denied(h2.call, "open", time=w1, **ref)
        denied(h2.call, "begin", time=snap_time(), meta={}, **ref)
        denied(ro.call, "begin", time=snap_time(), meta={}, **ref)
        denied(h1.call, "delete", time=w1, **ref)      # rights "backup": a stolen token cannot delete backups
        denied(h1.call, "prune", keep={"last": 1}, **ref)
        h1.call("set_protected", time=w1, protected=True, **ref)
        denied(h1.call, "set_protected", time=w1, protected=False, **ref)
        denied(ro.call, "delete", time=w1, **ref)
        denied(h1.call, "status", datastore="other")
        self.assertNotIn("own1", [g["id"] for g in h2.call("groups", datastore="main")["groups"]])
        self.assertIn("own1", [g["id"] for g in ro.call("groups", datastore="main")["groups"]])
        # a chunk that is not part of an opened backup is not handed out
        self.backup(h2, "own2", snap_time(300), [a])
        r = p.BackupReader(h2, "main", "vm", "own2", h2.call("snapshots", datastore="main", type="vm", id="own2")["snapshots"][0]["time"])
        denied(h2.get_chunk, p.digest(b"something"))
        self.assertEqual(sum(n for _, n, _ in r.chunks("disk-vda")), M)
        adm.call("set_protected", time=w1, protected=False, **ref)
        adm.call("delete", time=w1, **ref)

    def test_lost_connection_leaves_nothing(self):
        a, = blocks(1, 41)
        c = self.client()
        w = p.BackupWriter(c, "main", "vm", "lost", snap_time(), {"name": "lost"})
        w.stream("disk-vda", "disk", [a])
        c.close()
        end = time.time() + 5
        while (self.ds.path / "vm" / "lost").exists() and time.time() < end:
            time.sleep(0.05)
        self.assertEqual(self.ds.times("vm", "lost"), [])
        self.assertFalse((self.ds.path / "vm" / "lost").exists())
        w, _ = self.backup(self.client(), "lost", snap_time(), [a])             # the group is free again
        self.assertEqual(w.stats["new_chunks"], 0)

    def test_garbage_on_the_wire(self):
        import socket
        import ssl
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        for junk in (b"GET / HTTP/1.1\r\n\r\n", p.PREAMBLE + b"\xff" * 64, p.PREAMBLE + p.HEADER.pack(3, 0, 0, 1, 2) + b"{}"):
            with ctx.wrap_socket(socket.create_connection(("127.0.0.1", self.svc.port), 5)) as s:
                s.sendall(junk)
                s.settimeout(5)
                while s.recv(4096):
                    pass
        c = self.client()
        for op, args in (("begin", {}), ("nope", {}), ("open", dict(datastore="main", type="vm", id="../..", time="x")),
                         ("index_read", dict(name="x", start=0, count=1)), ("begin", dict(datastore=1, type=[], id={}, time=3, meta=4))):
            with self.assertRaises(p.LbtpError):
                c.call(op, **args)
        self.assertIn("time", c.call("ping"))

    def test_sync(self):
        a, b = blocks(2, 51)
        self.backup(self.client(), "s1", snap_time(300), [a, b])
        self.backup(self.client(), "s1", snap_time(200), [a, M, b])
        other = store.Datastore.create("copy", tempfile.mkdtemp(dir=_tmp))
        res = store.pull(other, self.client("ro"), "main", "sync:x")
        self.assertGreaterEqual(res["copied"], 2)
        self.assertEqual(res["failed"], [])
        self.assertEqual(len(other.times("vm", "s1")), 2)
        self.assertEqual(store.verify(other, store.verify_candidates(other))["failed"], [])
        self.assertEqual(store.pull(other, self.client("ro"), "main", "sync:x")["copied"], 0)
        self.ds.delete_snapshot("vm", "s1", self.ds.times("vm", "s1")[0])
        self.assertEqual(store.pull(other, self.client("ro"), "main", "sync:x", remove_vanished=True)["removed"], 1)

    def test_shared_file(self):
        ve = Path(__file__).resolve().parents[2] / "lsx-ve/src/lsxve/backup/protocol.py"
        if not ve.exists():
            self.skipTest("LSX-VE is not checked out next to LSX-BS")
        self.assertEqual(ve.read_text(encoding="utf-8"), Path(p.__file__).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
