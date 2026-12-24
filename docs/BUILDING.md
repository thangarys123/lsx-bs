# Building the LSX-VE Backup Server

## Requirements

* Python 3.8+ (Linux or Windows), with `pip install pycdlib` (pure Python ISO library).
* Node.js 18+ and npm, to build the web client.
* About 8 GB of free disk space and internet access to `dl.rockylinux.org`, the first time only.
  RPMs are cached in `build/cache/`.
* The source ISO `Rocky-9.9-x86_64-minimal.iso` in the repository root, or pass `--source`.

## Build the ISO

```
python -m venv build/.venv
build/.venv/bin/python -m pip install pycdlib        # Windows: build\.venv\Scripts\python
cd web && npm ci && cd ..
build/.venv/bin/python build/build.py                 # add --skip-web to reuse web/dist
build/.venv/bin/python tests/verify_iso.py dist/LSX-BS-<version>-x86_64.iso
```

Output: `dist/LSX-BS-<version>-x86_64.iso` and a `.sha256` file.

**Version and build.** `src/lsxbs/__init__.py` holds `__version__` (major.minor.patch) and
`__build__` (`YYYYMMDD-HHMM`). Every ISO build raises the patch number and sets the build stamp to
the current time (`build/bump.py`; pass `--no-bump` to rebuild the same release), and every change
to the product is committed with a bump as well (`python build/bump.py`, or `--minor` / `--major`).
The web client shows both in the top bar and on *Administration > Update*.

**Updates for installed servers.** Every ISO build also writes `dist/lsx-bs-update-<version>.tar.gz`
(the payload) and `dist/latest.json`, which names the package with its
size and SHA-256 (`build/manifest.py`). Installed servers only see a release once it is published: a commit
to `main` alone changes nothing for them. For a change that needs no new ISO, build just the update
(seconds; bumps the version like every build), commit and push the version, then publish:

```
build/.venv/bin/python build/build.py --update-only           # dist/lsx-bs-update-<v>.tar.gz + latest.json
#   Rocky Linux / EPEL updates of the ISO's RPMs (kernel included) go into latest.json as "rpms";
#   servers install them with dnf (build/rpmupdates.py lists them; --no-rpms leaves them out)
#   --reboot: the release needs a restart (the web client shows "Restart required", never restarts on its own)
#   build/bump.py --set 1.1.8 then --no-bump: publish exactly that version
build/.venv/bin/python build/publish.py                       # to the beta channel (branch "beta")
build/.venv/bin/python build/publish.py --release             # as a release (branch "releases")
```

`publish.py` replaces the `beta` branch of `origin` (with `--release`: the `releases` branch) with one commit holding `latest.json`, the
package and a README. Servers check
`https://raw.githubusercontent.com/thangarys123/lsx-bs/releases/latest.json` every day at 17:00
(`update_url` in `/etc/lsxbs/lsxbs.conf` overrides it, `"off"` disables updates), and *Administration > Update* downloads, verifies and installs it.
With the update channel *Beta* (*Administration > Update*) the server also reads the `beta` branch and takes the newer of the two. A
release raises the second number of the version (`bump.py --minor`), a beta the third (`bump.py`); `publish.py` refuses
anything else. To release a tested beta: `bump.py --minor`, build, `publish.py --release`. Re-running the build is incremental:
the extraction is cached by source size and mtime, and RPMs are cached by checksum.

Files and settings you will most often change:

| What | Where |
|---|---|
| Version | `src/lsxbs/__init__.py` (`__version__`). The volume label is derived from it (`LSX-BS-1-0-x86_64`). |
| Extra packages / exclusions | `build/packages.json`. An `upstream` entry can be a URL or `{"url": …, "only": [regex…]}`; with `only`, just the matching package names are taken from that repository (used for EPEL and Rocky Extras). |
| Installer dialog | `installer/lsxbs-setup.py` (runs as kickstart `%pre`) |
| Kickstart | `installer/ks.cfg.in` (graphical), `installer/ks-text.cfg.in` (text mode) |
| Units, policies | `packaging/` |

`build/work/resolve.log` lists every added package and why it was needed. The build fails if
any dependency is unresolved.

### Write to USB

The image is hybrid. On Linux: `dd if=LSX-BS-1.0.0-x86_64.iso of=/dev/sdX bs=4M conv=fsync`.
On Windows, use a raw-image writer such as Rufus in DD mode.

## Manual install on an existing Rocky Linux 9 system

```
dnf install python3 openssl firewalld NetworkManager chrony rsyslog
mkdir -p payload/python && cp -r src/lsxbs payload/python/ && cp -r web/dist payload/web \
  && cp -r packaging payload/ && cp packaging/install-lsxbs.sh payload/ && echo 1.0.0 > payload/VERSION
sudo bash payload/install-lsxbs.sh "$PWD/payload"
sudo systemctl start lsxbs-init lsxbs-agent lsxbs-api lsxbs-lbtp lsxbs-dcui
sudo cat /etc/lsxbs/initial-admin-password     # user "admin", must be changed at first login
```

## Development mode

No root and no real hosts are needed. It works on Windows and macOS.

```
cd web && npm ci && npm run build && cd ../src
export LSXBS_DEV=1 LSXBS_DEV_ADMIN_PASSWORD='Dev-Passw0rd!'
python -m lsxbs.api.app             # web client and API: http://127.0.0.1:8445
python -m lsxbs.lbtp.server         # in a second terminal: LBTP on 127.0.0.1:8471 (needs openssl for the certificate)
cd ../web && npm run dev            # http://localhost:5173 (proxies /api)
```

Tests:

```
python -m unittest tests/test_units.py
python -m unittest tests/test_backup.py     # server and client over TLS, prune, garbage collection, verify, sync
python tests/smoke_api.py                   # starts both services and uses them as a browser and a host do
python tests/py39_compat.py                 # the code must run on Python 3.9 of Rocky Linux 9
```

`src/lsxbs/lbtp/protocol.py` and `src/lsxve/backup/protocol.py` of LSX-VE must stay the same file; `test_backup.py`
compares them when `../lsx-ve` is there.

In development mode, state is kept in `./var` (override with `LSXBS_DEV_ROOT`) and datastores are plain directories
below it. Features that need the agent (disks, network, updates) report "unavailable" instead of pretending to work.
