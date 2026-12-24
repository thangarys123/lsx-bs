# SPDX-License-Identifier: GPL-2.0-only
"""Jobs of the datastores: garbage collection, prune, verification and sync from another LSX-BS."""
from __future__ import annotations

import json
import time
from typing import List, Optional

from ..common import log, schedule, validate as v
from ..lbtp import protocol as lbtp
from ..store import datastore as store
from .httpd import HTTPError

LOG = log.get("lsxbs.jobs")

KINDS = ("gc", "prune", "verify", "sync")
KIND_TEXT = {"gc": "Garbage collection", "prune": "Prune", "verify": "Verification", "sync": "Sync"}
DEFAULT_JOBS = [("gc", {"every": "day", "at": "03:30"}, {}),
                ("verify", {"every": "week", "at": "05:00", "days": [6]}, {"reverify_days": 30})]
# jobs that change the same data wait for each other: one task per datastore and group
_GROUP = {"gc": "gc", "prune": "prune", "verify": "verify", "sync": "sync"}


def keep_rules(k, field: str = "keep") -> dict:
    if not isinstance(k, dict):
        raise v.ValidationError(field, "must be an object")
    return {r: v.integer(k.get(r) or 0, f"{field}.{r}", 0, 10000) for r in store.KEEP}


class JobManager:
    def __init__(self, ctx):
        self.ctx = ctx

    # -- datastores
    def row(self, name: str) -> dict:
        r = self.ctx.db.one("SELECT * FROM datastores WHERE name=?", (name,))
        if not r:
            raise HTTPError(404, f"datastore {name} does not exist", "not_found")
        return r

    def datastore(self, name: str) -> store.Datastore:
        r = self.row(name)
        ds = store.Datastore(r["name"], r["path"])
        ds.require()
        return ds

    # -- jobs
    def public(self, j: dict) -> dict:
        s = json.loads(j["schedule"])
        return {**j, "enabled": bool(j["enabled"]), "schedule": s, "options": json.loads(j["options"]),
                "schedule_text": schedule.text(s), "title": KIND_TEXT[j["kind"]]}

    def list(self, datastore: Optional[str] = None) -> List[dict]:
        q, a = "SELECT * FROM jobs", ()
        if datastore:
            q, a = q + " WHERE datastore=?", (datastore,)
        return [self.public(j) for j in self.ctx.db.all(q + " ORDER BY datastore, kind, id", a)]

    def options(self, kind: str, o) -> dict:
        o = o if isinstance(o, dict) else {}
        if kind == "prune":
            keep = keep_rules(o.get("keep") or {})
            if not any(keep.values()):
                raise v.ValidationError("keep", "set at least one rule: a job without rules would keep everything")
            return {"keep": keep}
        if kind == "verify":
            return {"reverify_days": v.integer(o.get("reverify_days", 30), "reverify_days", 0, 3650)}
        if kind == "sync":
            rid = v.integer(o.get("remote"), "remote", 1, 10 ** 9)
            if not self.ctx.db.one("SELECT id FROM remotes WHERE id=?", (rid,)):
                raise v.ValidationError("remote", "unknown remote server")
            return {"remote": rid, "remove_vanished": v.boolean(o.get("remove_vanished", False), "remove_vanished")}
        return {}

    def create(self, kind: str, datastore: str, sched: dict, options: dict, enabled: bool = True, comment: str = "") -> int:
        cur = self.ctx.db.execute("INSERT INTO jobs(kind, datastore, schedule, options, enabled, comment, created, next_run)"
                                  " VALUES(?,?,?,?,?,?,?,?)",
                                  (kind, datastore, json.dumps(sched), json.dumps(options), int(enabled), comment, time.time(),
                                   schedule.next_run(sched, time.time())))
        return int(cur.lastrowid)

    def tick(self) -> None:
        now = time.time()
        for j in self.ctx.db.all("SELECT * FROM jobs WHERE enabled=1 AND next_run IS NOT NULL AND next_run <= ?", (now,)):
            # a run that was due while the server was off is made up for once
            self.ctx.db.execute("UPDATE jobs SET next_run=? WHERE id=?",
                                (schedule.next_run(json.loads(j["schedule"]), now), j["id"]))
            ds = self.ctx.db.one("SELECT maintenance FROM datastores WHERE name=?", (j["datastore"],))
            if not ds or ds["maintenance"]:
                continue
            try:
                self.run(j["id"], "system")
            except HTTPError as e:                          # the same job is still running
                LOG.warning("job %s of %s was skipped: %s", j["kind"], j["datastore"], e.message)
                self.ctx.db.execute("UPDATE jobs SET last_message=? WHERE id=? AND last_state=''", (e.message, j["id"]))

    def run(self, job_id: int, user: str) -> dict:
        j = self.ctx.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not j:
            raise HTTPError(404, "no such job", "not_found")
        opts = json.loads(j["options"])

        def done(state: str, message: str) -> None:
            self.ctx.db.execute("UPDATE jobs SET last_state=?, last_message=? WHERE id=?", (state, message[:500], job_id))
            self.ctx.bus.broadcast("store", {"job": job_id})
        t = self.start(j["kind"], j["datastore"], opts, user, done)
        self.ctx.db.execute("UPDATE jobs SET last_run=?, last_task=? WHERE id=?", (time.time(), t["id"], job_id))
        return t

    def start(self, kind: str, name: str, opts: dict, user: str, done=lambda state, message: None,
              group: Optional[tuple] = None) -> dict:
        """Run a job (or the same work started by hand) as a task."""
        self.row(name)

        def run(tc):
            try:
                ds = self.datastore(name)
                msg, state = getattr(self, f"_run_{kind}")(ds, opts, tc, group)
                done(state, msg)
                if state == "damaged":
                    raise RuntimeError(msg)
                return {"message": msg}
            except RuntimeError:
                raise
            except Exception as e:
                done("error", str(e))
                raise
            finally:
                self.ctx.bus.broadcast("store", {"datastore": name})
        return self.ctx.tasks.submit(f"store.{kind}", f"{KIND_TEXT[kind]} of datastore {name}", run, user,
                                     f"ds:{name}:{_GROUP[kind]}", name, "storage")

    @staticmethod
    def _progress(tc):
        last = [0.0]

        def progress(pct: int, message: str) -> None:
            now = time.monotonic()
            if now - last[0] >= 1:
                last[0] = now
                tc.progress(pct, message)
        return progress

    def _run_gc(self, ds, opts, tc, group):
        st = store.collect_garbage(ds, self._progress(tc))
        msg = f"{st['removed']} chunks removed ({st['removed_bytes'] / 1024 ** 3:.2f} GiB)"
        if st["pending"]:
            msg += f", {st['pending']} still too new"
        if st["missing"]:
            return msg + f"; {st['missing']} chunks that backups need are missing - run a verification", "damaged"
        return msg, "ok"

    def _run_prune(self, ds, opts, tc, group):
        groups = [group] if group else ds.groups()
        n = 0
        for i, g in enumerate(groups):
            tc.progress(int(100 * i / max(1, len(groups))), f"{g[0]}/{g[1]}")
            n += sum(1 for p in store.prune_group(ds, *g, opts["keep"]) if not p["keep"])
        return f"{n} backups removed; garbage collection frees their space", "ok"

    def _run_verify(self, ds, opts, tc, group):
        todo = [tuple(opts["snapshot"])] if opts.get("snapshot") else \
            store.verify_candidates(ds, opts.get("reverify_days", 30), group)
        res = store.verify(ds, todo, self._progress(tc))
        if res["failed"]:
            names = ", ".join(f"{f['name'] or f['id']} {f['time']}" for f in res["failed"][:5])
            return f"{len(res['failed'])} of {res['checked']} backups are damaged: {names}", "damaged"
        return f"{res['ok']} backups verified ({res['bytes'] / 1024 ** 3:.1f} GiB read)", "ok"

    def client(self, r: dict) -> lbtp.Client:
        from ..host import hardware
        return lbtp.Client(r["address"], r["port"], r["fingerprint"], r["token"], r["secret"], f"LSX-BS {hardware.hostname()}")

    def _run_sync(self, ds, opts, tc, group):
        r = self.ctx.db.one("SELECT * FROM remotes WHERE id=?", (opts["remote"],))
        if not r:
            raise RuntimeError("the remote server of this job was removed")
        with self.client(r) as c:
            res = store.pull(ds, c, r["datastore"], f"sync:{r['name']}", self._progress(tc), opts.get("remove_vanished", False))
        msg = f"{res['copied']} backups copied ({res['bytes'] / 1024 ** 3:.2f} GiB), {res['present']} already present"
        if res["removed"]:
            msg += f", {res['removed']} removed"
        if res["failed"]:
            raise LbtpFailed(msg + f"; {len(res['failed'])} failed: {res['failed'][0]}")
        return msg, "ok"


class LbtpFailed(Exception):
    pass
