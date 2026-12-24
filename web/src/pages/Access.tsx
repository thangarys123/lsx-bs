// SPDX-License-Identifier: GPL-2.0-only
// Access tokens of LSX-VE hosts and other LSX-BS servers to copy from.
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api } from "../api";
import { Icon } from "../icons";
import { Btn, Confirm, DataTable, ErrorBox, Field, Modal, Panel, Tabs, useAction, useAsync, useToast } from "../ui";
import { ago, bytes, ts } from "../util";

const RIGHTS: Record<string, [string, string]> = {
  prune: ["Backup and prune", "Writes, lists, restores and deletes its own backups. For an LSX-VE host whose backup jobs also remove old backups."],
  backup: ["Backup only", "Writes, lists and restores its own backups but cannot delete any: a compromised host cannot destroy them. Remove old backups with a prune job here."],
  read: ["Read all", "Lists and reads every backup, writes nothing. For the sync job of another LSX-BS."],
  admin: ["Full access", "Everything on every backup, also those of other hosts. To restore the machines of a lost host on another one."],
};

export function AccessPage() {
  const [params, setParams] = useSearchParams();
  const tab = params.get("tab") ?? "tokens";
  return (
    <div className="page">
      <div className="page-head"><h1><Icon name="key" size={20} /> Access &amp; Remotes</h1></div>
      <Tabs tabs={[["tokens", "Access tokens"], ["remotes", "Remote servers"]]} value={tab} onChange={(t) => setParams({ tab: t })} />
      {tab === "tokens" ? <Tokens /> : <Remotes />}
    </div>
  );
}

function CopyBox({ text }: { text: string }) {
  const toast = useToast();
  return (
    <div className="stack" style={{ gap: 6 }}>
      <textarea readOnly rows={4} className="mono" value={text} onFocus={(e) => e.target.select()} style={{ width: "100%", overflowWrap: "anywhere" }} aria-label="Connection key" />
      <div><Btn icon="clone" onClick={() => { navigator.clipboard?.writeText(text).then(() => toast({ kind: "success", title: "Copied" })).catch(() => {}); }}>Copy</Btn></div>
    </div>
  );
}

function ConnectionDialog({ c, onClose }: { c: any; onClose: () => void }) {
  return (
    <Modal title={`Access token ${c.token}`} icon="key" size="mid" onClose={onClose} footer={<Btn kind="primary" onClick={onClose}>Close</Btn>}>
      <div className="form">
        <div className="alert warn"><Icon name="warn" /><div className="grow">The connection key contains the secret and is shown only now. Treat it like a password.</div></div>
        {c.key ? <Field label="Connection key" help="In LSX-VE: Storage > Datastores > New datastore > LSX Backup Server, paste the key.">
          <CopyBox text={c.key} />
        </Field> : <div className="alert err"><Icon name="error" /><div className="grow">No connection key: add a datastore first, then create a new secret for this token.</div></div>}
        <div className="kv">
          <div>Address</div><div className="mono">{c.address}:{c.port} (LBTP)</div>
          <div>Datastore</div><div>{c.datastore || "—"}</div>
          <div>Token</div><div className="mono">{c.token}</div>
          <div>Secret</div><div className="mono">{c.secret}</div>
          <div>Certificate fingerprint</div><div className="mono small">{c.fingerprint || "—"}</div>
        </div>
      </div>
    </Modal>
  );
}

