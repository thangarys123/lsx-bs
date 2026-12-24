# Installing the LSX-VE Backup Server

## Hardware or virtual machine

* x86-64, 2 vCPUs, at least 4 GiB of memory. No hardware virtualization is needed.
* A system disk of at least 27 GiB (32 GiB recommended).
* A **second disk** (or an NFS share) for the backups. As a rule of thumb, take the used space of all machines once,
  plus the changes of the time you want to keep. SSDs make verification and restore much faster; on hard disks the
  garbage collection takes longer because of the many files.
* UEFI firmware (with or without Secure Boot). Started in legacy BIOS (CSM) mode the boot menu shows "LSX-BS requires
  UEFI firmware" and nothing is written to any disk.
* TCP **8471** (LBTP) from the LSX-VE hosts to this server, TCP 443 for the web client.

A backup server that runs as a VM on the host it backs up is lost together with that host. Use a separate machine, or
copy the backups to a second LSX-BS with a sync job.

## Disk layout (fixed)

Both installers write the same GPT partition table to the chosen disk. Other disks are not touched.

| Partition | Size | Use |
|---|---|---|
| 1 | 1 GiB | **boot**: `/boot` |
| 2 | 1 GiB | **swap** |
| 3 | 8 GiB | **data**: `/var/lib/lsxbs`, the database (users, access tokens, jobs, tasks, audit) |
| 4 | 250 MiB | **oslog**: `/var/log/lsxbs`, rotated at 10 MiB, emptied every 7 days |
| 5 | 600 MiB | **efi**: EFI system partition `/boot/efi` |
| 6 | rest | **root**: `/` (last, so it can be grown in place after enlarging the disk) |

## Installing

Boot the ISO and choose **Install LSX-BS** (graphical) or **Install LSX-BS (text mode)**.

1. A text screen asks for the **installation disk**. **You confirm by typing the device name** (for example `sda`);
   then the disk is erased and partitioned. Nothing is written before that. Choose the system disk, not the disk
   that will hold (or already holds) backups.
2. Graphical installer: set **Network & Host Name**, **Time & Date** and the **Root Password**. The web client account
   is `admin` with this root password. Text mode: network, host name, time zone, NTP, administrator account, review.
3. The system reboots when the installation finishes. The screen shows the URL.

## First steps

1. Log in at `https://<address>/` as `admin`. The certificate is self-signed.
2. **Datastores > Add datastore**: a new disk (it is erased after you type its device name), an existing LSX-BS
   datastore on a disk, an NFS share, or a directory. A new datastore gets a daily garbage collection and a weekly
   verification.
3. **Access & Remotes > Access tokens > Add token**: a name (for example the name of the host) and its right:
   * *Backup and prune* for a host whose backup jobs also remove old backups,
   * *Backup only* if the host must not be able to delete anything; add a **prune job** here instead.
   The **connection key** is shown once. Copy it.
4. In LSX-VE (1.6.1 or later): **Storage > Datastores > New datastore**, type **Backup server (LSX-BS over LBTP)**,
   paste the key, **Connect**.
5. In LSX-VE: **Storage > Backup jobs > New backup job**, or **Back up now** on the *Backups* tab of a machine.

The key contains the fingerprint of the server's certificate. After you import or regenerate the certificate, the hosts
refuse the server until they get a key with the new fingerprint: create a new secret for the token and enter the new
key in LSX-VE (**Edit** on the backup server).

## A second backup server

On the second LSX-BS: **Access & Remotes > Remote servers** with a key of the first one (a token with the right
*Read all*), then a **sync job** on a datastore. The second server fetches the backups; the first one has no access to it.

## After a disaster

* **A host is lost.** Install LSX-VE, add the backup server with a token that has *Full access* (or change the owner of
  the groups to the new host's token), then restore from **Storage > Backups**.
* **The backup server's system disk is lost.** Install LSX-BS again, choose **Existing datastore on a disk** for the backup
  disk, and create new access tokens. Tokens, jobs and users are not on the backup disk. Create the tokens with their
  old names, or change the owner of the groups, so that the hosts see their backups again.

## Local console (DCUI)

The same as on an LSX-VE host: F2 Customize System (management network, host name, restart management agents, SSH,
reset the web administrator password, logs, shut down / restart), F12 shut down / restart, Alt+F2 login shell,
Alt+F11 live system log.

## Recovering access

* Forgotten web password: F2 > **Reset Web Administrator Password**, or `lsxbs-admin reset-password admin`.
* Logs: `journalctl -u lsxbs-api -u lsxbs-lbtp -u lsxbs-agent -u lsxbs-init`; installer log `/root/lsxbs-install.log`.
