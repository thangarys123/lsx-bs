# SPDX-License-Identifier: GPL-2.0-only
"""Unit tests that need no root and no network beyond 127.0.0.1 (backups themselves: tests/test_backup.py).

    python tests/test_units.py
"""
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "build"))
os.environ.setdefault("LSXBS_DEV", "1")
os.environ.setdefault("LSXBS_DEV_ROOT", tempfile.mkdtemp(prefix="lsxbs-test-"))

from lsxbs.common import db as dbmod  # noqa: E402
from lsxbs.common import proc  # noqa: E402
from lsxbs.common import validate as v  # noqa: E402


class ApplianceTest(unittest.TestCase):
    def test_no_hypervisor_programs(self):
        for p in proc.ALLOWED:
            self.assertNotRegex(p, r"virsh|qemu|lxc|swtpm|pvcreate", p)
        self.assertEqual(proc.TTY_ALLOWED, set())

    def test_toolcheck_covers_subprocess_calls(self):
        import toolcheck
        names = {Path(p).name for p in proc.ALLOWED}
        self.assertFalse(names - set(toolcheck.REQUIRED), names - set(toolcheck.REQUIRED))

    def test_packages(self):
        pk = json.loads((ROOT / "build/packages.json").read_text())
        self.assertFalse([p for p in pk["packages"] if re.match(r"qemu|libvirt|lxc|swtpm|edk2", p)])
        self.assertFalse(any("cockpit" in p or "webmin" in p for p in pk["packages"]))
        self.assertLessEqual({"smartmontools", "nfs-utils", "lvm2", "xfsprogs", "e2fsprogs", "parted"}, set(pk["packages"]))

    def test_transfer_service_is_installed(self):
        """A service needs its launcher, its unit, the install script, the firewall port and the restart after an update."""
        from lsxbs.common import config
        from lsxbs.host import updater
        inst = (ROOT / "packaging/install-lsxbs.sh").read_text(encoding="utf-8")
        loop = re.search(r"for b in ([a-z ]+);", inst).group(1).split()
        for b in loop:
            self.assertTrue((ROOT / f"packaging/bin/lsxbs-{b}").is_file(), b)
        self.assertIn("lbtp", loop)
        enable = next(x for x in inst.splitlines() if x.startswith("systemctl enable"))
        for u in updater.RESTART_UNITS:
            self.assertIn(u, enable)
            self.assertTrue((ROOT / "packaging/systemd" / u).is_file(), u)
        port = json.loads((ROOT / "packaging/etc/lsxbs.conf").read_text())["lbtp_port"]
        self.assertIn(f'port="{port}"', (ROOT / "packaging/etc/lsxbs-firewalld.xml").read_text())
        for ks in ("ks.cfg.in", "ks-text.cfg.in"):
            self.assertIn(f"{port}:tcp", (ROOT / "installer" / ks).read_text(encoding="utf-8"))
        for u in ("lsxbs-api.service", "lsxbs-lbtp.service"):
            paths = re.search(r"ReadWritePaths=(.*)", (ROOT / "packaging/systemd" / u).read_text()).group(1).split()
            self.assertLessEqual({"/lsxbs", "/var/lib/lsxbs"}, set(paths), u)


class DiskTest(unittest.TestCase):
    def test_mount_unit_names(self):
        """As systemd-escape --path --suffix=mount prints them."""
        from lsxbs.host.disks import mount_unit
        for path, unit in (("/lsxbs/datastores/main", "lsxbs-datastores-main.mount"),
                           ("/lsxbs/datastores/my-disk_1", r"lsxbs-datastores-my\x2ddisk_1.mount"),
                           ("/lsxbs/datastores/a.b", "lsxbs-datastores-a.b.mount")):
            self.assertEqual(mount_unit(path), unit)

    def test_mounted_by_systemd(self):
        """mount(8) in the agent's own mount namespace would hide the disk from the other services."""
        for p in ("/usr/bin/mount", "/usr/bin/umount"):
            self.assertNotIn(p, proc.ALLOWED)

    def test_failed_mount_leaves_no_fstab_line(self):
        from lsxbs.host import disks
        with tempfile.TemporaryDirectory() as d:
            fstab = Path(d, "fstab")
            fstab.write_text("UUID=1 / ext4 defaults 0 1\n")
            bad = subprocess.CompletedProcess([], 1, "wrong fs type", "failed")
            with unittest.mock.patch.object(disks, "FSTAB", fstab), unittest.mock.patch.object(disks.proc, "run", return_value=bad), \
                    unittest.mock.patch.object(disks.proc, "which", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "could not be mounted: wrong fs type"):
                    disks._mount("x", Path(d, "x"), "UUID=2 /x xfs defaults 0 0")
            self.assertEqual(fstab.read_text(), "UUID=1 / ext4 defaults 0 1\n")


