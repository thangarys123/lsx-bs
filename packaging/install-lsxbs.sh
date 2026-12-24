#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Install the LSX-BS payload onto a Rocky Linux 9 system.
# Used by the LSX-BS installer (%post, chroot) and for manual installs:
#     ./install-lsxbs.sh [payload-dir]
# payload-dir must contain python/lsxbs, web/, packaging/ (default: script dir).
set -euo pipefail
P="${1:-$(cd "$(dirname "$0")" && pwd)}"
PK="$P/packaging"
VERSION="$(cat "$P/VERSION" 2>/dev/null || echo 1.0.0)"
log() { echo "[lsxbs-install] $*"; }

[ -d "$P/python/lsxbs" ] || { echo "payload not found in $P" >&2; exit 1; }

log "installing LSX-BS $VERSION from $P"
install -d -m 0755 /usr/lib/lsxbs/python /usr/libexec/lsxbs /usr/share/lsxbs
rm -rf /usr/lib/lsxbs/python/lsxbs /usr/share/lsxbs/web
cp -r "$P/python/lsxbs" /usr/lib/lsxbs/python/
find /usr/lib/lsxbs/python -name '__pycache__' -prune -exec rm -rf {} +
cp -r "$P/web" /usr/share/lsxbs/web
chmod -R u=rwX,go=rX /usr/lib/lsxbs /usr/share/lsxbs
python3 -m compileall -q /usr/lib/lsxbs/python >/dev/null || true
echo "$VERSION" > /usr/share/lsxbs/VERSION

for b in api agent lbtp init dcui; do install -m 0755 "$PK/bin/lsxbs-$b" /usr/libexec/lsxbs/lsxbs-$b; done
install -m 0755 "$PK/bin/lsxbs-admin" /usr/sbin/lsxbs-admin
install -m 0755 "$PK/bin/lsxbs-boot-title" /usr/libexec/lsxbs/lsxbs-boot-title

