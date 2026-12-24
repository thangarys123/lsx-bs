# Changelog

All notable changes to the LSX-VE Backup Server (LSX-BS). The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.0.0] - 2026-12-24

First version: a backup server for LSX-VE 1.6.1 and later.

### Added
- Appliance ISO built from Rocky Linux 9.9 Minimal, with the installers, text console, administration pages and update
  mechanism of LSX-VE, and a login page of its own.
- **LBTP/1, the LSX Backup Transfer Protocol** (TCP 8471): TLS with a pinned certificate, access tokens, many requests
  at the same time, only chunks the server does not have are sent. Described in `docs/LBTP.md`.
- **Datastores** with deduplication on disks (XFS, ext4), NFS shares and directories; maintenance mode; an existing datastore
  can be taken over from another server.
- **Jobs**: garbage collection, prune, verification and sync from another LSX-BS.
- **Backups**: notes, protection, verification, prune with preview, change of owner.
- **Access tokens** with the rights backup, prune, read or admin, given to a host as one connection key.
- Alarms for datastores, jobs and damaged backups, with e-mail.

### Verified
- Unit tests; backup, restore, prune, garbage collection, verification and sync between a real LBTP server and client over TLS;
  the API smoke test with both services running; the web client in dev mode; the ISO structure check.
  **Not verified**: installation on a real machine, disks and NFS shares on a real system, backups of a real LSX-VE host.