function Tokens() {
  const { data, error, reload } = useAsync(() => api.get<any[]>("/api/v1/tokens"));
  const [sel, setSel] = useState<string[]>([]);
  const [edit, setEdit] = useState<any | null | undefined>(undefined);
  const [shown, setShown] = useState<any | null>(null);
  const [ask, setAsk] = useState<"" | "delete" | "secret">("");
  const { run, busy } = useAction();
  const cur = data?.find((t) => String(t.id) === sel[0]);
  return (
    <>
      <div className="toolbar">
        <Btn icon="plus" onClick={() => setEdit(null)}>Create access token</Btn>
        <Btn icon="edit" disabled={!cur} onClick={() => setEdit(cur)}>Edit</Btn>
        <Btn icon="refresh" disabled={!cur} onClick={() => setAsk("secret")}>New secret</Btn>
        <Btn icon="power" disabled={!cur || busy} onClick={() => run(() => api.patch(`/api/v1/tokens/${cur.id}`, { enabled: !cur.enabled })).then(reload)}>{cur && !cur.enabled ? "Enable" : "Disable"}</Btn>
        <Btn icon="trash" kind="danger" disabled={!cur} onClick={() => setAsk("delete")}>Delete</Btn>
        <div className="grow" />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} onRetry={reload} />
      <Panel flush>
        <DataTable rowKey={(r: any) => String(r.id)} rows={data ?? []} selected={sel} onSelect={setSel} onOpen={(r: any) => setEdit(r)}
          empty="No access tokens. Create one for each LSX-VE host."
          cols={[
            { key: "name", label: "Token", sort: (r: any) => r.name, render: (r: any) => <><b>{r.name}</b>{r.comment && <div className="small muted">{r.comment}</div>}</> },
            { key: "datastore", label: "Datastore", render: (r: any) => r.datastore === "*" ? "All" : r.datastore },
            { key: "rights", label: "Rights", render: (r: any) => <span className="badge blue">{RIGHTS[r.rights]?.[0]}</span> },
            { key: "enabled", label: "Status", render: (r: any) => <span className={`status ${r.enabled && !r.expired ? "ok" : "shutoff"}`}>{r.expired ? "Expired" : r.enabled ? "Enabled" : "Disabled"}</span> },
            { key: "expires", label: "Expires", render: (r: any) => r.expires ? ts(r.expires) : "Never" },
            { key: "last_used", label: "Last used", sort: (r: any) => r.last_used ?? 0, render: (r: any) => r.last_used ? <>{ago(r.last_used)}<div className="small muted">{r.last_client || r.last_ip} {r.last_client && `(${r.last_ip})`}</div></> : "never" },
          ]} />
      </Panel>
      {edit !== undefined && <TokenDialog token={edit} onClose={() => setEdit(undefined)} onSaved={(c) => { reload(); if (c) setShown(c); }} />}
      {shown && <ConnectionDialog c={shown} onClose={() => setShown(null)} />}
      {ask === "secret" && cur && <Confirm title={`New secret for ${cur.name}`} confirmLabel="Create new secret" onClose={() => setAsk("")}
        message="The present secret stops working at once. Enter the new connection key on the host that uses this token."
        onConfirm={() => run(() => api.post(`/api/v1/tokens/${cur.id}/secret`)).then((c) => c && setShown(c))} />}
      {ask === "delete" && cur && <Confirm danger title={`Delete access token ${cur.name}`} confirmLabel="Delete" onClose={() => setAsk("")}
        message="The host can no longer connect. Its backups are kept; assign them to another token with Change owner."
        onConfirm={() => run(() => api.del(`/api/v1/tokens/${cur.id}`), "Access token deleted").then(() => { setSel([]); reload(); })} />}
    </>
  );
}

function TokenDialog({ token, onClose, onSaved }: { token: any | null; onClose: () => void; onSaved: (c?: any) => void }) {
  const stores = useAsync(() => api.get<any[]>("/api/v1/datastores"));
  const [name, setName] = useState(token?.name ?? "");
  const [ds, setDs] = useState<string>(token?.datastore ?? "");
  const [rights, setRights] = useState<string>(token?.rights ?? "prune");
  const [expires, setExpires] = useState("");
  const [comment, setComment] = useState(token?.comment ?? "");
  const { run, busy } = useAction();
  const store = ds || stores.data?.[0]?.name || "*";
  const save = async () => {
    const body: any = { name, datastore: store, rights, comment };
    if (!token && expires) body.expires = Math.floor(new Date(`${expires}T23:59:59`).getTime() / 1000);
    const r = await run(() => token ? api.patch(`/api/v1/tokens/${token.id}`, body) : api.post("/api/v1/tokens", body));
    if (r) { onClose(); onSaved(token ? undefined : r); }
  };
  return (
    <Modal title={token ? `Edit access token ${token.name}` : "Create access token"} icon="key" size="mid" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || !name} onClick={save}>{token ? "Save" : "Create"}</Btn></>}>
      <div className="form">
        <Field label="Name" help="For example the name of the LSX-VE host. Letters, digits and . _ - @"><input type="text" value={name} disabled={!!token} autoFocus onChange={(e) => setName(e.target.value)} /></Field>
        <Field label="Datastore">
          <select value={store} onChange={(e) => setDs(e.target.value)}>{(stores.data ?? []).map((d) => <option key={d.name}>{d.name}</option>)}<option value="*">All datastores</option></select>
        </Field>
        <Field label="Rights" help={RIGHTS[rights][1]}>
          <select value={rights} onChange={(e) => setRights(e.target.value)}>{Object.entries(RIGHTS).map(([k, [l]]) => <option key={k} value={k}>{l}</option>)}</select>
        </Field>
        {!token && <Field label="Expires (optional)"><input type="date" value={expires} onChange={(e) => setExpires(e.target.value)} /></Field>}
        <Field label="Comment"><input type="text" value={comment} onChange={(e) => setComment(e.target.value)} /></Field>
      </div>
    </Modal>
  );
}

