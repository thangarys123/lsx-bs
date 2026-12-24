# SPDX-License-Identifier: GPL-2.0-only
"""Host alarms (the ESXi predefined alarm set, evaluated every 30 s).

An alarm is identified by ``definition:object``. When its state changes (triggered, severity changed,
cleared) an event is written and every web client gets an ``alarm`` message. Thresholds are stored in the
database (meta key ``alarm_settings``); alarm messages also go to the journal, so remote syslog carries them.
An alarm can also send an e-mail (meta key ``alarm_email``: SMTP server, recipients, minimum severity), the
ESXi "send a notification email" alarm action.
"""
from __future__ import annotations

import json
import re
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Dict, List, Optional

from ..common import config, log, validate as v
from ..host import hardware
from ..store.datastore import Datastore
from . import tls
from .jobs import KIND_TEXT

LOG = log.get("lsxbs.alarms")

DEFINITIONS = {
    "datastore_usage": "Datastore usage",
    "datastore_state": "Datastore not available",
    "job_failed": "Job failed",
    "backup_damaged": "Damaged backup",
    "disk_health": "Disk health (SMART)",
    "lbtp_service": "Transfer service (LBTP)",
    "system_disk": "System disk usage",
    "host_cpu": "CPU usage",
    "host_memory": "Memory usage",
    "certificate": "Certificate expiration",
}
DEFAULT_SETTINGS = {
    "datastore_state": {"enabled": True},
    "job_failed": {"enabled": True},
    "backup_damaged": {"enabled": True},
    "disk_health": {"enabled": True},
    "lbtp_service": {"enabled": True},
    "system_disk": {"enabled": True, "warning": 80, "critical": 90},
    "host_cpu": {"enabled": True, "warning": 80, "critical": 90, "minutes": 5},
    "host_memory": {"enabled": True, "warning": 85, "critical": 95},
    "datastore_usage": {"enabled": True, "warning": 80, "critical": 90},
    "certificate": {"enabled": True, "warning_days": 30},
}


RE_EMAIL = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
EMAIL_DEFAULTS = {"enabled": False, "server": "", "port": 587, "security": "starttls", "username": "", "password": "",
                  "sender": "", "recipients": [], "min_severity": "warning", "on_clear": True}
SEV_RANK = {"info": 0, "warning": 1, "critical": 2}


def send_mail(cfg: dict, subject: str, body: str, timeout: int = 20) -> None:
    """One message over SMTP: plain / STARTTLS / implicit TLS, with the system CA store."""
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = cfg["sender"], ", ".join(cfg["recipients"]), subject
    msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid(domain="lsxbs.local")
    msg.set_content(body)
    tls = ssl.create_default_context()
    if cfg["security"] == "tls":
        smtp = smtplib.SMTP_SSL(cfg["server"], cfg["port"], timeout=timeout, context=tls)
    else:
        smtp = smtplib.SMTP(cfg["server"], cfg["port"], timeout=timeout)
    try:
        smtp.ehlo()
        if cfg["security"] == "starttls":
            smtp.starttls(context=tls)
            smtp.ehlo()
        if cfg["username"]:
            smtp.login(cfg["username"], cfg["password"])
        smtp.send_message(msg)
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001
            pass


