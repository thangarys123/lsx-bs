# SPDX-License-Identifier: GPL-2.0-only
"""Static verification of a built LSX-BS ISO (no virtualization required).

    python tests/verify_iso.py dist/LSX-BS-1.0.0-x86_64.iso

Checks: volume label, El Torito BIOS + UEFI entries, isohybrid MBR + GPT,
boot menus (isolinux, EFI grub.cfg on the ISO and inside efiboot.img) point
at the right label and kickstart, kickstart structure, .treeinfo variant,
LSXBS repository integrity (every RPM present with the sha256 from the
metadata), every %packages entry resolvable from Minimal + LSXBS, no
Cockpit/Webmin anywhere, payload files present, product.img branding.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import re
import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "build"))
import fatimg  # noqa: E402
import pycdlib  # noqa: E402
import repotool  # noqa: E402

FAIL = []


def check(ok: bool, what: str) -> None:
    print(("PASS  " if ok else "FAIL  ") + what)
    if not ok:
        FAIL.append(what)


def main(path: str) -> int:
    iso = pycdlib.PyCdlib()
    iso.open(path)

    def read(p: str) -> bytes:
        b = io.BytesIO()
        iso.get_file_from_iso_fp(b, rr_path=p)
        return b.getvalue()

    def exists(p: str) -> bool:
        try:
            iso.get_record(rr_path=p)
            return True
        except pycdlib.pycdlibexception.PyCdlibException:
            return False

    label = iso.pvd.volume_identifier.decode().strip()
    check(label.startswith("LSX-BS-"), f"volume label {label}")
    check(iso.has_rock_ridge() is not None, "Rock Ridge present")

    bc = iso.eltorito_boot_catalog
    check(bc is not None, "El Torito boot catalog")
    check(bc.initial_entry.sector_count == 4 and bc.initial_entry.boot_indicator == 0x88, "BIOS boot entry (isolinux)")
    efi = [e for s in bc.sections if s.platform_id == 0xEF for e in s.section_entries]
    check(len(efi) == 1, "UEFI boot entry (platform 0xEF)")
    check(iso.isohybrid_mbr is not None, "isohybrid MBR")
    with open(path, "rb") as fh:
        head = fh.read(1024)
    parts = [head[446 + i * 16:462 + i * 16] for i in range(4)]
    check(any(p[4] == 0xEF for p in parts), "MBR EFI system partition entry (USB UEFI boot)")
    check(head[512:520] == b"EFI PART", "GPT header present")
    check(head[510:512] == b"\x55\xaa", "MBR boot signature")
    iso_end = iso.pvd.space_size * iso.logical_block_size
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        total = fh.tell()
        fh.seek(-512, 2)
        backup_hdr = fh.read(512)
    check(backup_hdr[:8] == b"EFI PART", "backup GPT header at end of image")
    check(total - iso_end >= 33 * 512, f"backup GPT lies in padding after the ISO data ({total - iso_end} bytes)")

    isocfg = read("/isolinux/isolinux.cfg").decode()
    check(f"LABEL={label}" in isocfg, "isolinux.cfg uses new label")
    default = isocfg.split("menu default", 1)[1].split("\nlabel ", 1)[0]
    check("append uefi.cfg" in default and "inst.ks" not in isocfg,
          "isolinux (legacy BIOS) install entries show the UEFI-required page instead of booting")
    ucfg = read("/isolinux/uefi.cfg").decode()
    check("requires UEFI" in ucfg and "append isolinux.cfg" in ucfg, "isolinux UEFI-required page leads back")
    check("label memtest" in isocfg and "linux memtest" in isocfg and len(read("/isolinux/memtest")) > 100000,
          "isolinux memtest86+ entry")
    check("Rocky" not in isocfg, "isolinux menu rebranded")
    gcfg = read("/EFI/BOOT/grub.cfg").decode()
    check(f"-l '{label}'" in gcfg and "inst.ks=" in gcfg, "EFI grub.cfg (ISO) uses new label + kickstart")
    first = gcfg.split("menuentry ", 2)[1]
    check(":/ks.cfg " in first and "inst.text" not in first and ":/ks-text.cfg inst.text" in gcfg,
          "EFI grub default entry = graphical installer, text mode offered")
    check(gcfg.count("if lsxbs_uefi; then") == 3 and '"$grub_platform" = "efi"' in gcfg,
          "EFI grub install entries check for UEFI firmware")
    check("chainloader /memtest/memtest64.efi" in gcfg and read("/memtest/memtest64.efi")[:2] == b"MZ"
          and exists("/memtest/memtest64.bin"), "EFI grub memtest86+ entry + files")
    check(read("/lsxbs/boot/memtest64.efi")[:2] == b"MZ", "memtest86+ in the payload (installed host GRUB)")
    fat = fatimg.FatImage(read("/images/efiboot.img"))
    check(fat.read("/EFI/BOOT/grub.cfg").decode() == gcfg, "efiboot.img grub.cfg identical to ISO grub.cfg")
    check(fat.read("/EFI/BOOT/BOOTX64.EFI")[:2] == b"MZ", "efiboot.img shim present (Secure Boot chain unchanged)")
    for f in ("/isolinux/vmlinuz", "/isolinux/initrd.img", "/images/pxeboot/vmlinuz", "/images/pxeboot/initrd.img",
              "/images/install.img", "/isolinux/splash.png", "/isolinux/ldlinux.c32", "/isolinux/vesamenu.c32"):
        check(exists(f), f"file {f}")

    def balanced(k):
        return k.count("%end") == k.count("\n%packages") + k.count("\n%pre") + k.count("\n%post")
    gks = read("/ks.cfg").decode()
    check(balanced(gks), "GUI kickstart sections balanced")
    body = "\n".join(l for l in gks.splitlines() if not l.startswith("#"))
    check("\ngraphical\n" in body and "inst.text" not in body, "GUI kickstart uses the graphical installer")
    static = body.split("\n%pre ")[0]
    check(not re.search(r"^(clearpart|autopart|part|zerombr|ignoredisk|rootpw)\b", static, re.M)
          and "%include /tmp/lsxbs-ks.cfg" in gks,
          "GUI kickstart: disk chosen and confirmed in %pre, root password in the GUI")
    gpre = gks.split("\n%pre ", 1)[1].split("\n%end", 1)[0].split("\n", 1)[1]
    check('MODE = "gui"' in gpre and "Type the device name" in gpre, "GUI %pre runs the disk step (typed confirmation)")
    check("-cockpit*" in gks and "lsxbs/python" in gks and "firstboot-admin.json" in gks,
          "GUI kickstart: excludes cockpit, copies payload, imports web admin")
    ks = read("/ks-text.cfg").decode()
    check(balanced(ks), "text kickstart sections balanced")
    check("%include /tmp/lsxbs-ks.cfg" in ks, "text kickstart includes installer-generated settings")
    check("-cockpit*" in ks, "text kickstart excludes cockpit")
    check("clearpart" not in ks.split("\n%pre ")[0], "no unconditional disk wipe in static kickstart")
    pre = ks.split("\n%pre ", 1)[1].split("\n%end", 1)[0].split("\n", 1)[1]
    try:
        compile(pre, "lsxbs-setup", "exec")
        check(True, "%pre installer script compiles")
    except SyntaxError as e:
        check(False, f"%pre installer script compiles ({e})")
    check("Type the device name" in pre and 'MODE = "text"' in pre, "installer requires typed disk confirmation")
    check("/var/lib/lsxbs --fstype={FSTYPE}" in pre and 'FSTYPE = "ext4"' in pre and "sfdisk" in pre and "BOOT_GIB, SWAP_GIB, DATA_GIB, ROOT_MIN_GIB = 1, 1, 8, 16" in pre
          and "LOG_MIB, ESP_MIB, BIOSBOOT_MIB = 250, 600, 2" in pre and "/var/log/lsxbs --fstype" in pre,
          "fixed GPT layout: boot 1G, swap 1G, data 8G, oslog 250M, ESP/BIOS boot, root last")
    check("rsyslog" in gks.split("services --enabled=", 1)[1].split("\n", 1)[0]
          and "40-lsxbs-local.conf" in read("/lsxbs/install-lsxbs.sh").decode()
          and "logrotate.d/lsxbs" in read("/lsxbs/install-lsxbs.sh").decode()
          and "logrotate.timer.d/90-lsxbs.conf" in read("/lsxbs/install-lsxbs.sh").decode()
          and "restorecon -R /var/log/lsxbs" in read("/lsxbs/install-lsxbs.sh").decode()
          and "lsxbs-log-purge.timer" in read("/lsxbs/install-lsxbs.sh").decode()
          and b"OnCalendar=weekly" in read("/lsxbs/packaging/systemd/lsxbs-log-purge.timer"),
          "LSX-BS logs go to /var/log/lsxbs (rsyslog, hourly size rotation, emptied weekly, SELinux label)")
    check(b"blacklist btusb" in read("/lsxbs/packaging/etc/lsxbs-modprobe-bluetooth.conf")
          and "/etc/modprobe.d/lsxbs-bluetooth.conf" in read("/lsxbs/install-lsxbs.sh").decode(),
          "Bluetooth disabled on the host (modprobe blacklist)")
    check(b"blacklist nouveau" in read("/lsxbs/packaging/etc/lsxbs-modprobe-nouveau.conf")
          and b"lsxbs-modprobe-nouveau.conf" in read("/lsxbs/install-lsxbs.sh"),
          "host blacklists nouveau (NVIDIA card next to integrated graphics)")
    # isolinux (legacy BIOS) boots only the rescue entry; the installer starts from the UEFI GRUB menu
    check(read("/isolinux/isolinux.cfg").count(b"rd.driver.blacklist=nouveau") >= 1
          and read("/EFI/BOOT/grub.cfg").count(b"rd.driver.blacklist=nouveau") >= 4,
          "installer boot menus blacklist nouveau (grey screen with NVIDIA + integrated graphics)")
    check("8471:tcp" in ks and "8471:tcp" in gks, "kickstarts open the backup transfer port")
    pk = ks.split("\n%packages", 1)[1].split("\n%end", 1)[0].splitlines()[1:]
    gpk = gks.split("\n%packages", 1)[1].split("\n%end", 1)[0].splitlines()[1:]
    check(gpk == pk, "GUI and text kickstarts install the same packages")
    want = [l.strip() for l in pk if l.strip() and not l.startswith(("-", "@", "#"))]

    ti = read("/.treeinfo").decode()
    check("[variant-LSXBS]" in ti and "repository = Backup" in ti and "Minimal,LSXBS" in ti, ".treeinfo LSXBS variant")

    def repo(base):
        md = ET.fromstring(read(f"{base}/repodata/repomd.xml"))
        href = [d.find("r:location", repotool.NS).get("href") for d in md.findall("r:data", repotool.NS)
                if d.get("type") == "primary"][0]
        raw = read(f"{base}/{href}")
        ck = [d.find("r:checksum", repotool.NS).text for d in md.findall("r:data", repotool.NS)
              if d.get("type") == "primary"][0]
        check(hashlib.sha256(raw).hexdigest() == ck, f"{base} primary checksum matches repomd")
        return repotool.parse_primary(repotool.decompress(href, raw), "iso" if base == "/Minimal" else "x")

    minimal, extra = repo("/Minimal"), repo("/Backup")
    bad = []
    for p in extra:
        data = read(f"/Backup/{p.href}")
        if hashlib.sha256(data).hexdigest() != p.checksum or len(data) != p.size:
            bad.append(p.filename())
    check(not bad, f"LSXBS: {len(extra)} RPMs present with matching sha256" + (f" (bad: {bad[:5]})" if bad else ""))
    names = {p.name for p in minimal} | {p.name for p in extra}
    missing = [n for n in want if n not in names]
    check(not missing, f"all {len(want)} %packages entries available" + (f" (missing {missing})" if missing else ""))
    check(not any(re.match(r"cockpit|webmin", p.name) for p in extra), "no cockpit/webmin packages in LSXBS")
    names_x = {p.name for p in extra}
    check(not any(re.match(r"qemu|libvirt|lxc|swtpm|edk2", p.name) for p in extra),
          "no hypervisor packages (qemu, libvirt, LXC) on the backup server")
    check({"epel-release", "htop", "mc", "nload"} <= names_x and {"nano", "net-tools"} <= names,
          "admin tools available (epel-release, htop, mc, nano, net-tools, nload)")
    check(not any(p.name.startswith("vim") for p in extra) and "\n-vim*" in ks and "\n-vim*" in gks,
          "vim excluded from the installation")
    # dependency closure: every requirement of LSXBS packages satisfiable by Minimal + LSXBS
    pool = repotool.Pool(minimal, extra)
    unres = []
    for p in extra:
        for r in p.requires:
            if r.name.startswith(("rpmlib(", "(")):
                continue
            if not pool.providers(r):
                unres.append(f"{p.name}: {r}")
    check(not unres, "LSXBS requirements satisfiable" + (f" ({unres[:5]})" if unres else ""))
    # every program LSX-BS runs is installed: @core (from comps) + %packages + dependencies
    import toolcheck
    md = ET.fromstring(read("/Minimal/repodata/repomd.xml"))
    ghref = [d.find("r:location", repotool.NS).get("href") for d in md.findall("r:data", repotool.NS)
             if d.get("type") == "group"][0]
    core = toolcheck.core_packages(read(f"/Minimal/{ghref}").decode(), toolcheck.ks_excludes(gks))
    inst, gone = toolcheck.closure(pool, core + want, [r"^" + x.replace("*", ".*") for x in toolcheck.ks_excludes(gks)])
    mt = gone + toolcheck.missing_tools(inst)
    check(not mt, f"all {len(toolcheck.REQUIRED)} programs LSX-BS runs are installed ({len(inst)} packages)"
          + (f" (missing: {mt})" if mt else ""))

    for f in ("/lsxbs/install-lsxbs.sh", "/lsxbs/python/lsxbs/api/app.py", "/lsxbs/python/lsxbs/dcui/main.py",
              "/lsxbs/python/lsxbs/core/init.py", "/lsxbs/web/index.html", "/lsxbs/packaging/systemd/lsxbs-api.service",
              "/lsxbs/VERSION", "/lsxbs/packaging/systemd/lsxbs-syslog-console.service",
              "/lsxbs/python/lsxbs/api/alarms.py", "/lsxbs/python/lsxbs/api/routes_admin.py",
              "/lsxbs/python/lsxbs/api/routes_backup.py", "/lsxbs/python/lsxbs/lbtp/server.py", "/lsxbs/packaging/bin/lsxbs-lbtp",
              "/lsxbs/python/lsxbs/store/datastore.py", "/lsxbs/packaging/systemd/lsxbs-lbtp.service", "/lsxbs/python/lsxbs/host/hostcfg.py"):
        check(exists(f), f"payload {f}")
    check({"smartmontools", "nfs-utils", "lvm2", "xfsprogs"} <= names, "disk and NFS tools of the datastores available")
    check({"rsyslog", "net-snmp"} <= names, "rsyslog and net-snmp available (remote syslog, SNMP agent)")
    check(not exists("/lsxbs/guest-tools"), "no guest tools ISO on the backup server")
    inst = read("/lsxbs/install-lsxbs.sh").decode()
    check("lsxbs-api.service" in inst and "lsxbs-lbtp.service" in inst and "libvirt" not in inst and "lxc" not in inst,
          "install script enables the services and nothing of a hypervisor")
    check(b"\r\n" not in read("/lsxbs/install-lsxbs.sh"), "install script has LF line endings")
    logind = read("/lsxbs/packaging/etc/lsxbs-logind.conf").decode() if exists("/lsxbs/packaging/etc/lsxbs-logind.conf") else ""
    check("HandleLidSwitch=ignore" in logind and exists("/lsxbs/packaging/etc/lsxbs-sleep.conf")
          and "systemctl mask sleep.target suspend.target" in inst,
          "appliance never suspends (lid ignored, sleep targets masked)")
    broken = []
    for dp, _ds, fs in iso.walk(rr_path="/lsxbs/python"):
        for f in fs:
            if f.endswith(".py"):
                src = read(dp.rstrip("/") + "/" + f)
                try:
                    compile(src, f, "exec")
                except (SyntaxError, ValueError) as e:
                    broken.append(f"{f}: {e}")
    check(not broken, "every payload .py file in the ISO compiles" + (f" ({broken[:3]})" if broken else ""))
    root = Path(__file__).resolve().parents[1] / "src"
    diff = []
    for dp, _ds, fs in iso.walk(rr_path="/lsxbs/python/lsxbs"):
        for f in fs:
            rp = dp.rstrip("/") + "/" + f
            local = root / rp[len("/lsxbs/python/"):]
            if local.exists() and local.read_bytes().replace(b"\r\n", b"\n") != read(rp):
                diff.append(rp)
    check(not diff, "payload identical to src/ (byte for byte)" + (f" ({diff[:3]})" if diff else ""))
    prod = gzip.decompress(read("/images/product.img"))
    check(prod.startswith(b"070701") and b"Product=LSX-BS" in prod, "product.img (cpio newc) brands installer")
    check(b"etc/anaconda/conf.d/90-lsxbs.conf\0" in prod and b"CustomPartitioningSpoke" in prod
          and b"    StorageSpoke" not in prod
          and b"hidden_spokes" in prod, "product.img: Anaconda drop-in (Installation Destination visible, manual partitioning hidden)")
    check(all(n in prod for n in (b"pixmaps/lsxbs.css\0", b"pixmaps/sidebar-logo.png\0", b"pixmaps/sidebar-bg.png\0",
                                   b"pixmaps/topbar-bg.png\0")), "product.img: graphical installer branding")
    iso.close()
    print(f"\n{len(FAIL)} failure(s)")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "dist/LSX-BS-1.0.0-x86_64.iso"))
