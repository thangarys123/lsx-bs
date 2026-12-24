# Architecture

```
 LSX-VE host ──LBTP (TLS, pinned certificate, access token), TCP 8471──▶ lsxbs-lbtp (user lsxbs) ──▶ datastores
 browser ─────HTTPS──▶ lsxbs-api (user lsxbs) ──────────────────────────────────────────────────────▶ /lsxbs/datastores/<name>
                          │  sqlite /var/lib/lsxbs/lsxbs.db (users, tokens, datastores, jobs, tasks, audit)
                          └─ Unix socket ──▶ lsxbs-agent (root, fixed operations: disks, mounts, network, updates)
```

## Services

| Unit | Role |
|---|---|
| `lsxbs-lbtp` | receives backups and serves restores on TCP 8471, runs as `lsxbs`; a process of its own, so that hashing and compression do not slow the web client down |
| `lsxbs-api` | HTTPS API and web client on :443 (HTTP :80 redirects), scheduler of the jobs, runs as `lsxbs` |
| `lsxbs-agent` | root helper with a fixed operation table, reached over a local socket only |
| `lsxbs-dcui` | the text console on tty1 (status, F2 customisation) |
| `lsxbs-init` | boot-time set-up (certificate, admin account, console banner) |

## Datastore

A datastore is a directory below `/lsxbs/datastores`, usually the mount point of a disk or an NFS share of its own.

```
.lsxbs-datastore                 marks the directory and holds the datastore's id
.chunks/<4 hex>/<64 hex>         chunks, named by the SHA-256 of their content
vm/<uuid>/ , ct/<id>/            a group: all backups of one machine
    owner.json                   the access token it belongs to, and notes
    <YYYYMMDDTHHMMSSZ>/          one backup
        manifest.json            what it consists of; never changed afterwards
        state.json               notes, protection, result of the last verification
        <name>.lidx              index of a disk or archive: end offset + SHA-256 of every chunk
        <name>.blob              small files (definition of the machine, UEFI variables)
```

* A backup is written into `<time>.partial` and renamed when it is complete.
* A chunk is written to a temporary file and renamed; it is never changed.
* If the marker is missing, for example because the disk is not mounted, nothing is read or written: the datastore is
  shown as unavailable instead of filling the system disk.
* Disks and shares are mounted by systemd mount units, so that every service sees them. They are listed in `/etc/fstab`
  with `nofail`: a missing disk does not stop the start.

## Jobs

| Job | What it does |
|---|---|
| Garbage collection | Marks (touches) every chunk some backup refers to, then deletes those not touched since the start of the oldest running backup. Backups may run at the same time. Deleting backups frees no space before this. |
| Prune | Every rule keeps the newest backup of each of its last N periods that no earlier rule already covers, as on Proxmox. Protected backups stay. |
| Verification | Reads every chunk and compares its SHA-256. A damaged chunk is set aside, so the next backup of the same data stores it again; the backups that need it are marked *damaged*. |
| Sync | Copies the backups of a datastore of another LSX-BS over LBTP (pull); only missing chunks travel. |

A new datastore gets a daily garbage collection and a weekly verification.

## Updates

As on an LSX-VE host: `latest.json` on the `releases` branch of `thangarys123/lsx-bs`, checked every day at 17:00,
downloaded and verified (SHA-256), installed by the agent with `install-lsxbs.sh`, Rocky Linux packages with
`dnf upgrade <names>`. With the update channel Beta the server also reads the `beta` branch and takes the newer of the two.
