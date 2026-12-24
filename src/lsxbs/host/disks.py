# SPDX-License-Identifier: GPL-2.0-only
"""Disks and NFS shares of the backup datastores (lsxbs-agent, root). Every datastore has its own directory or
mount point below /lsxbs/datastores, owned by the service account lsxbs."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Dict, List

from ..common import config, log, proc, validate as v

LOG = log.get("lsxbs.disks")
ROOT = config.DATASTORE_ROOT
FSTAB = Path("/etc/fstab")
SYSTEMCTL = "/usr/bin/systemctl"
MARKER = ".lsxbs-datastore"
RE_EXPORT = re.compile(r"^/[A-Za-z0-9._/@+-]{0,250}$")
RE_PART = re.compile(r"^[a-z]+[a-z0-9]{0,30}$")


def _lsblk_tree(dev: str) -> dict:
    cp = proc.run(["/usr/bin/lsblk", "-J", "-b", "-o", "NAME,PATH,TYPE,SIZE,FSTYPE,MOUNTPOINT,SERIAL,MODEL,RM",
                   f"/dev/{dev}"])
    data = json.loads(cp.stdout)["blockdevices"]
    if not data:
        raise v.ValidationError("device", "device not found")
    return data[0]


def _walk(node: dict):
    yield node
    for c in node.get("children", []) or []:
        yield from _walk(c)


def _pv_devices() -> Dict[str, str]:
    if not proc.which("/usr/sbin/pvs"):
        return {}
    cp = proc.run(["/usr/sbin/pvs", "--reportformat", "json", "-o", "pv_name,vg_name"], check=False)
    try:
        rows = json.loads(cp.stdout)["report"][0]["pv"]
    except (ValueError, KeyError, IndexError):
        return {}
    return {r["pv_name"]: r["vg_name"] for r in rows}


def usage_check(dev: str) -> dict:
    """Describe why a disk is (not) safe to format."""
    dev = v.string(dev, "device", 3, 16, v.RE_DEVNAME)
    tree = _lsblk_tree(dev)
    pvs = _pv_devices()
    reasons = []
    for n in _walk(tree):
        if n.get("mountpoint"):
            reasons.append(f"{n['path']} is mounted at {n['mountpoint']}")
        if n.get("path") in pvs:
            reasons.append(f"{n['path']} belongs to LVM volume group {pvs[n['path']] or '(none)'}")
        if n.get("fstype") == "swap":
            reasons.append(f"{n['path']} is a swap device")
        if n.get("type") in ("raid1", "raid5", "md") or n.get("fstype") == "linux_raid_member":
            reasons.append(f"{n['path']} is part of a RAID array")
    existing = [f"{n['path']} ({n.get('fstype')})" for n in _walk(tree) if n.get("fstype")]
    return {"device": dev, "path": f"/dev/{dev}", "size": int(tree.get("size") or 0), "model": tree.get("model"),
            "serial": tree.get("serial"), "in_use": bool(reasons), "reasons": reasons, "existing_data": existing}


def smart(dev: str) -> dict:
    dev = v.string(dev, "device", 3, 16, v.RE_DEVNAME)
    if not proc.which("/usr/sbin/smartctl"):
        return {"available": False, "message": "smartmontools not installed"}
    cp = proc.run(["/usr/sbin/smartctl", "-j", "-a", f"/dev/{dev}"], check=False, timeout=30)
    try:
        data = json.loads(cp.stdout)
    except ValueError:
        return {"available": False, "message": "smartctl returned no data"}
    st = data.get("smart_status", {})
    attrs = []
    for a in data.get("ata_smart_attributes", {}).get("table", []):
        attrs.append({"id": a.get("id"), "name": a.get("name"), "value": a.get("value"), "worst": a.get("worst"),
                      "thresh": a.get("thresh"), "raw": a.get("raw", {}).get("string"),
                      "failing": a.get("when_failed") not in (None, "")})
    nvme = data.get("nvme_smart_health_information_log")
    msgs = [m.get("string") for m in data.get("smartctl", {}).get("messages", [])]
    return {
        "available": "smart_status" in data or bool(nvme), "passed": st.get("passed"),
        "model": data.get("model_name"), "serial": data.get("serial_number"), "firmware": data.get("firmware_version"),
        "temperature": data.get("temperature", {}).get("current"), "power_on_hours": data.get("power_on_time", {}).get("hours"),
        "power_cycles": data.get("power_cycle_count"), "rotation_rate": data.get("rotation_rate"),
        "attributes": attrs, "nvme": nvme, "messages": msgs,
    }


def _partition_path(dev: str) -> str:
    return f"/dev/{dev}p1" if re.search(r"\d$", dev) else f"/dev/{dev}1"


def _mount_point(name: str) -> Path:
    name = v.name(name)
    p = ROOT / name
    if p.parent != ROOT:
        raise v.ValidationError("name", "invalid name")
    ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(ROOT, 0o755)
    if p.is_symlink() or os.path.ismount(p) or (p.is_dir() and any(p.iterdir())):
        raise v.ValidationError("name", f"{p} is already in use")
    p.mkdir(exist_ok=True)
    return p


def _own(p: Path) -> None:
    """The service account writes the datastore. After a move from another server its numeric id may differ."""
    import grp                                               # Linux only; the rest of this file is tested elsewhere too
    import pwd
    uid, gid = pwd.getpwnam("lsxbs").pw_uid, grp.getgrnam("lsxbs").gr_gid
    m = p / MARKER
    if m.exists() and m.stat().st_uid != uid:
        proc.run(["/usr/bin/chown", "-R", "-h", "lsxbs:lsxbs", str(p)], timeout=6 * 3600)
    os.chown(p, uid, gid)
    os.chmod(p, 0o750)


def _add_fstab(line: str, name: str) -> None:
    text = FSTAB.read_text()
    if text and not text.endswith("\n"):
        text += "\n"
    tmp = FSTAB.with_name("fstab.lsxbs")
    tmp.write_text(f"{text}{line}  # lsxbs datastore {name}\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, FSTAB)
    if proc.which("/usr/sbin/restorecon"):
        proc.run(["/usr/sbin/restorecon", str(FSTAB)], check=False)
    proc.run([SYSTEMCTL, "daemon-reload"], check=False)


def _remove_fstab(name: str) -> bool:
    lines = FSTAB.read_text().splitlines()
    keep = [x for x in lines if not x.rstrip().endswith(f"# lsxbs datastore {name}")]
    if len(keep) == len(lines):
        return False
    tmp = FSTAB.with_name("fstab.lsxbs")
    tmp.write_text("\n".join(keep) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, FSTAB)
    if proc.which("/usr/sbin/restorecon"):
        proc.run(["/usr/sbin/restorecon", str(FSTAB)], check=False)
    proc.run([SYSTEMCTL, "daemon-reload"], check=False)
    return True


def mount_unit(path: Path) -> str:
    """Name of the systemd unit made from the fstab line of ``path`` (systemd-escape --path --suffix=mount)."""
    text = Path(path).as_posix().strip("/")
    return "".join("-" if c == "/" else c if c.isalnum() or c in ":_" or (c == "." and i) else "".join(f"\\x{b:02x}" for b in c.encode())
                   for i, c in enumerate(text)) + ".mount"


def _mount(name: str, mnt: Path, line: str) -> None:
    """Mounted by systemd, not with mount(8): the agent runs in a mount namespace of its own (PrivateTmp), and a file
    system mounted there would be invisible to the services that write the backups."""
    _add_fstab(line, name)
    unit = mount_unit(mnt)
    try:
        cp = proc.run([SYSTEMCTL, "start", unit], timeout=120, check=False)
        if cp.returncode or not os.path.ismount(mnt):
            log = proc.run(["/usr/bin/journalctl", "-u", unit, "-n", "3", "-o", "cat", "--no-pager"], check=False).stdout
            proc.run([SYSTEMCTL, "reset-failed", unit], check=False)
            raise RuntimeError(f"{mnt} could not be mounted: {' '.join(log.split())[:400] or cp.stderr.strip()[:400]}")
    except Exception:
        _remove_fstab(name)
        raise


def format_datastore(dev: str, kind: str, name: str, confirm: str) -> dict:
    """DESTRUCTIVE: erase ``dev`` and prepare it for a datastore. ``confirm`` must be the full device path."""
    info = usage_check(dev)
    dev = info["device"]
    kind = v.choice(kind, "kind", ("xfs", "ext4"))
    name = v.name(name)
    if confirm != info["path"]:
        raise v.ValidationError("confirm", f"type {info['path']} to confirm erasing the disk")
    if info["in_use"]:
        raise v.ValidationError("device", "disk is in use: " + "; ".join(info["reasons"]))
    mnt = _mount_point(name)
    path = f"/dev/{dev}"
    proc.run(["/usr/sbin/wipefs", "-a", path], timeout=60)
    proc.run(["/usr/sbin/parted", "-s", "-a", "optimal", path, "mklabel", "gpt", "mkpart", "lsxbs", "1MiB", "100%"],
             timeout=60)
    proc.run(["/usr/sbin/partprobe", path], check=False, timeout=30)
    proc.run(["/usr/bin/udevadm", "settle", "--timeout=30"], check=False, timeout=40)
    part = _partition_path(dev)
    if kind == "xfs":
        proc.run(["/usr/sbin/mkfs.xfs", "-f", "-L", name[:12], part], timeout=600)
    else:
        # chunks are 1-4 MiB: one inode per 256 KiB is plenty and saves space
        proc.run(["/usr/sbin/mkfs.ext4", "-F", "-m", "0", "-i", "262144", "-L", name[:16], part], timeout=1800)
    uuid = proc.run(["/usr/sbin/blkid", "-s", "UUID", "-o", "value", part]).stdout.strip()
    _mount(name, mnt, f"UUID={uuid} {mnt} {kind} defaults,noatime,nosuid,nodev,noexec,nofail,x-systemd.device-timeout=30 0 0")
    _own(mnt)
    return {"path": str(mnt), "device": part, "uuid": uuid}


def attach_partition(part: str, name: str) -> dict:
    """Use a disk that already holds an LSX-BS datastore (moved from another server, or after a new installation)."""
    part = v.string(part, "partition", 3, 32, RE_PART)
    dev = f"/dev/{part}"
    out = proc.run(["/usr/sbin/blkid", "-o", "export", dev], check=False).stdout
    f = dict(x.split("=", 1) for x in out.splitlines() if "=" in x)
    if f.get("TYPE") not in ("xfs", "ext4") or not f.get("UUID"):
        raise v.ValidationError("partition", f"{dev} has no XFS or ext4 file system")
    name = v.name(name)
    mnt = _mount_point(name)
    _mount(name, mnt, f"UUID={f['UUID']} {mnt} {f['TYPE']} defaults,noatime,nosuid,nodev,noexec,nofail,"
                      "x-systemd.device-timeout=30 0 0")
    if not (mnt / MARKER).is_file():
        detach(name)
        raise v.ValidationError("partition", f"{dev} does not contain an LSX-BS datastore")
    _own(mnt)
    return {"path": str(mnt), "device": dev, "uuid": f["UUID"]}


def mount_nfs(name: str, server: str, export: str) -> dict:
    server = v.host_or_ip(server, "server")
    export = v.string(export, "export", 1, 250, RE_EXPORT)
    name = v.name(name)
    mnt = _mount_point(name)
    host = f"[{server}]" if ":" in server else server
    _mount(name, mnt, f"{host}:{export} {mnt} nfs rw,hard,noatime,nosuid,nodev,noexec,_netdev,nofail 0 0")
    try:
        _own(mnt)
    except OSError as e:                                     # root_squash: the server's permissions decide
        LOG.warning("cannot change the owner of %s: %s", mnt, e)
    return {"path": str(mnt), "source": f"{host}:{export}"}


def adopt(name: str) -> dict:
    """A plain directory on the system disk."""
    name = v.name(name)
    p = ROOT / name
    if not (p / MARKER).is_file():
        p = _mount_point(name)
    _own(p)
    return {"path": str(p)}


def detach(name: str) -> dict:
    """Unmount the disk or share of a datastore. Its content stays as it is."""
    name = v.name(name)
    p = ROOT / name
    mounted = os.path.ismount(p)
    if mounted:
        cp = proc.run([SYSTEMCTL, "stop", mount_unit(p)], timeout=180, check=False)
        if os.path.ismount(p):
            raise RuntimeError(f"{p} could not be unmounted, is it in use? {cp.stderr.strip()[:300]}")
    _remove_fstab(name)
    if mounted:
        try:
            p.rmdir()
        except OSError:
            pass
    return {"unmounted": mounted}