function Remotes() {
  const { data, error, reload } = useAsync(() => api.get<any[]>("/api/v1/remotes"));
  const [sel, setSel] = useState<string[]>([]);
  const [edit, setEdit] = useState<any | null | undefined>(undefined);
  const [del, setDel] = useState(false);
  const [test, setTest] = useState<any | null>(null);
  const { run, busy } = useAction();
  const cur = data?.find((t) => String(t.id) === sel[0]);
  return (
    <>
      <div className="toolbar">
        <Btn icon="plus" onClick={() => setEdit(null)}>Add remote server</Btn>
        <Btn icon="edit" disabled={!cur} onClick={() => setEdit(cur)}>Edit</Btn>
        <Btn icon="health" disabled={!cur || busy} onClick={() => run(() => api.post(`/api/v1/remotes/${cur.id}/test`)).then((r) => r && setTest(r))}>Test</Btn>
        <Btn icon="trash" kind="danger" disabled={!cur} onClick={() => setDel(true)}>Remove</Btn>
        <div className="grow" />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} onRetry={reload} />
      {test && <div className="alert info"><Icon name="check" /><div className="grow">Connected to {test.hostname} ({test.server}): datastore {test.name}, {bytes(test.free)} of {bytes(test.capacity)} free.</div></div>}
      <Panel flush>
        <DataTable rowKey={(r: any) => String(r.id)} rows={data ?? []} selected={sel} onSelect={setSel} onOpen={(r: any) => setEdit(r)}
          empty="No remote servers. Add another LSX-BS to copy its backups here with a sync job."
          cols={[
            { key: "name", label: "Name", render: (r: any) => <><b>{r.name}</b>{r.comment && <div className="small muted">{r.comment}</div>}</> },
            { key: "address", label: "Address", render: (r: any) => <span className="mono">{r.address}:{r.port}</span> },
            { key: "datastore", label: "Datastore" }, { key: "token", label: "Token" },
            { key: "fingerprint", label: "Fingerprint", render: (r: any) => <span className="mono small" title={r.fingerprint}>{r.fingerprint.slice(0, 16)}…</span> },
          ]} />
      </Panel>
      {edit !== undefined && <RemoteDialog remote={edit} onClose={() => setEdit(undefined)} onSaved={reload} />}
      {del && cur && <Confirm danger title={`Remove remote server ${cur.name}`} message="Backups already copied from it are kept." confirmLabel="Remove" onClose={() => setDel(false)}
        onConfirm={() => run(() => api.del(`/api/v1/remotes/${cur.id}`), "Remote server removed").then(() => { setSel([]); reload(); })} />}
    </>
  );
}

function RemoteDialog({ remote, onClose, onSaved }: { remote: any | null; onClose: () => void; onSaved: () => void }) {
  const [name, setName] = useState(remote?.name ?? "");
  const [key, setKey] = useState("");
  const [comment, setComment] = useState(remote?.comment ?? "");
  const { run, busy } = useAction();
  const save = async () => {
    const body: any = { name, comment, ...(key ? { key } : {}) };
    const r = await run(() => remote ? api.patch(`/api/v1/remotes/${remote.id}`, body) : api.post("/api/v1/remotes", body), "Connection tested and saved");
    if (r) { onSaved(); onClose(); }
  };
  return (
    <Modal title={remote ? `Edit remote server ${remote.name}` : "Add remote server"} icon="globe" size="mid" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || !name || (!remote && !key)} onClick={save}>Test and save</Btn></>}>
      <div className="form">
        <Field label="Name"><input type="text" value={name} disabled={!!remote} onChange={(e) => setName(e.target.value)} /></Field>
        <Field label={remote ? "New connection key (optional)" : "Connection key"} help="On the other server create an access token with the right “Read all” and paste its connection key.">
          <textarea rows={4} className="mono" value={key} spellCheck={false} placeholder="lbtp://…" onChange={(e) => setKey(e.target.value)} />
        </Field>
        <Field label="Comment"><input type="text" value={comment} onChange={(e) => setComment(e.target.value)} /></Field>
      </div>
    </Modal>
  );
}
