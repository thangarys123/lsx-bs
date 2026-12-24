# LSX-VE Backup Server (LSX-BS)

The backup server for [LSX-VE](https://github.com/thangarys123/lsx-ve) hosts. LSX-VE corresponds to Proxmox VE;
LSX-BS corresponds to Proxmox Backup Server: it keeps deduplicated, verified backups of virtual machines and
LXC containers of any number of hosts.

It is an appliance of its own, installed from its own ISO (built from Rocky Linux 9.9 Minimal), with the same text
console (DCUI), administration pages and update mechanism as an LSX-VE host. It runs no virtual machines and needs no
hardware virtualization.

## What it does

* **Datastores** on a new disk (XFS or ext4), on a partition that already holds an LSX-BS datastore, on an NFS share or
  in a directory. Usage, deduplication factor, maintenance mode.
* **Deduplication.** Backups are cut into chunks of up to 4 MiB named by their SHA-256. A chunk is stored once, however
  many backups and machines contain it, so every backup is a full backup and only new chunks are sent and stored.
* **LBTP, the LSX Backup Transfer Protocol** (TCP 8471, TLS, pinned certificate): the host asks which chunks the server
  already has and sends only the others. See [docs/LBTP.md](docs/LBTP.md).
* **Access tokens** for the hosts, each with one right: *backup*, *prune*, *read* or *admin*, optionally limited to one
  datastore and to a date. A token is given to the host as one **connection key**.
* **Jobs** on a schedule: **garbage collection** (removes chunks no backup needs), **prune** (keep last / hourly /
  daily / weekly / monthly / yearly), **verification** (reads every chunk and compares its SHA-256) and **sync** (copies
  the backups of another LSX-BS).
* **Backups**: list by machine, notes, protection against deletion, verify, delete, change of owner, prune by hand
  with a preview.
* **Transfers** that are running, recent tasks, events, alarms (datastore full or missing, failed jobs, damaged
  backups), alarm e-mail.
* **Administration**: system, network identity, time, services, syslog / SNMP, SSH, firewall, certificate, updates,
  users and roles.

In LSX-VE the server is added in **Storage > Datastores > New datastore**, type *Backup server (LSX-BS over LBTP)*.
Backup, backup jobs and restore are there and on the *Backups* tab of every virtual machine and container.

## Requirements

* LSX-VE **1.6.1** or later on the hosts.
* 2 vCPUs, 4 GiB of memory, a system disk of 32 GiB, UEFI firmware. A disk of its own (or an NFS share) for the backups.
* Do not keep the only backup server as a VM on the host it backs up.

## State of the project

Public development test build. Every part is tested with unit tests, with a real LBTP server and client over TLS, and
the ISO is checked structurally. It has **not yet been installed on a real machine**, and backups have not yet been
taken from a real LSX-VE host. Do not make it your only backup.

## Repository layout

```
src/lsxbs/        backend (Python 3.9 standard library only)
  lbtp/           protocol.py (wire format and client, the same file as in LSX-VE), server.py (service lsxbs-lbtp)
  store/          datastore.py: chunk store, snapshots, prune, garbage collection, verification, sync
  api/            HTTPS API, sessions, RBAC, tasks, alarms, jobs; routes_backup.py = datastores, backups, jobs, tokens
  agent/          privileged agent (fixed operation table) for disks and the appliance's configuration
  dcui/           local text console (F2 menu)
  host/           disks and mounts, appliance configuration, updates
web/              React web client (Vite)
installer/        Anaconda kickstarts and the text installer (lsxbs-setup.py)
packaging/        systemd units, firewalld service, install-lsxbs.sh
build/            ISO and update builder (build.py, publish.py)
tests/            test_units.py, test_backup.py, smoke_api.py, py39_compat.py, verify_iso.py
```

See [docs/INSTALLATION.md](docs/INSTALLATION.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md),
[docs/LBTP.md](docs/LBTP.md), [docs/SECURITY.md](docs/SECURITY.md) and [docs/BUILDING.md](docs/BUILDING.md).

## License

GPL-2.0-only, see [LICENSE](LICENSE).