class RpmProgress(unittest.TestCase):
    """The update progress bar reads dnf's own output while the Rocky Linux packages install."""

    DNF = """Rocky Linux 9 - BaseOS                          2.1 MB/s | 2.4 MB     00:01
Dependencies resolved.
Transaction Summary
Upgrade  2 Packages
Total download size: 3.1 M
Downloading Packages:
(1/2): libcurl-7.76.1-44.el9_9.1.x86_64.rpm     1.5 MB/s | 284 kB     00:00
(2/2): kernel-core-5.14.0-741.29.1.el9_9.x86_64  12 MB/s |  20 MB     00:01
Running transaction check
Running transaction
  Preparing        :                                                        1/1
  Upgrading        : libcurl-7.76.1-44.el9_9.1.x86_64                       1/4
  Upgrading        : kernel-core-5.14.0-741.29.1.el9_9.x86_64               2/4
  Running scriptlet: kernel-core-5.14.0-741.29.1.el9_9.x86_64               2/4
  Cleanup          : libcurl-7.76.1-44.el9_9.x86_64                         3/4
  Cleanup          : kernel-core-5.14.0-741.28.1.el9_9.x86_64               4/4
  Verifying        : libcurl-7.76.1-44.el9_9.1.x86_64                       1/4
  Verifying        : kernel-core-5.14.0-741.29.1.el9_9.x86_64               4/4
Complete!"""

    def test_tracker_follows_dnf(self):
        from lsxbs.host import rpms
        t = rpms._Tracker(1)
        seen = []
        for line in self.DNF.splitlines():
            t.line(line)
            seen.append((rpms.progress()["percent"], rpms.progress()["phase"]))
        pcts = [p for p, _ in seen]
        self.assertEqual(pcts, sorted(pcts))                      # never goes back
        self.assertIn((25, "downloading"), seen)                  # 1 of 2 downloaded: 5 + 40/2
        self.assertIn((45, "downloading"), seen)
        self.assertIn((56, "installing"), seen)                   # 1 of 4 transaction steps
        self.assertEqual(seen[-2], (99, "verifying"))             # 100 only when dnf has finished
        p = rpms.progress()
        self.assertEqual((p["done"], p["total"]), (4, 4))

    def test_two_runs_share_the_bar(self):
        from lsxbs.host import rpms
        t = rpms._Tracker(2)                                      # dnf install, then dnf upgrade
        t.line("(2/2): htop-3.3.0-1.el9.x86_64.rpm  1 MB/s | 100 kB  00:00")
        self.assertEqual(rpms.progress()["percent"], 22)          # 45 % of the first half
        t.run += 1
        t.line("  Verifying        : x-1-1.el9.x86_64        3/3")
        self.assertEqual(rpms.progress()["percent"], 99)

    def test_upgrade_uses_streamed_dnf(self):
        from lsxbs.host import rpms
        calls = []

        def fake_stream(argv, on_line, timeout, unbuffered_python):
            calls.append((argv, unbuffered_python))
            for line in self.DNF.splitlines():
                on_line(line)
            return 0
        st = {"pending": [{"name": "libcurl", "arch": "x86_64", "evr": "7.76.1-44.el9_9.1", "installed": "7.76.1-44.el9_9"}],
              "count": 1, "missing": [], "kernel": None, "kernel_state": {"restart_needed": False}}
        done = {**st, "pending": [], "count": 0}
        with unittest.mock.patch.object(rpms.proc, "stream", fake_stream), \
                unittest.mock.patch.object(rpms, "status", side_effect=[st, done]):
            r = rpms.upgrade([], [])
        self.assertEqual(r["upgraded"], 1)
        self.assertEqual(calls[0][0][:3], ["/usr/bin/dnf", "-y", "--refresh"])
        self.assertNotIn("-q", calls[0][0])
        self.assertTrue(calls[0][1])
        p = rpms.progress()
        self.assertEqual((p["running"], p["percent"]), (False, 100))

    def test_stream_lines_and_errors(self):
        from lsxbs.common import proc
        exe = sys.executable
        with unittest.mock.patch.object(proc, "ALLOWED", {exe}):
            got = []
            proc.stream([exe, "-c", "print('a'); print('b')"], got.append, timeout=30)
            self.assertEqual(got, ["a", "b"])
            with self.assertRaises(proc.CommandError) as cm:
                proc.stream([exe, "-c", "import sys; sys.stderr.write('boom'); sys.exit(3)"], got.append, timeout=30)
            self.assertIn("boom", str(cm.exception))
            with self.assertRaises(proc.CommandError) as cm:
                proc.stream([exe, "-c", "import time; time.sleep(30)"], got.append, timeout=1)
            self.assertIn("killed after", str(cm.exception))
        with self.assertRaises(PermissionError):
            proc.stream(["/bin/sh", "-c", "true"], got.append)


