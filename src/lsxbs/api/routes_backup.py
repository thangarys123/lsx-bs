# SPDX-License-Identifier: GPL-2.0-only
"""Datastores, backups, jobs, access tokens, remote servers and disks."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time

from ..common import config, schedule, validate as v
from ..host import hardware
from ..lbtp import protocol as lbtp
from ..lbtp.server import RIGHTS
from ..store import datastore as store
from . import tls
from .context import Ctx, handler
from .httpd import HTTPError, Request, Response, json_response
from .jobs import DEFAULT_JOBS, KINDS, keep_rules

RE_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{1,62}$")
RE_FINGERPRINT = re.compile(r"^([0-9A-Fa-f]{2}:?){31}[0-9A-Fa-f]{2}$")


def register(ctx: Ctx) -> None:
    r = ctx.router
    db = ctx.db
    jobs = ctx.jobs

    def changed(name: str = "") -> None:
        ctx.bus.broadcast("store", {"datastore": name})

    def _ds_name(req: Request) -> str:
        return v.string(req.params["name"], "name", 1, 64)

    def _ds(req: Request) -> store.Datastore:
        return jobs.datastore(_ds_name(req))

    # -- datastores -----------------------------------------------------------------------------------------
    def _public(d: dict, detail: bool = False) -> dict:
        ds = store.Datastore(d["name"], d["path"])
        out = {**d, "maintenance": bool(d["maintenance"]), **ds.usage()}
        if out["available"]:
            out["gc"] = ds.gc_status()
            out["counts"] = ds.counts()
            sess = ds.active_sessions()
            out["writing"] = sum(1 for s in sess if s["kind"] == "write")
            out["reading"] = sum(1 for s in sess if s["kind"] == "read")
        if detail:
            out["jobs"] = jobs.list(d["name"])
        return out

    @handler
    async def ds_list(req: Request) -> Response:
        rows = db.all("SELECT * FROM datastores ORDER BY name")
        return json_response(await ctx.run(lambda: [_public(d) for d in rows]))

    @handler
    async def ds_get(req: Request) -> Response:
        return json_response(await ctx.run(_public, jobs.row(_ds_name(req)), True))

    @handler
    async def ds_create(req: Request) -> Response:
        b = req.json()
        name = v.name(v.require(b, "name"), "name")
        kind = v.choice(b.get("kind", "dir"), "kind", ("dir", "disk", "attach", "nfs"))
        comment = v.text(b.get("comment", ""), "comment", 500)
        if db.one("SELECT id FROM datastores WHERE name=?", (name,)):
            raise HTTPError(409, f"a datastore named {name} already exists", "conflict")
        if kind == "disk":
            dev = v.string(b.get("device"), "device", 3, 16, v.RE_DEVNAME)
            fs = v.choice(b.get("filesystem", "xfs"), "filesystem", ("xfs", "ext4"))
            if b.get("confirm") != f"/dev/{dev}":
                raise v.ValidationError("confirm", f"type /dev/{dev} to confirm that all data on the disk will be erased")
            check = await ctx.run(ctx.agent.call, "storage.disk_check", dev=dev)
            if check["in_use"]:
                raise HTTPError(409, "Disk is in use: " + "; ".join(check["reasons"]), "disk_in_use")
        elif kind == "attach":
            part = v.string(b.get("partition"), "partition", 3, 32)
        elif kind == "nfs":
            server = v.host_or_ip(b.get("server"), "server")
            export = v.string(b.get("export"), "export", 1, 250, re.compile(r"^/[A-Za-z0-9._/@+-]*$"))
        ctx.audit(req, "datastore.create", name, "submitted", kind=kind)
        user = req.username

        def run(tc):
            source = ""
            if config.DEV:
                path = str(config.DATASTORE_ROOT / name)
            elif kind == "disk":
                tc.progress(10, f"Erasing /dev/{dev} and creating the file system")
                res = ctx.agent.call("storage.format", timeout=3600, dev=dev, kind=fs, name=name, confirm=f"/dev/{dev}")
                path, source = res["path"], res["device"]
            elif kind == "attach":
                res = ctx.agent.call("storage.attach", timeout=6 * 3600, part=part, name=name)
                path, source = res["path"], res["device"]
            elif kind == "nfs":
                res = ctx.agent.call("storage.nfs_mount", timeout=120, name=name, server=server, export=export)
                path, source = res["path"], res["source"]
            else:
                path = ctx.agent.call("storage.adopt", timeout=6 * 3600, name=name)["path"]
            tc.progress(90, "Preparing the datastore")
            try:
                ds = store.Datastore.create(name, path)
            except (OSError, lbtp.LbtpError) as e:
                if kind in ("nfs", "attach", "disk") and not config.DEV:
                    ctx.agent.call("storage.detach", timeout=150, name=name)
                hint = " The NFS server must let the user lsxbs write (e.g. all_squash with anonuid)." if kind == "nfs" else ""
                raise RuntimeError(f"the datastore cannot be written: {e}.{hint}")
            db.execute("INSERT INTO datastores(name, path, kind, source, comment, created) VALUES(?,?,?,?,?,?)",
                       (name, path, "disk" if kind == "attach" else kind, source, comment, time.time()))
            for k, s, o in DEFAULT_JOBS:
                jobs.create(k, name, s, o)
            changed(name)
            n = ds.counts()["snapshots"]
            return {"message": f"Datastore {name} added" + (f" with {n} existing backups" if n else "")}
        t = ctx.tasks.submit("datastore.create", f"Add datastore {name}", run, user, f"ds:{name}", name, "storage")
        return json_response(t, 202)

    @handler
    async def ds_update(req: Request) -> Response:
        name = _ds_name(req)
        jobs.row(name)
        b = req.json()
        if "comment" in b:
            db.execute("UPDATE datastores SET comment=? WHERE name=?", (v.text(b["comment"], "comment", 500), name))
        if "maintenance" in b:
            on = v.boolean(b["maintenance"], "maintenance")
            db.execute("UPDATE datastores SET maintenance=? WHERE name=?", (int(on), name))
            ctx.bus.event("warning" if on else "info", "storage", f"Maintenance mode of datastore {name} "
                          f"{'enabled: no backups or restores' if on else 'ended'}", f"ds:{name}", name, req.username)
        ctx.audit(req, "datastore.update", name, **{k: b[k] for k in ("comment", "maintenance") if k in b})
        changed(name)
        return json_response(await ctx.run(_public, jobs.row(name)))

    @handler
    async def ds_remove(req: Request) -> Response:
        """Take a datastore out of LSX-BS. Its backups stay on the disk and can be added again."""
        name = _ds_name(req)
        d = jobs.row(name)
        ds = store.Datastore(d["name"], d["path"])

        def run():
            if ds.is_present() and ds.active_sessions():
                raise HTTPError(409, "backups or restores are running on this datastore", "conflict")
            if d["kind"] in ("disk", "nfs") and not config.DEV:
                ctx.agent.call("storage.detach", timeout=150, name=name)
            db.execute("DELETE FROM jobs WHERE datastore=?", (name,))
            db.execute("DELETE FROM datastores WHERE name=?", (name,))
        await ctx.run(run)
        ctx.audit(req, "datastore.remove", name)
        ctx.bus.event("warning", "storage", f"Datastore {name} removed (its backups were kept)", f"ds:{name}", name, req.username)
        changed(name)
        return json_response({"message": f"Datastore {name} removed; its backups are still in {d['source'] or d['path']}"})

    # -- backups --------------------------------------------------------------------------------------------
    @handler
    async def groups(req: Request) -> Response:
        ds = _ds(req)

        def run():
            out = []
            for t, b in ds.groups():
                times = ds.times(t, b)
                if not times:
                    continue
                info = ds.group_info(t, b)
                last = ds.snapshot(t, b, times[-1])
                bad = sum(1 for x in ds.snapshots(t, b) if (x["verify"] or {}).get("state") == "failed")
                out.append({"type": t, "id": b, "owner": info.get("owner", ""), "notes": info.get("notes", ""),
                            "count": len(times), "name": last["meta"].get("name") or b, "host": last["meta"].get("host", ""),
                            "last": last["epoch"], "last_time": last["time"], "size": last["size"],
                            "verify": last["verify"], "failed": bad})
            return sorted(out, key=lambda g: (g["type"], g["name"].lower()))
        return json_response(await ctx.run(run))

    def _ref(req: Request) -> tuple:
        store.check_ref(req.params["type"], req.params["id"], req.params.get("time"))
        return tuple(req.params[k] for k in ("type", "id", "time") if k in req.params)

    @handler
    async def snapshots(req: Request) -> Response:
        ds = _ds(req)
        return json_response(await ctx.run(lambda: ds.snapshots(*_ref(req))[::-1]))

    @handler
    async def snapshot_update(req: Request) -> Response:
        ds = _ds(req)
        b = req.json()
        ch = {}
        if "notes" in b:
            ch["notes"] = v.text(b["notes"], "notes", 1000)
        if "protected" in b:
            ch["protected"] = v.boolean(b["protected"], "protected")
        res = await ctx.run(ds.set_state, *_ref(req), **ch)
        ctx.audit(req, "backup.update", "/".join(_ref(req)), datastore=ds.name, **ch)
        changed(ds.name)
        return json_response(res)

    @handler
    async def snapshot_delete(req: Request) -> Response:
        ds = _ds(req)
        ref = _ref(req)
        await ctx.run(ds.delete_snapshot, *ref)
        ctx.audit(req, "backup.delete", "/".join(ref), datastore=ds.name)
        changed(ds.name)
        return json_response({"message": "Backup deleted. The next garbage collection frees its space."})

    @handler
    async def snapshot_verify(req: Request) -> Response:
        ds = _ds(req)
        ref = _ref(req)
        ctx.audit(req, "backup.verify", "/".join(ref), datastore=ds.name)
        return json_response(jobs.start("verify", ds.name, {"snapshot": ref}, req.username), 202)

    @handler
    async def group_update(req: Request) -> Response:
        ds = _ds(req)
        ref = _ref(req)
        b = req.json()
        ch = {}
        if "notes" in b:
            ch["notes"] = v.text(b["notes"], "notes", 1000)
        if "owner" in b:
            ch["owner"] = v.string(b["owner"], "owner", 1, 70)
            if not db.one("SELECT id FROM tokens WHERE name=?", (ch["owner"],)):
                raise v.ValidationError("owner", "unknown access token")
        await ctx.run(ds.set_group_info, *ref, **ch)
        ctx.audit(req, "backup.group.update", "/".join(ref), datastore=ds.name, **ch)
        changed(ds.name)
        return json_response({"ok": True})

    @handler
    async def group_delete(req: Request) -> Response:
        ds = _ds(req)
        ref = _ref(req)
        n = await ctx.run(ds.delete_group, *ref)
        ctx.audit(req, "backup.group.delete", "/".join(ref), datastore=ds.name, backups=n)
        ctx.bus.event("warning", "backup", f"{n} backups of {'/'.join(ref)} deleted from {ds.name}", f"ds:{ds.name}", ds.name,
                      req.username)
        changed(ds.name)
        return json_response({"message": f"{n} backups deleted. The next garbage collection frees their space."})

    @handler
    async def prune(req: Request) -> Response:
        """One group: with dry_run the plan is returned and nothing is removed."""
        ds = _ds(req)
        ref = _ref(req)
        b = req.json()
        keep = keep_rules(b.get("keep") or {})
        dry = v.boolean(b.get("dry_run", True), "dry_run")
        plan = await ctx.run(store.prune_group, ds, *ref, keep, dry)
        if not dry:
            ctx.audit(req, "backup.prune", "/".join(ref), datastore=ds.name, removed=[p["time"] for p in plan if not p["keep"]])
            changed(ds.name)
        return json_response({"plan": plan})

    # -- jobs -----------------------------------------------------------------------------------------------
    @handler
    async def jobs_list(req: Request) -> Response:
        return json_response(jobs.list(req.q("datastore") or None))

    def _jid(req: Request) -> int:
        return v.integer(int(req.params["id"]) if req.params["id"].isdigit() else 0, "id", 1, 10 ** 9)

    @handler
    async def job_create(req: Request) -> Response:
        b = req.json()
        kind = v.choice(b.get("kind"), "kind", KINDS)
        d = jobs.row(v.string(b.get("datastore"), "datastore", 1, 64))
        s = schedule.validate(b.get("schedule"))
        jid = jobs.create(kind, d["name"], s, jobs.options(kind, b.get("options")),
                          v.boolean(b.get("enabled", True), "enabled"), v.text(b.get("comment", ""), "comment", 200))
        ctx.audit(req, "job.create", d["name"], kind=kind, schedule=schedule.text(s))
        changed(d["name"])
        return json_response(jobs.public(db.one("SELECT * FROM jobs WHERE id=?", (jid,))), 201)

    @handler
    async def job_update(req: Request) -> Response:
        jid = _jid(req)
        j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
        if not j:
            raise HTTPError(404, "no such job", "not_found")
        b = req.json()
        s = schedule.validate(b["schedule"]) if "schedule" in b else json.loads(j["schedule"])
        o = jobs.options(j["kind"], b["options"]) if "options" in b else json.loads(j["options"])
        en = v.boolean(b.get("enabled", bool(j["enabled"])), "enabled")
        db.execute("UPDATE jobs SET schedule=?, options=?, enabled=?, comment=?, next_run=? WHERE id=?",
                   (json.dumps(s), json.dumps(o), int(en), v.text(b.get("comment", j["comment"]), "comment", 200),
                    schedule.next_run(s, time.time()), jid))
        ctx.audit(req, "job.update", j["datastore"], kind=j["kind"], schedule=schedule.text(s), enabled=en)
        changed(j["datastore"])
        return json_response(jobs.public(db.one("SELECT * FROM jobs WHERE id=?", (jid,))))

    @handler
    async def job_delete(req: Request) -> Response:
        jid = _jid(req)
        j = db.one("SELECT * FROM jobs WHERE id=?", (jid,))
        if not j:
            raise HTTPError(404, "no such job", "not_found")
        db.execute("DELETE FROM jobs WHERE id=?", (jid,))
        ctx.audit(req, "job.delete", j["datastore"], kind=j["kind"])
        changed(j["datastore"])
        return json_response({"ok": True})

    @handler
    async def job_run(req: Request) -> Response:
        jid = _jid(req)
        t = jobs.run(jid, req.username)
        ctx.audit(req, "job.run", t["target_name"], kind=t["kind"])
        return json_response(t, 202)

    # -- access tokens --------------------------------------------------------------------------------------
    def _token(t: dict) -> dict:
        return {**{k: t[k] for k in t if k != "secret_hash"}, "enabled": bool(t["enabled"]),
                "expired": bool(t["expires"] and t["expires"] < time.time())}

    def _connection(name: str, secret: str, datastore: str, address: str) -> dict:
        """What the administrator enters in LSX-VE; the secret is shown this one time."""
        fp = tls.info().get("sha256_fingerprint", "") if ctx.ssl_ctx or tls.CERT.exists() else ""
        port = ctx.cfg["lbtp_port"]
        ds = datastore
        if ds == "*":
            first = db.one("SELECT name FROM datastores ORDER BY name")
            ds = first["name"] if first else ""
        return {"token": name, "secret": secret, "address": address, "port": port, "datastore": ds, "fingerprint": fp,
                "key": lbtp.make_uri(address, port, name, secret, ds, fp) if fp and ds else ""}

    def _address(req: Request) -> str:
        """The address the administrator uses for this server is the one hosts can most likely reach as well."""
        host = req.headers.get("host", "")
        m = re.match(r"^\[([0-9A-Fa-f:.]+)\]|^([^:]+)", host)
        name = (m.group(1) or m.group(2)) if m else ""
        if not name or name in ("localhost", "127.0.0.1", "::1"):
            mg = hardware.management_addresses()
            name = (mg["ipv4"] + mg["ipv6"] + [hardware.hostname()])[0].split("/")[0]
        return name

    def _token_ds(x) -> str:
        x = v.string(x, "datastore", 1, 64)
        if x != "*":
            jobs.row(x)
        return x

    @handler
    async def token_list(req: Request) -> Response:
        return json_response([_token(t) for t in db.all("SELECT * FROM tokens ORDER BY name")])

    @handler
    async def token_create(req: Request) -> Response:
        b = req.json()
        name = v.string(b.get("name"), "name", 2, 63, RE_TOKEN)
        if db.one("SELECT id FROM tokens WHERE name=?", (name,)):
            raise HTTPError(409, f"an access token named {name} already exists", "conflict")
        ds = _token_ds(b.get("datastore"))
        rights = v.choice(b.get("rights", "prune"), "rights", RIGHTS)
        exp = b.get("expires")
        exp = None if not exp else float(v.integer(int(exp), "expires", int(time.time()), 2 ** 40))
        secret = secrets.token_urlsafe(32)
        db.execute("INSERT INTO tokens(name, secret_hash, datastore, rights, expires, comment, created, created_by)"
                   " VALUES(?,?,?,?,?,?,?,?)",
                   (name, hashlib.sha256(secret.encode()).hexdigest(), ds, rights, exp,
                    v.text(b.get("comment", ""), "comment", 200), time.time(), req.username))
        ctx.audit(req, "access.token.create", name, datastore=ds, rights=rights)
        return json_response(await ctx.run(_connection, name, secret, ds, _address(req)), 201)

    def _token_row(req: Request) -> dict:
        t = db.one("SELECT * FROM tokens WHERE id=?", (_jid(req),))
        if not t:
            raise HTTPError(404, "no such access token", "not_found")
        return t

    @handler
    async def token_update(req: Request) -> Response:
        t = _token_row(req)
        b = req.json()
        ds = _token_ds(b["datastore"]) if "datastore" in b else t["datastore"]
        rights = v.choice(b.get("rights", t["rights"]), "rights", RIGHTS)
        en = v.boolean(b.get("enabled", bool(t["enabled"])), "enabled")
        db.execute("UPDATE tokens SET datastore=?, rights=?, enabled=?, comment=? WHERE id=?",
                   (ds, rights, int(en), v.text(b.get("comment", t["comment"]), "comment", 200), t["id"]))
        ctx.audit(req, "access.token.update", t["name"], datastore=ds, rights=rights, enabled=en)
        return json_response(_token(_token_row(req)))

    @handler
    async def token_secret(req: Request) -> Response:
        t = _token_row(req)
        secret = secrets.token_urlsafe(32)
        db.execute("UPDATE tokens SET secret_hash=? WHERE id=?", (hashlib.sha256(secret.encode()).hexdigest(), t["id"]))
        ctx.audit(req, "access.token.secret", t["name"])
        return json_response(await ctx.run(_connection, t["name"], secret, t["datastore"], _address(req)))

    @handler
    async def token_delete(req: Request) -> Response:
        t = _token_row(req)
        db.execute("DELETE FROM tokens WHERE id=?", (t["id"],))
        ctx.audit(req, "access.token.delete", t["name"])
        return json_response({"message": f"Access token {t['name']} deleted. Its backups were kept."})

    @handler
    async def lbtp_info(req: Request) -> Response:
        info = await ctx.run(tls.info) if tls.CERT.exists() else {}
        return json_response({"port": ctx.cfg["lbtp_port"], "fingerprint": info.get("sha256_fingerprint", ""),
                              "address": await ctx.run(_address, req), "protocol": "LBTP/1.0"})

    # -- remote servers (sync) ------------------------------------------------------------------------------
    def _remote(x: dict) -> dict:
        return {k: x[k] for k in x if k != "secret"}

    @handler
    async def remote_list(req: Request) -> Response:
        return json_response([_remote(x) for x in db.all("SELECT * FROM remotes ORDER BY name")])

    def _remote_fields(b: dict, old: dict = None) -> dict:
        old = old or {}
        if b.get("key"):
            b = {**b, **lbtp.parse_uri(v.string(b["key"], "key", 10, 1000))}
        secret = b.get("secret") or old.get("secret")
        return {"address": v.host_or_ip(b.get("address", old.get("address")), "address"),
                "port": v.integer(b.get("port", old.get("port", lbtp.DEFAULT_PORT)), "port", 1, 65535),
                "fingerprint": v.string(b.get("fingerprint", old.get("fingerprint")), "fingerprint", 64, 95,
                                        RE_FINGERPRINT).replace(":", "").lower(),
                "token": v.string(b.get("token", old.get("token")), "token", 2, 63, RE_TOKEN),
                "secret": v.string(secret, "secret", 8, 200),
                "datastore": v.string(b.get("datastore", old.get("datastore")), "datastore", 1, 64),
                "comment": v.text(b.get("comment", old.get("comment", "")), "comment", 200)}

    def _test(f: dict) -> dict:
        with jobs.client(f) as c:
            return {**c.call("status", datastore=f["datastore"]), "server": c.info.get("server"), "hostname": c.info.get("hostname")}

    @handler
    async def remote_create(req: Request) -> Response:
        b = req.json()
        name = v.name(v.require(b, "name"), "name")
        if db.one("SELECT id FROM remotes WHERE name=?", (name,)):
            raise HTTPError(409, f"a remote server named {name} already exists", "conflict")
        f = _remote_fields(b)
        st = await ctx.run(_test, f)
        db.execute("INSERT INTO remotes(name, address, port, fingerprint, token, secret, datastore, comment, created)"
                   " VALUES(?,?,?,?,?,?,?,?,?)", (name, *f.values(), time.time()))
        ctx.audit(req, "remote.create", name, address=f["address"], datastore=f["datastore"])
        return json_response(st, 201)

    def _remote_row(req: Request) -> dict:
        x = db.one("SELECT * FROM remotes WHERE id=?", (_jid(req),))
        if not x:
            raise HTTPError(404, "no such remote server", "not_found")
        return x

    @handler
    async def remote_update(req: Request) -> Response:
        x = _remote_row(req)
        f = _remote_fields(req.json(), x)
        await ctx.run(_test, f)
        db.execute("UPDATE remotes SET address=?, port=?, fingerprint=?, token=?, secret=?, datastore=?, comment=? WHERE id=?",
                   (*f.values(), x["id"]))
        ctx.audit(req, "remote.update", x["name"], address=f["address"], datastore=f["datastore"])
        return json_response(_remote(_remote_row(req)))

    @handler
    async def remote_test(req: Request) -> Response:
        return json_response(await ctx.run(_test, _remote_row(req)))

    @handler
    async def remote_delete(req: Request) -> Response:
        x = _remote_row(req)
        used = [j for j in jobs.list() if j["kind"] == "sync" and j["options"].get("remote") == x["id"]]
        if used:
            raise HTTPError(409, f"a sync job of datastore {used[0]['datastore']} uses this server", "conflict")
        db.execute("DELETE FROM remotes WHERE id=?", (x["id"],))
        ctx.audit(req, "remote.delete", x["name"])
        return json_response({"ok": True})

    # -- disks, transfers, overview -------------------------------------------------------------------------
    @handler
    async def disks(req: Request) -> Response:
        devs = await ctx.run(hardware.block_devices)
        out = [d for d in devs if d.get("type") == "disk" and not d.get("name", "").startswith(("zram", "loop"))]
        for d in out:
            try:
                d["check"] = await ctx.run(ctx.agent.call, "storage.disk_check", dev=d["name"])
            except Exception as e:  # noqa: BLE001
                d["check"] = {"in_use": True, "reasons": [f"cannot verify disk usage: {e}"], "existing_data": []}
        return json_response(out)

    @handler
    async def disk_smart(req: Request) -> Response:
        dev = v.string(req.params["dev"], "device", 3, 16, v.RE_DEVNAME)
        return json_response(await ctx.run(ctx.agent.call, "storage.smart", timeout=40, dev=dev))

    @handler
    async def transfers(req: Request) -> Response:
        """Backups being written and read now."""
        rows = db.all("SELECT * FROM datastores ORDER BY name")

        def run():
            out = []
            for d in rows:
                ds = store.Datastore(d["name"], d["path"])
                if ds.is_present():
                    out += [{**s, "datastore": d["name"]} for s in ds.active_sessions()]
            return out
        return json_response(await ctx.run(run))

    @handler
    async def overview(req: Request) -> Response:
        """Numbers of the dashboard."""
        rows = db.all("SELECT * FROM datastores ORDER BY name")

        def run():
            since = time.time() - 14 * 86400
            days: dict = {}
            recent, stale = [], []
            for d in rows:
                ds = store.Datastore(d["name"], d["path"])
                if not ds.is_present():
                    continue
                for g in ds.groups():
                    snaps = ds.snapshots(*g)
                    if snaps and time.time() - snaps[-1]["epoch"] > 7 * 86400:
                        stale.append({"datastore": d["name"], "type": g[0], "id": g[1], "last": snaps[-1]["epoch"],
                                      "name": snaps[-1]["meta"].get("name") or g[1]})
                    for s in snaps:
                        if s["epoch"] < since:
                            continue
                        day = time.strftime("%Y-%m-%d", time.localtime(s["epoch"]))
                        x = days.setdefault(day, {"day": day, "backups": 0, "size": 0, "sent": 0})
                        x["backups"] += 1
                        x["size"] += s["size"]
                        x["sent"] += int((s.get("stats") or {}).get("sent") or 0)
                        recent.append({"datastore": d["name"], "type": g[0], "id": g[1], "time": s["time"], "epoch": s["epoch"],
                                       "name": s["meta"].get("name") or g[1], "size": s["size"], "stats": s.get("stats") or {}})
            recent.sort(key=lambda x: -x["epoch"])
            return {"days": sorted(days.values(), key=lambda x: x["day"]), "recent": recent[:12],
                    "stale": sorted(stale, key=lambda x: x["last"])[:20]}
        return json_response({**await ctx.run(run), "tokens": db.one("SELECT COUNT(*) AS n FROM tokens")["n"],
                              "failed": db.all("SELECT * FROM tasks WHERE state='error' AND created>? AND (kind LIKE 'lbtp.%' "
                                               "OR kind LIKE 'store.%') ORDER BY created DESC LIMIT 10",
                                               (time.time() - 3 * 86400,))})

    D = "/api/v1/datastores"
    G = D + "/{name}/groups/{type}/{id}"
    r.add("GET", D, ds_list, "datastore.view")
    r.add("POST", D, ds_create, "datastore.manage")
    r.add("GET", D + "/{name}", ds_get, "datastore.view")
    r.add("PATCH", D + "/{name}", ds_update, "datastore.manage")
    r.add("DELETE", D + "/{name}", ds_remove, "datastore.manage")
    r.add("GET", D + "/{name}/groups", groups, "datastore.view")
    r.add("PATCH", G, group_update, "backup.manage")
    r.add("DELETE", G, group_delete, "backup.manage")
    r.add("POST", G + "/prune", prune, "backup.manage")
    r.add("GET", G + "/snapshots", snapshots, "datastore.view")
    r.add("PATCH", G + "/snapshots/{time}", snapshot_update, "backup.manage")
    r.add("DELETE", G + "/snapshots/{time}", snapshot_delete, "backup.manage")
    r.add("POST", G + "/snapshots/{time}/verify", snapshot_verify, "jobs.manage")
    r.add("GET", "/api/v1/jobs", jobs_list, "datastore.view")
    r.add("POST", "/api/v1/jobs", job_create, "jobs.manage")
    r.add("PATCH", "/api/v1/jobs/{id}", job_update, "jobs.manage")
    r.add("DELETE", "/api/v1/jobs/{id}", job_delete, "jobs.manage")
    r.add("POST", "/api/v1/jobs/{id}/run", job_run, "jobs.manage")
    r.add("GET", "/api/v1/tokens", token_list, "access.manage")
    r.add("POST", "/api/v1/tokens", token_create, "access.manage")
    r.add("PATCH", "/api/v1/tokens/{id}", token_update, "access.manage")
    r.add("POST", "/api/v1/tokens/{id}/secret", token_secret, "access.manage")
    r.add("DELETE", "/api/v1/tokens/{id}", token_delete, "access.manage")
    r.add("GET", "/api/v1/lbtp", lbtp_info, "datastore.view")
    r.add("GET", "/api/v1/remotes", remote_list, "datastore.view")
    r.add("POST", "/api/v1/remotes", remote_create, "access.manage")
    r.add("PATCH", "/api/v1/remotes/{id}", remote_update, "access.manage")
    r.add("POST", "/api/v1/remotes/{id}/test", remote_test, "access.manage")
    r.add("DELETE", "/api/v1/remotes/{id}", remote_delete, "access.manage")
    r.add("GET", "/api/v1/disks", disks, "datastore.manage")
    r.add("GET", "/api/v1/disks/{dev}/smart", disk_smart, "datastore.manage")
    r.add("GET", "/api/v1/transfers", transfers, "datastore.view")
    r.add("GET", "/api/v1/overview", overview, "datastore.view")
