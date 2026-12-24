# Security model

| Requirement | Implementation |
|---|---|
| Password hashing | scrypt (N=2^15, r=8, p=1, 16-byte salt), constant-time compare, dummy verification for unknown users. Root password uses SHA-512 crypt. |
| Sessions | 256-bit random token in an `HttpOnly; Secure; SameSite=Strict` cookie. Only the sha256 is stored. Idle timeout 30 min and absolute timeout 12 h (configurable). Sessions are revoked on password change, user disable/delete and logout. |
| RBAC | Permissions: datastore.view/manage, backup.manage, jobs.manage, access.manage, host.view/config/power, security.manage, logs.view. Built-in roles Administrator, Operator (runs jobs, manages backups) and ReadOnly cannot be modified, and custom roles can be added. The last enabled administrator cannot be removed. |
| CSRF | `X-CSRF-Token` header bound to the session on every state-changing request, plus an `Origin` check (also on WebSockets). |
| XSS | React escaping. Strict CSP: `default-src 'self'`, no inline script, `frame-ancestors 'none'`. `X-Content-Type-Options`, `Referrer-Policy: no-referrer`, HSTS. |
| Input validation | Every field is validated server-side by type, range and regex (names, host names, IPs, ports, thumbprints). Violations return 422 with the field name. |
| No command execution | No endpoint runs a user-supplied command. `proc.run` executes only allow-listed absolute paths with argv lists (no shell), a fixed environment and timeouts. |
| Least privilege | The API runs as `lsxbs` with `CAP_NET_BIND_SERVICE` only and a systemd sandbox. Root actions go through `lsxbs-agent`, which has a fixed operation table, peer-credential checks and a protected firewall rule for the management service. |
| Web root access | The web UI exposes no shell and no root terminal. Setting the root password is a dedicated validated operation (`security.manage`). |
| Access tokens (LBTP) | A 256-bit random secret per token; only its SHA-256 is stored, and it is shown once. A token has one right (*backup*, *prune*, *read*, *admin*), optionally one datastore and an expiry date, and can be disabled at any time. It cannot log in to the web client. Ten failed logins within 5 minutes block the address for LBTP; failures are in the audit log. |
| Ransomware on a host | A token with *Backup only* cannot delete, prune or unprotect anything, and no token can change a finished backup: chunks and manifests are never overwritten. Such a host can only add backups. Old backups are then removed by a prune job on this server. |
| Separation of hosts | A token sees only the backup groups it wrote (*read* and *admin*: all). It may fetch only chunks that belong to a backup it opened. One thing leaks by design: when a host asks for a digest, the answer tells whether *some* backup on the datastore contains exactly this chunk. Give tenants that must not learn even that datastores of their own. |
| Integrity | Every chunk is checked against its SHA-256 when it is received, when it is verified, and by the host when it is restored. A damaged chunk is set aside and its backups are marked. |
| Encryption | In transit always (TLS 1.2+, server certificate pinned by its SHA-256 in the connection key). **Backups are not encrypted at rest**: whoever has the disk or root on this server can read them. |
| LBTP service | `lsxbs-lbtp` runs as `lsxbs` without any capability in a systemd sandbox and can write only to its database and the datastores. Sizes, names, offsets and digests received from a host are checked; names cannot leave the datastore's directory. Datastores are mounted `nosuid,nodev,noexec`. |
| Third-party packages | EPEL 9 and Rocky Extras are used at build time with a package **allowlist** (`build/packages.json`, `"only"`): only `htop`, `nload` (EPEL) and `epel-release` (Extras) can come from them, so they can never replace a Rocky package. |
| TLS | TLS 1.2+ only. The self-signed certificate (RSA-3072, SAN = hostname + IPs) is generated on first boot. You can import your own certificate and key (validated as a matching pair, hot-reloaded). HTTP on :80 only redirects. |
| Brute force | Login limited to 20 attempts per 5 min per IP. Accounts lock for 5 min after 5 failures. API rate limit 1200 requests per minute per IP. |
| Audit | Every mutating request records user, IP, action, target and result in the `audit` table (Monitor → Audit log). Agent operations are journaled. |
| Cockpit / Webmin | Excluded at install (`-cockpit*`). `install-lsxbs.sh` disables the cockpit socket and removes the service from firewalld. |
