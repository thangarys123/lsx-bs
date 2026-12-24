// SPDX-License-Identifier: GPL-2.0-only
import { useEffect } from "react";
import { useNavigate } from "react-router-dom";
import { api, enc } from "../api";
import { Icon } from "../icons";
import { useLive } from "../live";
import { useSession } from "../session";
import { Btn, DataTable, ErrorBox, Loading, Meter, Panel, useAsync } from "../ui";
import { ago, bytes, duration, ts } from "../util";

export interface Transfer {
  id: string; kind: "read" | "write"; datastore: string; type: string; backup_id: string; time: string; name: string; owner: string; started: number;
}

/** Running backups and restores; refreshed every few seconds while something runs. */
export function Transfers() {
  const { storeVersion } = useLive();
  const { data, reload } = useAsync(() => api.get<Transfer[]>("/api/v1/transfers"), [storeVersion]);
  useEffect(() => {
    const t = setInterval(reload, 5000);
    return () => clearInterval(t);
  }, [reload]);
  return (
    <Panel flush title="Running transfers" icon="upload">
      <DataTable rowKey={(r: Transfer) => r.id} rows={data ?? []} empty="No backup or restore is running"
        cols={[
          { key: "name", label: "Machine", render: (r: Transfer) => <><Icon name={r.type === "ct" ? "container" : "vm"} size={13} style={{ verticalAlign: -2, marginRight: 6 }} /><b>{r.name || r.backup_id}</b></> },
          { key: "kind", label: "Direction", render: (r: Transfer) => r.kind === "write" ? <span className="badge blue">Backup</span> : <span className="badge">Restore / copy</span> },
          { key: "datastore", label: "Datastore" },
          { key: "owner", label: "Access token" },
          { key: "started", label: "Running for", render: (r: Transfer) => duration(Date.now() / 1000 - r.started) },
        ]} />
    </Panel>
  );
}

export function Dashboard() {
  const { can } = useSession();
  const { storeVersion, samples } = useLive();
  const nav = useNavigate();
  const stores = useAsync(() => api.get<any[]>("/api/v1/datastores"), [storeVersion]);
  const ov = useAsync(() => api.get<any>("/api/v1/overview"), [storeVersion]);
  if (!can("datastore.view")) return <div className="page"><div className="empty-state"><h3>No access</h3></div></div>;
  if (stores.error) return <div className="page"><ErrorBox error={stores.error} onRetry={stores.reload} /></div>;
  if (!stores.data || !ov.data) return <Loading />;
  const ds = stores.data;
  const sum = (f: (d: any) => number) => ds.reduce((n, d) => n + (f(d) || 0), 0);
  const logical = sum((d) => d.gc?.logical_bytes), stored = sum((d) => d.gc?.bytes);
  const today = ov.data.days.reduce((a: any, d: any) => ({ backups: a.backups + d.backups, sent: a.sent + d.sent }), { backups: 0, sent: 0 });
  const host = samples[samples.length - 1];
  return (
    <div className="page">
      <div className="page-head"><h1><Icon name="monitor" size={20} /> Dashboard</h1></div>
      {!ds.length && (
        <Panel title="Get started" icon="info">
          <div className="stack">
            <div><b>1. Add a datastore</b> — the place where the backups are stored: a disk of this server, an NFS share, or a directory on the system disk.</div>
            <div><b>2. Create an access token</b> for each LSX-VE host. You get a connection key.</div>
            <div><b>3. In LSX-VE</b> open Storage &gt; Datastores &gt; New datastore, choose <b>LSX Backup Server</b> and paste the connection key.</div>
            {can("datastore.manage") && <div><Btn kind="primary" icon="plus" onClick={() => nav("/datastores?add=1")}>Add datastore</Btn></div>}
          </div>
        </Panel>
      )}
      {ds.length > 0 && !ov.data.tokens && can("access.manage") && (
        <div className="alert info"><Icon name="info" /><div className="grow">No LSX-VE host can connect yet. Create an access token and paste its connection key in LSX-VE (Storage &gt; Datastores &gt; New datastore).</div>
          <Btn size="sm" icon="key" onClick={() => nav("/access")}>Access tokens</Btn></div>
      )}
      <div className="stats" style={{ marginBottom: 12 }}>
        <div className="stat"><div className="label">Backups</div><div className="value">{sum((d) => d.counts?.snapshots)}</div><div className="hint">of {sum((d) => d.counts?.groups)} machines</div></div>
        <div className="stat"><div className="label">Last 14 days</div><div className="value">{today.backups}</div><div className="hint">{bytes(today.sent)} transferred</div></div>
        <div className="stat"><div className="label">Deduplication</div><div className="value">{stored ? `${(logical / stored).toFixed(1)}×` : "—"}</div>
          <div className="hint">{stored ? `${bytes(logical)} in ${bytes(stored)}` : "known after the first garbage collection"}</div></div>
        <div className="stat"><div className="label">CPU / memory</div><div className="value">{host ? `${host.cpu.toFixed(0)}% / ${host.mem.toFixed(0)}%` : "—"}</div><div className="hint">of this server</div></div>
      </div>
      {ds.length > 0 && <Panel title="Datastores" icon="storage">
        <div className="grid c3">
          {ds.map((d) => (
            <div key={d.name} style={{ cursor: "pointer" }} onClick={() => nav(`/datastores/${enc(d.name)}`)}>
              {d.available ? <Meter icon="storage" label={d.name + (d.maintenance ? " (maintenance)" : "")} used={d.used} total={d.capacity} fmt={bytes} />
                : <div className="alert err"><Icon name="error" /><div className="grow"><b>{d.name}</b> is not available. Is its disk or share mounted?</div></div>}
            </div>
          ))}
        </div>
      </Panel>}
      <Transfers />
      <div className="grid c2">
        <Panel flush title="Latest backups" icon="snapshot">
          <DataTable rowKey={(r: any) => `${r.datastore}/${r.id}/${r.time}`} rows={ov.data.recent} empty="No backups yet"
            onOpen={(r: any) => nav(`/datastores/${enc(r.datastore)}?group=${enc(`${r.type}/${r.id}`)}`)}
            cols={[
              { key: "name", label: "Machine", render: (r: any) => <><Icon name={r.type === "ct" ? "container" : "vm"} size={13} style={{ verticalAlign: -2, marginRight: 6 }} />{r.name}</> },
              { key: "epoch", label: "Time", render: (r: any) => <span title={ts(r.epoch)} className="nowrap">{ago(r.epoch)}</span> },
              { key: "size", label: "Size", num: true, render: (r: any) => bytes(r.size) },
              { key: "sent", label: "Transferred", num: true, render: (r: any) => bytes(r.stats.sent) },
            ]} />
        </Panel>
        <div>
          <Panel flush title="Machines without a backup for more than 7 days" icon="warn">
            <DataTable rowKey={(r: any) => `${r.datastore}/${r.id}`} rows={ov.data.stale} empty="None"
              cols={[{ key: "name", label: "Machine" }, { key: "datastore", label: "Datastore" }, { key: "last", label: "Last backup", render: (r: any) => ago(r.last) }]} />
          </Panel>
          <Panel flush title="Failed in the last 3 days" icon="error">
            <DataTable rowKey={(r: any) => r.id} rows={ov.data.failed} empty="Nothing failed"
              cols={[{ key: "description", label: "Task" }, { key: "message", label: "Reason", render: (r: any) => <span className="small">{r.message}</span> },
                { key: "created", label: "Time", render: (r: any) => <span className="nowrap">{ago(r.created)}</span> }]} />
          </Panel>
        </div>
      </div>
    </div>
  );
}