class HttpBodyLeftOnConnection(unittest.TestCase):
    """A request answered without reading its body must close the connection: the body bytes would otherwise
    be read as the next request on it (a desync a cross-site page could use)."""

    def _exchange(self, raw: bytes, max_body: int = 1024):
        import asyncio
        import tempfile as _tf
        from pathlib import Path as _P
        from lsxbs.api import httpd
        seen = []
        router = httpd.Router()

        async def echo(req):
            seen.append(req.path)
            return httpd.json_response({"ok": True})
        router.add("POST", "/api/v1/echo", echo, auth=False, csrf=False, max_body=max_body)
        router.add("GET", "/api/v1/probe", echo, auth=False, csrf=False)

        async def before(req, route):
            return None
        srv_obj = httpd.HTTPServer(router, _P(_tf.mkdtemp()), before)

        async def main():
            srv = await asyncio.start_server(srv_obj.handle_connection, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(raw)
            await w.drain()
            data = await asyncio.wait_for(r.read(), 10)      # until the server closes the connection
            w.close()
            srv.close()
            await srv.wait_closed()
            return data
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(main()), seen
        finally:
            loop.close()

    def _post(self, path: bytes, body: bytes) -> bytes:
        return (b"POST " + path + b" HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(body) + body)

    inner = b"GET /api/v1/probe HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"

    def test_refused_bodies_close_the_connection(self):
        for path, max_body in ((b"/api/v1/nope", 1024), (b"/index.html", 1024), (b"/api/v1/echo", 10)):
            with self.subTest(path=path):
                data, seen = self._exchange(self._post(path, self.inner), max_body)
                self.assertEqual(data.count(b"HTTP/1.1 "), 1, data)
                self.assertIn(b"Connection: close", data)
                self.assertNotIn("/api/v1/probe", seen)

    def test_read_body_keeps_the_connection(self):
        data, seen = self._exchange(self._post(b"/api/v1/echo", b"{}") + self.inner)
        self.assertEqual(data.count(b"HTTP/1.1 200"), 2, data)
        self.assertEqual(seen, ["/api/v1/echo", "/api/v1/probe"])



class UpdateChannel(unittest.TestCase):
    """Release / beta (Manage > Update): which manifest is offered, and what stays on the host."""

    def setUp(self):
        import tempfile
        from unittest import mock
        import urllib.error
        from lsxbs.host import update
        self.u = update
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = {}
        self.web = {update.UPDATE_URL: self.rel("5.0.0", "20261201-1000")}
        self.asked = []

        def fetch(url):
            self.asked.append(url)
            m = self.web.get(url)
            if isinstance(m, Exception):
                raise m
            if m is None:
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
            return m
        for name, new in (("CHANNEL_FILE", Path(tmp.name) / "update-channel.json"), ("CACHE_FILE", Path(tmp.name) / "c.json"),
                          ("INSTALL_FILE", Path(tmp.name) / "install.json"), ("HISTORY_FILE", Path(tmp.name) / "h.json"),
                          ("__version__", "5.0.0"), ("__build__", "20261201-1000"), ("_fetch", fetch)):
            p = mock.patch.object(update, name, new)
            p.start()
            self.addCleanup(p.stop)
        d = update.is_newer.__defaults__                  # bound to the running version when the module was loaded
        update.is_newer.__defaults__ = ("5.0.0", "20261201-1000")
        self.addCleanup(setattr, update.is_newer, "__defaults__", d)
        p = mock.patch.object(update.config, "load", lambda: self.cfg)
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def rel(version, build):
        from lsxbs import PRODUCT
        return {"product": PRODUCT, "version": version, "build": build, "changes": [{"version": version, "build": build, "text": "New."}],
                "package": {"url": f"https://x.example/lsx-bs-update-{version}.tar.gz", "sha256": "a" * 64, "size": 10}}

    def test_release_channel_never_asks_for_betas(self):
        self.web[self.u.BETA_URL] = self.rel("5.1.0", "20261210-1000")
        st = self.u.check()
        self.assertEqual((st["channel"], st["available"], self.asked), ("release", False, [self.u.UPDATE_URL]))

    def test_beta_takes_the_newer_one(self):
        self.u.set_channel("beta")
        self.assertEqual(self.u.check()["latest"]["channel"], "release")         # no beta published: 404 is no error
        self.assertIsNone(self.u.status()["error"])
        self.web[self.u.BETA_URL] = self.rel("5.1.0", "20261210-1000")
        st = self.u.check()
        self.assertEqual((st["latest"]["version"], st["latest"]["channel"], st["installable"]), ("5.1.0", "beta", True))
        self.web[self.u.UPDATE_URL] = self.rel("5.1.0", "20261212-1000")         # the final release: later build
        self.assertEqual(self.u.check()["latest"]["channel"], "release")
        self.web[self.u.BETA_URL] = self.rel("4.9.0", "20261220-1000")           # an old beta is never offered
        self.assertEqual(self.u.check()["latest"]["build"], "20261212-1000")
        self.web[self.u.BETA_URL] = OSError("timed out")                         # any other failure is shown
        st = self.u.check()
        self.assertEqual((st["error"], st["available"]), ("timed out", False))

    def test_back_to_release_keeps_the_installed_beta(self):
        self.u.set_channel("beta")
        self.u.INSTALL_FILE.write_text(json.dumps({"version": "5.0.0", "build": "20261201-1000", "channel": "beta", "installed": 1}))
        self.web[self.u.UPDATE_URL] = self.rel("4.8.0", "20261101-1000")
        self.u.set_channel("release")
        st = self.u.check()
        self.assertEqual((st["channel"], st["available"], st["beta_installed"]), ("release", False, True))
        self.web[self.u.UPDATE_URL] = self.rel("5.0.0", "20261203-1000")         # same version, later build
        st = self.u.check()
        self.assertTrue(st["available"])
        self.assertEqual([c["version"] for c in st["changes"]], ["5.0.0"])
        self.web[self.u.UPDATE_URL] = self.rel("5.0.0", "20261201-1000")         # the beta itself was released
        st = self.u.check()
        self.assertEqual((st["available"], st["beta_installed"]), (False, False))

    def test_own_source_has_no_channels(self):
        self.u.set_channel("beta")
        self.cfg["update_url"] = "https://mirror.example/latest.json"
        self.assertEqual((self.u.channel(), self.u.channel_selectable()), ("release", False))
        with self.assertRaises(self.u.UpdateError):
            self.u.set_channel("beta")
        self.cfg.clear()
        with self.assertRaises(self.u.UpdateError):
            self.u.set_channel("nightly")
        self.u.CHANNEL_FILE.write_text("broken")
        self.assertEqual(self.u.channel(), "release")

    def test_build_manifest_is_accepted(self):
        sys.path.insert(0, str(ROOT / "build"))
        import manifest
        m = manifest.manifest()
        self.assertEqual(m["product"], "LSX-VE Backup Server")
        for name in (m["product"], "LSX-BS"):
            self.assertEqual(self.u.parse_manifest(dict(m, product=name))["version"], m["version"])
        with self.assertRaises(self.u.UpdateError):
            self.u.parse_manifest(dict(m, product="LSX-VE"))

    def test_publish_version_numbers(self):
        sys.path.insert(0, str(ROOT / "build"))
        import publish
        publish.check_number("1.7.0", True)
        publish.check_number("1.7.1", False)
        for version, release in (("1.7.1", True), ("1.7.0", False)):
            with self.assertRaises(SystemExit):
                publish.check_number(version, release)

    def test_publish_beta_manifest(self):
        sys.path.insert(0, str(ROOT / "build"))
        import manifest
        import publish
        m = dict(self.rel("5.1.0", "20261210-1000"))
        m["package"] = dict(m["package"], url=f"{manifest.RAW}/lsx-bs-update-5.1.0.tar.gz")
        b = publish.beta_manifest(m)
        self.assertEqual(b["package"]["url"].rsplit("/", 1)[0], self.u.BETA_URL.rsplit("/", 1)[0])
        self.assertEqual(self.u.parse_manifest(b)["package"]["file"], "lsx-bs-update-5.1.0.tar.gz")
        self.assertEqual(m["package"]["url"].rsplit("/", 1)[0], manifest.RAW)      # the release manifest is not touched


class BootTitle(unittest.TestCase):
    """The boot menu says LSX-BS after a kernel update too (kernel-install names new entries after Rocky Linux)."""

    def test_titles(self):
        import shutil
        import subprocess
        import tempfile
        sh = shutil.which("sh")
        if not sh:
            self.skipTest("no POSIX shell")
        with tempfile.TemporaryDirectory() as d:
            e = Path(d) / "entries"
            e.mkdir()
            rel = Path(d) / "release"
            rel.write_bytes(b'LSXBS_VERSION="1.0.0"\n')
            tail = b"version 5.14.0\nlinux /vmlinuz\noptions root=UUID=1 quiet\n"
            titles = {"new": b"Rocky Linux (5.14.0-741.37.1.el9_9.x86_64) 9.9 (Blue Onyx)",
                      "old": b"LSX-BS 0.9.0 (5.14.0-741.22.1.el9_9.x86_64) 9.9 (Blue Onyx)",
                      "rescue": b"LSX-BS 0.9.0 (0-rescue-9d40) 9.9 (Blue Onyx)",
                      "other": b"Debian (6.1)"}
            for n, x in titles.items():
                (e / f"{n}.conf").write_bytes(b"title " + x + b"\n" + tail)
            env = {**os.environ, "LSXBS_BLS_DIR": e.as_posix(), "LSXBS_RELEASE_FILE": rel.as_posix()}
            for _ in range(2):                                          # the second run changes nothing
                subprocess.run([sh, str(ROOT / "packaging" / "bin" / "lsxbs-boot-title")], env=env, check=True)
                got = {n: (e / f"{n}.conf").read_bytes().replace(b"\r", b"") for n in titles}
                self.assertEqual(got["new"], b"title LSX-BS 1.0.0 (5.14.0-741.37.1.el9_9.x86_64) 9.9 (Blue Onyx)\n" + tail)
                self.assertEqual(got["old"], b"title LSX-BS 1.0.0 (5.14.0-741.22.1.el9_9.x86_64) 9.9 (Blue Onyx)\n" + tail)
                self.assertEqual(got["rescue"], b"title LSX-BS 1.0.0 (0-rescue-9d40) 9.9 (Blue Onyx)\n" + tail)
                self.assertEqual(got["other"], b"title Debian (6.1)\n" + tail)

    def test_installed(self):
        inst = (ROOT / "packaging" / "install-lsxbs.sh").read_text(encoding="utf-8")
        self.assertIn("/usr/lib/kernel/install.d/95-lsxbs-title.install", inst)
        self.assertLess(inst.index("> /etc/lsxbs-release"), inst.index("/usr/libexec/lsxbs/lsxbs-boot-title ||"))
        for f in ("bin/lsxbs-boot-title", "grub/95-lsxbs-title.install"):
            self.assertNotIn(b"\r", (ROOT / "packaging" / f).read_bytes())


if __name__ == "__main__":
    unittest.main(verbosity=1)
