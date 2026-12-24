# SPDX-License-Identifier: GPL-2.0-only
"""Runs lsxbs-api and lsxbs-lbtp as separate processes (development mode) and uses them as a browser and a host do.
Run: python tests/smoke_api.py"""
import http.cookiejar
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from lsxbs.lbtp import protocol as p  # noqa: E402

PORT, LBTP = 8455, 8456
tmp = tempfile.mkdtemp(prefix="lsxbs-smoke-")
PW, PW2 = "Dev-Passw0rd!", "Dev-Passw0rd!2"
env = {**os.environ, "LSXBS_DEV": "1", "LSXBS_DEV_ROOT": tmp, "LSXBS_DEV_PORT": str(PORT), "LSXBS_DEV_LBTP_PORT": str(LBTP),
       "LSXBS_DEV_ADMIN_PASSWORD": PW, "PYTHONPATH": str(ROOT / "src"), "PYTHONIOENCODING": "utf-8"}
fails = 0


def check(what, ok, extra=""):
    global fails
    fails += not ok
    print(("ok    " if ok else "FAIL  ") + what + (f"  {extra}" if not ok else ""))


jar = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
csrf = ""


def api(method, path, body=None, expect=None):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/v1{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else (b"{}" if method != "GET" else None),
                                 headers={"Content-Type": "application/json", "X-CSRF-Token": csrf, "Origin": f"http://127.0.0.1:{PORT}"})
    try:
        with op.open(req, timeout=30) as r:
            code, data = r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        code, data = e.code, json.loads(e.read() or b"null")
    if expect:
        check(f"{method} {path} -> {expect}", code == expect, f"{code} {data}")
    return data


def wait_task(t, state="success"):
    end = time.time() + 40
    while time.time() < end:
        x = api("GET", f"/tasks/{t['id']}")
        if x["state"] in ("success", "error"):
            check(f"task {x['description']}: {state}", x["state"] == state, x["message"])
            return x
        time.sleep(0.1)
    check(f"task {t.get('description')} ended", False)


log = open(os.path.join(tmp, "out.log"), "wb")
# the certificate (the services create it with /usr/bin/openssl on the appliance)
tls = Path(tmp, "etc", "tls")
tls.mkdir(parents=True)
subprocess.run([shutil.which("openssl") or "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout",
                str(tls / "lsxbs.key"), "-out", str(tls / "lsxbs.crt"), "-subj", "/CN=lsxbs"], check=True, capture_output=True)