class AlarmManager:
    def __init__(self, ctx):
        self.ctx = ctx
        self.active: Dict[str, dict] = {}
        self._smart: Dict[str, dict] = {}
        self._smart_time = 0.0

    # ------------------------------------------------------------------ settings
    def settings(self) -> dict:
        s = json.loads(json.dumps(DEFAULT_SETTINGS))
        try:
            stored = json.loads(self.ctx.db.get_meta("alarm_settings", "{}") or "{}")
        except ValueError:
            stored = {}
        for k, val in stored.items():
            if k in s and isinstance(val, dict):
                s[k].update({kk: vv for kk, vv in val.items() if kk in s[k] and isinstance(vv, type(s[k][kk]))})
        return s

    def save_settings(self, new: dict) -> dict:
        cur = self.settings()
        for k, val in (new or {}).items():
            if k not in cur or not isinstance(val, dict):
                continue
            for kk, vv in val.items():
                if kk not in cur[k]:
                    continue
                if kk == "enabled":
                    cur[k][kk] = bool(vv)
                elif isinstance(vv, int) and not isinstance(vv, bool) and 1 <= vv <= (365 if kk.endswith("days") else 100
                                                                                       if kk != "minutes" else 60):
                    cur[k][kk] = vv
        for k in ("host_cpu", "host_memory", "datastore_usage", "system_disk"):
            if cur[k]["warning"] > cur[k]["critical"]:
                cur[k]["warning"] = cur[k]["critical"]
        self.ctx.db.set_meta("alarm_settings", json.dumps(cur))
        return cur

    # ------------------------------------------------------------------ e-mail action
    def email_config(self) -> dict:
        cfg = dict(EMAIL_DEFAULTS)
        try:
            stored = json.loads(self.ctx.db.get_meta("alarm_email", "{}") or "{}")
        except ValueError:
            stored = {}
        cfg.update({k: val for k, val in stored.items() if k in cfg})
        return cfg

    def email_settings(self) -> dict:
        cfg = self.email_config()
        pw = cfg.pop("password")
        return {**cfg, "password_set": bool(pw)}

    def save_email(self, b: dict) -> dict:
        cur = self.email_config()
        new = {"enabled": v.boolean(b.get("enabled", cur["enabled"]), "enabled"),
               "server": v.host_or_ip(b["server"], "server") if b.get("server") else "",
               "port": v.integer(b.get("port", cur["port"]), "port", 1, 65535),
               "security": v.choice(b.get("security", cur["security"]), "security", ("none", "starttls", "tls")),
               "username": v.string(b.get("username") or "", "username", 0, 254, re.compile(r"^[^\s\x00-\x1f]*$")),
               "sender": v.string(b.get("sender") or "", "sender", 0, 254, RE_EMAIL) if b.get("sender") else "",
               "recipients": v.list_of(b.get("recipients") or [], "recipients",
                                       lambda x, f: v.string(x, f, 3, 254, RE_EMAIL), 10),
               "min_severity": v.choice(b.get("min_severity", cur["min_severity"]), "min_severity", ("warning", "critical")),
               "on_clear": v.boolean(b.get("on_clear", cur["on_clear"]), "on_clear")}
        if b.get("password") == "" or not new["username"]:
            new["password"] = ""
        elif b.get("password"):
            new["password"] = v.string(b["password"], "password", 1, 256)
        else:
            new["password"] = cur["password"]
        if new["enabled"]:
            for k in ("server", "sender"):
                if not new[k]:
                    raise v.ValidationError(k, "required for e-mail notifications")
            if not new["recipients"]:
                raise v.ValidationError("recipients", "add at least one recipient")
        self.ctx.db.set_meta("alarm_email", json.dumps(new))
        return self.email_settings()

    def send_test(self) -> None:
        cfg = self.email_config()
        if not (cfg["server"] and cfg["sender"] and cfg["recipients"]):
            raise v.ValidationError("server", "save the SMTP server, sender and recipients first")
        send_mail(cfg, f"[LSX-BS {hardware.hostname()}] Test message",
                  f"This is a test message from the backup server {hardware.hostname()}.\n"
                  "Alarm notifications will be sent to this address.\n")

    @staticmethod
    def mail_text(alarm: dict, state: str, host: str) -> tuple:
        what = "Cleared" if state == "cleared" else alarm["severity"].capitalize()
        subject = f"[LSX-BS {host}] {what}: {alarm['name']}"
        body = (f"Host: {host}\nAlarm: {alarm['name']}\nObject: {alarm['object']}\n"
                f"State: {what}\nTime: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}\n\n{alarm['message']}\n")
        return subject, body

    def wants_mail(self, cfg: dict, alarm: dict, state: str) -> bool:
        if not cfg["enabled"] or not cfg["recipients"]:
            return False
        if state == "cleared" and not cfg["on_clear"]:
            return False
        return SEV_RANK.get(alarm["severity"], 0) >= SEV_RANK[cfg["min_severity"]]

    def _notify(self, alarm: dict, state: str) -> None:
        """Send the alarm e-mail in the background (never delays the evaluation)."""
        cfg = self.email_config()
        if not self.wants_mail(cfg, alarm, state):
            return
        host = hardware.hostname()
        subject, body = self.mail_text(alarm, state, host)

        def run():
            try:
                send_mail(cfg, subject, body)
            except Exception as e:  # noqa: BLE001
                LOG.warning("alarm e-mail to %s failed: %s", ", ".join(cfg["recipients"]), e)
                self.ctx.bus.event("warning", "alarm", f"Alarm e-mail could not be sent: {e}", "host", host)
        threading.Thread(target=run, name="alarm-mail", daemon=True).start()

    # ------------------------------------------------------------------ evaluation
    def list(self) -> List[dict]:
        return sorted(self.active.values(), key=lambda a: (a["severity"] != "critical", -a["since"]))

    @staticmethod
    def _level(value: float, cfg: dict) -> Optional[str]:
        if value >= cfg["critical"]:
            return "critical"
        if value >= cfg["warning"]:
            return "warning"
        return None

    def evaluate(self) -> None:
        st = self.settings()
        found: Dict[str, dict] = {}

        def hit(defn: str, obj: str, severity: str, message: str, target: str = "host"):
            found[f"{defn}:{obj}"] = {"definition": defn, "name": DEFINITIONS[defn], "object": obj,
                                      "severity": severity, "message": message, "target": target}
        now = time.time()
        # host CPU / memory (averages over the window)
        hist = self.ctx.sampler.series(now - 60 * st["host_cpu"]["minutes"])
        if st["host_cpu"]["enabled"] and len(hist) >= 5:
            avg = sum(h["cpu"] for h in hist) / len(hist)
            lvl = self._level(avg, st["host_cpu"])
            if lvl:
                hit("host_cpu", "host", lvl, f"Host CPU usage {avg:.0f}% over {st['host_cpu']['minutes']} min")
        last = hist[-1] if hist else None
        if st["host_memory"]["enabled"] and last:
            lvl = self._level(last["mem"], st["host_memory"])
            if lvl:
                hit("host_memory", "host", lvl, f"Host memory usage {last['mem']:.0f}%")
        self._storage(st, now, hit)
        # certificate
        if st["certificate"]["enabled"]:
            ci = tls.info()
            if ci.get("present") and ci.get("not_after"):
                days = (ci["not_after"] - now) / 86400
                if days < 0:
                    hit("certificate", "host", "critical", "The certificate has expired")
                elif days < st["certificate"]["warning_days"]:
                    hit("certificate", "host", "warning", f"The certificate expires in {days:.0f} days; hosts pin its fingerprint, see Administration > Certificate")
        self._apply(found, now)

    def _storage(self, st: dict, now: float, hit) -> None:
        import shutil
        import socket
        for d in self.ctx.db.all("SELECT * FROM datastores"):
            u = Datastore(d["name"], d["path"]).usage()
            ref = f"ds:{d['name']}"
            if not u["available"]:
                if st["datastore_state"]["enabled"] and not d["maintenance"]:
                    hit("datastore_state", ref, "critical", f"Datastore {d['name']} is not available (disk or share not mounted)", ref)
                continue
            used = 100.0 * u["used"] / u["capacity"] if u["capacity"] else 0
            lvl = self._level(used, st["datastore_usage"])
            if st["datastore_usage"]["enabled"] and lvl:
                hit("datastore_usage", ref, lvl, f"Datastore {d['name']} is {used:.0f}% full", ref)
        for j in self.ctx.db.all("SELECT * FROM jobs WHERE enabled=1 AND last_state IN ('error','damaged')"):
            what = "backup_damaged" if j["last_state"] == "damaged" else "job_failed"
            if st[what]["enabled"]:
                hit(what, f"job:{j['id']}", "critical" if what == "backup_damaged" else "warning",
                    f"{KIND_TEXT[j['kind']]} of datastore {j['datastore']}: {j['last_message']}", f"ds:{j['datastore']}")
        # the transfer service answers on its port
        if st["lbtp_service"]["enabled"] and now - hardware.boot_time() > 180:
            try:
                socket.create_connection(("127.0.0.1", self.ctx.cfg["lbtp_port"]), 3).close()
            except OSError as e:
                hit("lbtp_service", "host", "critical", f"The transfer service does not accept connections ({e}); hosts cannot back up")
        # SMART, read every 30 minutes
        if st["disk_health"]["enabled"]:
            if now - self._smart_time > 1800:
                self._smart_time = now
                found = {}
                try:
                    for b in hardware.block_devices():
                        n = b.get("name", "")
                        if b.get("type") == "disk" and not n.startswith(("zram", "loop", "sr", "md")):
                            found[n] = self.ctx.agent.call("storage.smart", timeout=40, dev=n)
                except Exception as e:  # noqa: BLE001 - the agent is restarting
                    LOG.warning("reading SMART data failed: %s", e)
                self._smart = found
            for n, s in self._smart.items():
                bad = [a["name"] for a in s.get("attributes", []) if a.get("failing")]
                nv = s.get("nvme") or {}
                if s.get("passed") is False:
                    hit("disk_health", f"disk:{n}", "critical", f"Disk {n} ({s.get('model') or 'unknown'}) reports that it is failing")
                elif bad:
                    hit("disk_health", f"disk:{n}", "warning", f"Disk {n}: SMART attribute {', '.join(bad[:4])} below its threshold")
                elif nv.get("critical_warning") or (nv.get("percentage_used") or 0) >= 100:
                    hit("disk_health", f"disk:{n}", "warning", f"Disk {n}: NVMe wear or critical warning")
        if st["system_disk"]["enabled"]:
            try:
                du = shutil.disk_usage(str(config.STATE_DIR))
                used = 100.0 * du.used / du.total if du.total else 0
                lvl = self._level(used, st["system_disk"])
                if lvl:
                    hit("system_disk", "host", lvl, f"The system disk is {used:.0f}% full")
            except OSError:
                pass

    def _apply(self, found: Dict[str, dict], now: float) -> None:
        changed = False
        for key, a in found.items():
            old = self.active.get(key)
            if old and old["severity"] == a["severity"]:
                old["message"] = a["message"]
                continue
            self.active[key] = {**a, "id": key, "since": old["since"] if old else now, "acknowledged": False}
            sev = "error" if a["severity"] == "critical" else ("warning" if a["severity"] == "warning" else "info")
            self.ctx.bus.event(sev, "alarm", f"Alarm '{a['name']}' {a['severity']}: {a['message']}", a["target"], a["object"])
            LOG.warning("alarm %s %s: %s", a["name"], a["severity"], a["message"])
            self._notify(a, "triggered")
            changed = True
        for key in [k for k in self.active if k not in found]:
            a = self.active.pop(key)
            self.ctx.bus.event("info", "alarm", f"Alarm '{a['name']}' cleared: {a['message']}", a["target"], a["object"])
            self._notify(a, "cleared")
            changed = True
        if changed:
            self.ctx.bus.broadcast("alarm", {"alarms": self.list()})

    def acknowledge(self, key: str, user: str) -> dict:
        a = self.active.get(key)
        if not a:
            raise KeyError(key)
        a["acknowledged"], a["acknowledged_by"] = True, user
        self.ctx.bus.broadcast("alarm", {"alarms": self.list()})
        return a