install -m 0644 "$PK"/systemd/*.service "$PK"/systemd/*.timer /usr/lib/systemd/system/
install -m 0644 "$PK/etc/lsxbs.sysusers" /usr/lib/sysusers.d/lsxbs.conf
install -m 0644 "$PK/etc/lsxbs.tmpfiles" /usr/lib/tmpfiles.d/lsxbs.conf
install -m 0644 "$PK/etc/lsxbs-firewalld.xml" /usr/lib/firewalld/services/lsxbs.xml
install -m 0644 "$PK/etc/90-lsxbs.sysctl" /usr/lib/sysctl.d/90-lsxbs.conf
# no Bluetooth on the appliance (laptops: missing firmware, error messages at every boot)
install -d -m 0755 /etc/modprobe.d
install -m 0644 "$PK/etc/lsxbs-modprobe-bluetooth.conf" /etc/modprobe.d/lsxbs-bluetooth.conf
# no nouveau: an NVIDIA card next to integrated graphics took over the screen
install -m 0644 "$PK/etc/lsxbs-modprobe-nouveau.conf" /etc/modprobe.d/lsxbs-nouveau.conf
# never suspend (laptop lid, sleep keys, idle): hosts send their backups at any time
install -d -m 0755 /etc/systemd/logind.conf.d /etc/systemd/sleep.conf.d
install -m 0644 "$PK/etc/lsxbs-logind.conf" /etc/systemd/logind.conf.d/90-lsxbs.conf
install -m 0644 "$PK/etc/lsxbs-sleep.conf" /etc/systemd/sleep.conf.d/90-lsxbs.conf
# LSX-BS logs: /var/log/lsxbs (own "oslog" partition on installed hosts), rotated by size
install -d -m 0755 /etc/rsyslog.d /etc/logrotate.d
install -m 0644 "$PK/etc/lsxbs-rsyslog.conf" /etc/rsyslog.d/40-lsxbs-local.conf
install -m 0644 "$PK/etc/lsxbs-logrotate" /etc/logrotate.d/lsxbs
# check sizes every hour (the stock timer is daily): a busy day must not fill the 250 MiB partition
install -d -m 0755 /etc/systemd/system/logrotate.timer.d
install -m 0644 "$PK/etc/lsxbs-logrotate-timer.conf" /etc/systemd/system/logrotate.timer.d/90-lsxbs.conf

# service account and directories
systemd-sysusers /usr/lib/sysusers.d/lsxbs.conf
usermod -a -G systemd-journal lsxbs
systemd-tmpfiles --create /usr/lib/tmpfiles.d/lsxbs.conf
[ -f /etc/lsxbs/lsxbs.conf ] || install -m 0640 -o lsxbs -g lsxbs "$PK/etc/lsxbs.conf" /etc/lsxbs/lsxbs.conf

# SELinux labels
if command -v semanage >/dev/null 2>&1; then
    restorecon -R /usr/lib/lsxbs /usr/libexec/lsxbs /usr/share/lsxbs /etc/lsxbs 2>/dev/null || true
    # the log partition's root is not owned by any package; label it var_log_t so rsyslog may write
    install -d -m 0750 /var/log/lsxbs
    restorecon -R /var/log/lsxbs 2>/dev/null || true
fi

# product identity
sed -e "s/@VERSION@/$VERSION/" "$PK/etc/os-release.lsxbs" > /etc/lsxbs-release
cat > /etc/motd <<MOTD

  LSX-VE Backup Server $VERSION
  Manage the backups of your LSX-VE hosts with a web browser: https://<management-ip>/
  Local administration: lsxbs-admin, journalctl -u lsxbs-api -u lsxbs-lbtp

MOTD

# boot menu: the installer's look, always shown (5 s), with a memtest86+ entry
if [ -d "$P/boot" ] && [ -d /etc/grub.d ]; then
    install -d -m 0755 /boot/lsxbs
    install -m 0644 "$P/boot/memtest64.efi" "$P/boot/memtest64.bin" /boot/lsxbs/
    install -m 0755 "$PK/grub/05_lsxbs_theme" "$PK/grub/39_lsxbs_memtest" /etc/grub.d/
    if [ -f /etc/default/grub ]; then
        sed -i -e '/^GRUB_TIMEOUT_STYLE=/d' /etc/default/grub
        echo 'GRUB_TIMEOUT_STYLE=menu' >> /etc/default/grub
    fi
    # LSX-BS instead of Rocky Linux in the menu: now, and after every kernel update
    install -d -m 0755 /usr/lib/kernel/install.d
    install -m 0755 "$PK/grub/95-lsxbs-title.install" /usr/lib/kernel/install.d/95-lsxbs-title.install
    /usr/libexec/lsxbs/lsxbs-boot-title || log "warning: boot menu titles unchanged"
    grub2-editenv - unset menu_auto_hide 2>/dev/null || true
    if [ -f /boot/grub2/grub.cfg ] || [ -n "${LSXBS_OFFLINE:-}" ]; then
        grub2-mkconfig -o /boot/grub2/grub.cfg >/dev/null 2>&1 || log "warning: grub2-mkconfig failed (boot menu unchanged)"
    fi
fi

# no generic management panels on an LSX-BS host
for u in cockpit.socket cockpit.service; do systemctl disable --now "$u" 2>/dev/null || true; done
rm -f /etc/issue.d/cockpit.issue /etc/motd.d/cockpit 2>/dev/null || true

systemctl enable lsxbs-init.service lsxbs-agent.service lsxbs-api.service lsxbs-lbtp.service lsxbs-dcui.service lsxbs-syslog-console.service lsxbs-log-purge.timer

systemctl mask getty@tty1.service
systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target
systemctl set-default multi-user.target

if [ -n "${LSXBS_UPDATE:-}" ]; then
    # update of a running host (lsxbs-agent): reload the service definition instead of offline edits
    if systemctl is-active firewalld >/dev/null 2>&1; then firewall-cmd --reload >/dev/null || true; fi
elif systemctl is-enabled firewalld >/dev/null 2>&1 || [ -n "${LSXBS_OFFLINE:-}" ]; then
    firewall-offline-cmd --add-service=lsxbs >/dev/null
    firewall-offline-cmd --remove-service=cockpit >/dev/null 2>&1 || true
fi
command -v tuned-adm >/dev/null 2>&1 && systemctl enable tuned 2>/dev/null && \
    { mkdir -p /etc/tuned; echo virtual-guest > /etc/tuned/active_profile; echo manual > /etc/tuned/profile_mode; } || true

log "LSX-BS installed"
