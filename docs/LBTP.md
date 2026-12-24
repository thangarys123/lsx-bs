# LBTP/1 - LSX Backup Transfer Protocol

The protocol between an LSX-VE host (client) and LSX-BS (server), and between two backup servers (sync). The reference
implementation is `src/lsxbs/lbtp/protocol.py` (wire format and client; LSX-VE carries the same file) and
`src/lsxbs/lbtp/server.py`.

## Goals

* Send only what the server does not have. Every backup is complete, there are no chains of increments.
* One TCP connection, many requests at the same time, so that latency does not limit the speed.
* No trust in the network: TLS, a pinned certificate, and a SHA-256 for every chunk checked on both ends.

## Connection

1. TCP to port **8471**, then TLS 1.2 or later. The client compares the SHA-256 of the server's certificate with the
   fingerprint of its connection key and sends nothing if it differs. There is no certificate authority involved.
2. The client sends the 10 bytes `LBTP/1.0\r\n`; the server answers with the same.
3. The client sends `HELLO` with the name and secret of an access token, the server answers `WELCOME` or `ERROR`.

A connection key holds everything a host needs:

```
lbtp://TOKEN:SECRET@ADDRESS:PORT/DATASTORE#SHA256-FINGERPRINT-OF-THE-CERTIFICATE
```

A connection without any message for one hour is closed. After 10 failed logins within 5 minutes an address is refused.

## Frames

All numbers are big-endian. A frame is a 12-byte header and the payload (at most 8 MiB):

| Field | Size | |
|---|---|---|
| type | u8 | see below |
| flags | u8 | 0 |
| reserved | u16 | 0 |
| request id | u32 | chosen by the client; the answer carries the same id |
| length | u32 | of the payload |

Answers may arrive in any order.

| Type | Name | Direction | Payload |
|---|---|---|---|
| 0x01 | HELLO | client | JSON: `version`, `token`, `secret`, `client` |
| 0x02 | WELCOME | server | JSON: `version`, `server`, `hostname`, `rights`, `datastore`, `chunk_size` |
| 0x03 | CALL | client | JSON: `op` and its arguments |
| 0x04 | REPLY | server | JSON result of a CALL |
| 0x05 | ERROR | server | JSON: `code`, `message` |
| 0x10 | QUERY | client | up to 4096 SHA-256 digests (32 bytes each) |
| 0x11 | HAVE | server | one bit per digest, lowest bit first: 1 = the server has the chunk |
| 0x12 | CHUNK | both | digest + chunk container (to the server); container alone (answer to GET_CHUNK) |
| 0x13 | ACK | server | empty |
| 0x14 | INDEX | client | u16 file number + index entries |
| 0x15 | BLOB | both | u16 length of the name + name + container (to the server); the content asked for by a CALL |
| 0x20 | GET_CHUNK | client | digest |

Error codes: `auth`, `forbidden`, `not_found`, `conflict`, `invalid`, `corrupt`, `protocol`, `internal`.

## Chunks

A disk is cut every 4 MiB. The files of a container travel as one tar stream that is cut at file borders, so a changed
file does not move the borders of all files after it. A chunk is named by the SHA-256 of its content.

On the wire and on disk a chunk is a container: `LBC1`, codec (u8: 0 = as it is, 1 = zlib), 3 zero bytes, size of the
content (u32), CRC-32 of the stored bytes (u32), stored bytes. Content that does not shrink is stored as it is. The
server unpacks every chunk it receives and compares its SHA-256 before it is stored; the client does so on restore.

An **index** describes a disk or archive: for every chunk the end offset in the stream (u64) and its SHA-256. A chunk of
zeros is never read from the server again: the client recognises its digest.

## Writing a backup

```
CALL begin {datastore, type: vm|ct, id, time: YYYYMMDDTHHMMSSZ, meta}
for every chunk:   QUERY -> HAVE,  and only if it is missing   CHUNK -> ACK
CALL index_open {name, kind: disk|archive, size} -> {file}
INDEX ... -> ACK   (pages of up to 32768 entries)
CALL index_close {file, count}
BLOB -> ACK        (small files: the definition of the machine, UEFI variables)
CALL finish {stats}
```

The server refuses an index that names a chunk which was neither found nor sent in this session. The backup becomes
visible with `finish`; when the connection ends before that, it is discarded (its chunks stay until the next garbage
collection, so a repeated backup does not send them again). `abort` discards it at once.

## Reading a backup

`open` returns the manifest. `blob_read` returns a small file, `index_read {name, start, count}` a page of an index.
`GET_CHUNK` returns chunks of the indexes this connection has read; tokens with the right *read* or *admin* may ask for
any chunk of the datastore.

## Other calls

| Call | |
|---|---|
| `ping`, `status {datastore}` | server time; capacity, free space, deduplication factor |
| `groups`, `snapshots {type, id}` | the machines and their backups the token may see |
| `prune {type, id, keep, dry_run}` | delete old backups by the rules last, hourly, daily, weekly, monthly, yearly |
| `delete`, `set_notes`, `set_protected` | one backup |

## Rights

A group (all backups of one machine) belongs to the token that wrote its first backup.

| Right | May |
|---|---|
| backup | write backups; list, restore, protect and annotate its own ones |
| prune | backup + delete, prune and unprotect its own ones |
| read | list and restore every backup of the datastore (for the sync of another LSX-BS) |
| admin | everything on every backup of the datastore |

## Versions

`LBTP/1.0` is the first version. A change that an older side cannot understand gets a new preamble.