procs = [subprocess.Popen([sys.executable, "-m", m], env=env, stdout=log, stderr=log) for m in ("lsxbs.api.app", "lsxbs.lbtp.server")]
try:
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/v1/public/info", timeout=2).read()
            break
        except OSError:
            time.sleep(0.1)
    csrf = api("POST", "/auth/login", {"username": "admin", "password": PW}, 200)["csrf"]
    api("GET", "/datastores", expect=403)
    api("POST", "/auth/password", {"current_password": PW, "new_password": PW2}, 200)
    check("no datastore yet", api("GET", "/datastores", expect=200) == [])
    api("POST", "/datastores", {"name": "../x"}, 422)
    wait_task(api("POST", "/datastores", {"name": "main", "comment": "first"}, 202))
    api("POST", "/datastores", {"name": "main"}, 409)
    d = api("GET", "/datastores/main", expect=200)
    check("default jobs", sorted(j["kind"] for j in d["jobs"]) == ["gc", "verify"] and d["available"] and d["capacity"] > 0, d)
    tok = api("POST", "/tokens", {"name": "esx1", "datastore": "main", "rights": "prune"}, 201)
    api("POST", "/tokens", {"name": "esx1", "datastore": "main"}, 409)
    api("POST", "/tokens", {"name": "esx2", "datastore": "nope"}, 404)
    info = p.parse_uri(tok["key"])
    check("connection key", info["token"] == "esx1" and info["port"] == LBTP and info["datastore"] == "main", tok)
    check("the secret is not listed", "secret" not in json.dumps(api("GET", "/tokens")))

    for _ in range(50):
        try:
            c = p.Client(info["address"] if info["address"] != "localhost" else "127.0.0.1", LBTP, info["fingerprint"], "esx1", info["secret"], "smoke")
            break
        except p.LbtpError as e:
            if e.code != "connection":
                raise
            info["address"] = "127.0.0.1"
            time.sleep(0.2)
    rnd = random.Random(3)
    data = [rnd.randbytes(p.CHUNK_SIZE) for _ in range(4)]
    now = time.time()
    for ago, dd in ((7200, data), (3600, data[:3] + [p.CHUNK_SIZE])):
        w = p.BackupWriter(c, "main", "vm", "11111111-2222-3333-4444-555555555555",
                           time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now - ago)), {"name": "Web 01", "host": "ve1"})
        w.stream("disk-vda", "disk", dd)
        if ago == 7200:
            tr = api("GET", "/transfers", expect=200)
            check("running transfer is shown", len(tr) == 1 and tr[0]["name"] == "Web 01", tr)
        w.finish()
    g = api("GET", "/datastores/main/groups", expect=200)
    check("group listed", len(g) == 1 and g[0]["name"] == "Web 01" and g[0]["count"] == 2 and g[0]["owner"] == "esx1", g)
    G = f"/datastores/main/groups/vm/{g[0]['id']}"
    s = api("GET", G + "/snapshots", expect=200)
    check("newest first", s[0]["time"] > s[1]["time"] and s[0]["stats"]["new_chunks"] == 1, s)
    api("PATCH", f"{G}/snapshots/{s[1]['time']}", {"protected": True, "notes": "before the upgrade"}, 200)
    api("DELETE", f"{G}/snapshots/{s[1]['time']}", expect=409)
    plan = api("POST", G + "/prune", {"keep": {"last": 1}, "dry_run": True}, 200)["plan"]
    check("prune plan", [x["reason"] for x in plan] == ["last", "protected"], plan)
    wait_task(api("POST", f"{G}/snapshots/{s[0]['time']}/verify", {}, 202))
    check("verified", api("GET", G + "/snapshots")[0]["verify"]["state"] == "ok")
    api("PATCH", f"{G}/snapshots/{s[1]['time']}", {"protected": False}, 200)
    api("POST", G + "/prune", {"keep": {"last": 1}, "dry_run": False}, 200)
    check("one backup left", len(api("GET", G + "/snapshots")) == 1)
    jobs = api("GET", "/jobs", expect=200)
    gc = next(j for j in jobs if j["kind"] == "gc")
    wait_task(api("POST", f"/jobs/{gc['id']}/run", {}, 202))
    check("gc result", (api("GET", "/datastores/main")["gc"] or {}).get("chunks") == 4, api("GET", "/datastores/main")["gc"])
    api("POST", "/jobs", {"kind": "prune", "datastore": "main", "schedule": {"every": "day", "at": "04:00"}, "options": {}}, 422)
    j = api("POST", "/jobs", {"kind": "prune", "datastore": "main", "schedule": {"every": "week", "at": "04:00", "days": [5]},
                              "options": {"keep": {"daily": 7}}}, 201)
    check("next run", j["next_run"] > time.time() and "Sat at 04:00" in j["schedule_text"], j)
    api("PATCH", f"/jobs/{j['id']}", {"enabled": False}, 200)

    # sync into a second datastore of the same server through a remote
    wait_task(api("POST", "/datastores", {"name": "copy"}, 202))
    key = api("POST", "/tokens", {"name": "reader", "datastore": "main", "rights": "read"}, 201)["key"]
    api("POST", "/remotes", {"name": "bad", "key": "lbtp://x"}, 422)
    api("POST", "/remotes", {"name": "self", "key": re.sub(r"@.*:(\d+)/", r"@127.0.0.1:\1/", key)}, 201)
    rid = api("GET", "/remotes")[0]["id"]
    j = api("POST", "/jobs", {"kind": "sync", "datastore": "copy", "schedule": {"every": "never"}, "options": {"remote": rid}}, 201)
    wait_task(api("POST", f"/jobs/{j['id']}/run", {}, 202))
    check("synced", len(api("GET", "/datastores/copy/groups")) == 1)
    api("DELETE", f"/remotes/{rid}", expect=409)

    ov = api("GET", "/overview", expect=200)
    check("overview", ov["recent"] and ov["days"][-1]["backups"] == 2, ov)
    t = [x for x in api("GET", "/tasks") if x["kind"] == "lbtp.backup"]
    check("backups are tasks", len(t) == 2 and all(x["state"] == "success" for x in t), t)
    api("PATCH", "/datastores/main", {"maintenance": True}, 200)
    try:
        c.call("groups", datastore="main")
        check("maintenance refuses hosts", False)
    except p.LbtpError as e:
        check("maintenance refuses hosts", e.code == "conflict", e)
    c.close()
    tid = next(x["id"] for x in api("GET", "/tokens") if x["name"] == "esx1")
    api("PATCH", f"/tokens/{tid}", {"enabled": False}, 200)
    try:
        p.Client("127.0.0.1", LBTP, info["fingerprint"], "esx1", info["secret"])
        check("disabled token refused", False)
    except p.LbtpError as e:
        check("disabled token refused", e.code == "auth")
    for path in ("/host/summary", "/alarms", "/alarms/email", "/lbtp", "/users", "/roles", "/events", "/audit", "/host/update", "/disks"):
        api("GET", path, expect=200)
    time.sleep(0.5)
    api("DELETE", "/datastores/copy", expect=200)
    check("backups stay on the disk", Path(tmp, "datastores", "copy", "vm").is_dir())
    wait_task(api("POST", "/datastores", {"name": "copy"}, 202))
    check("datastore added again with its backups", len(api("GET", "/datastores/copy/groups")) == 1)
finally:
    for x in procs:
        x.terminate()
    for x in procs:
        x.wait(10)
    log.close()
    text = Path(tmp, "out.log").read_text(errors="replace")
    if "Traceback" in text or fails:
        print('\n'.join(x for x in text.splitlines() if '"info"' not in x)[-6000:])
    shutil.rmtree(tmp, ignore_errors=True)
print(f"{fails} failures")
sys.exit(bool(fails))
