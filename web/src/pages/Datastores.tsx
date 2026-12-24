// SPDX-License-Identifier: GPL-2.0-only
import { useEffect, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, enc } from "../api";
import { Icon } from "../icons";
import { useLive } from "../live";
import { useSession } from "../session";
import { Btn, Confirm, DataTable, ErrorBox, Field, Loading, Meter, Modal, Panel, Tabs, useAction, useAsync } from "../ui";
import { ago, bytes, duration, pct, ts } from "../util";
import { Transfers } from "./Dashboard";
import { JobTable, Keep, KeepFields } from "./Jobs";

const KIND: Record<string, string> = { dir: "Directory", disk: "Disk", nfs: "NFS" };

function DsState({ d }: { d: any }) {
  return !d.available ? <span className="status error">Not available</span> : d.maintenance ? <span className="status warning">Maintenance</span> : <span className="status ok">Online</span>;
}

export function Datastores() {
  const { can } = useSession();
  const { storeVersion } = useLive();
  const nav = useNavigate();
  const [params, setParams] = useSearchParams();
  const { data, error, reload } = useAsync(() => api.get<any[]>("/api/v1/datastores"), [storeVersion]);
  const [sel, setSel] = useState<string[]>([]);
  const [tab, setTab] = useState("list");
  const [add, setAdd] = useState<any | null>(params.get("add") ? {} : null);
  const [remove, setRemove] = useState(false);
  const { run, busy } = useAction();
  const cur = data?.find((d) => d.name === sel[0]);
  const m = can("datastore.manage");
  const close = () => { setAdd(null); if (params.get("add")) setParams({}); };
  return (
    <div className="page">
      <div className="page-head"><h1><Icon name="storage" size={20} /> Datastores</h1></div>
      {m && <Tabs tabs={[["list", "Datastores"], ["disks", "Disks"]]} value={tab} onChange={setTab} />}
      {tab === "disks" ? <Disks onUse={(kind, x) => setAdd({ kind, ...x })} /> : <>
        <div className="toolbar">
          <Btn icon="plus" disabled={!m} onClick={() => setAdd({})}>Add datastore</Btn>
          <Btn icon="folder" disabled={!cur} onClick={() => nav(`/datastores/${enc(cur.name)}`)}>Open</Btn>
          <Btn icon="manage" disabled={!m || !cur || busy} onClick={() => run(() => api.patch(`/api/v1/datastores/${enc(cur.name)}`, { maintenance: !cur.maintenance })).then(reload)}>
            {cur?.maintenance ? "End maintenance" : "Maintenance mode"}</Btn>
          <Btn icon="trash" kind="danger" disabled={!m || !cur} onClick={() => setRemove(true)}>Remove</Btn>
          <div className="grow" />
          <Btn icon="refresh" onClick={reload}>Refresh</Btn>
        </div>
        <ErrorBox error={error} onRetry={reload} />
        <Panel flush>
          <DataTable rowKey={(r: any) => r.name} rows={data ?? []} selected={sel} onSelect={setSel} onOpen={(r: any) => nav(`/datastores/${enc(r.name)}`)} empty="No datastores"
            cols={[
              { key: "name", label: "Name", sort: (r: any) => r.name, render: (r: any) => <><b>{r.name}</b>{r.comment && <div className="small muted">{r.comment}</div>}</> },
              { key: "state", label: "State", render: (r: any) => <DsState d={r} /> },
              { key: "kind", label: "Type", render: (r: any) => KIND[r.kind] ?? r.kind },
              { key: "capacity", label: "Capacity", num: true, render: (r: any) => bytes(r.capacity) },
              { key: "free", label: "Free", num: true, render: (r: any) => bytes(r.free) },
              { key: "used", label: "Used", render: (r: any) => {
                const p = r.capacity ? (r.used / r.capacity) * 100 : 0;
                return <span className="row" style={{ gap: 8 }}><span className={`bar ${p >= 90 ? "err" : p >= 75 ? "warn" : ""}`} style={{ width: 90, marginTop: 0 }}><i style={{ width: `${p}%` }} /></span>{pct(p)}</span>;
              } },
              { key: "groups", label: "Machines", num: true, render: (r: any) => r.counts?.groups ?? "—" },
              { key: "snapshots", label: "Backups", num: true, render: (r: any) => r.counts?.snapshots ?? "—" },
              { key: "dedup", label: "Dedup.", num: true, render: (r: any) => r.gc?.dedup ? `${r.gc.dedup.toFixed(1)}×` : "—" },
              { key: "source", label: "Location", render: (r: any) => <span className="mono small">{r.source || r.path}</span> },
            ]} />
        </Panel>
      </>}
      {add && <AddDatastore initial={add} onClose={close} />}
      {remove && cur && <Confirm danger typed={cur.name} title={`Remove datastore ${cur.name}`} confirmLabel="Remove" onClose={() => setRemove(false)}
        message="The datastore and its jobs are removed from LSX-BS and its disk or share is unmounted. The backups are NOT erased; the datastore can be added again later."
        onConfirm={() => run(() => api.del(`/api/v1/datastores/${enc(cur.name)}`), "Datastore removed").then(() => { setSel([]); reload(); })} />}
    </div>
  );
}

function AddDatastore({ initial, onClose }: { initial: any; onClose: () => void }) {
  const [kind, setKind] = useState<string>(initial.kind ?? "disk");
  const [name, setName] = useState("");
  const [dev, setDev] = useState<string>(initial.device ?? "");
  const [part, setPart] = useState<string>(initial.partition ?? "");
  const [fs, setFs] = useState("xfs");
  const [confirm, setConfirm] = useState("");
  const [server, setServer] = useState("");
  const [exp, setExp] = useState("");
  const [comment, setComment] = useState("");
  const disks = useAsync(() => api.get<any[]>("/api/v1/disks"));
  const { run, busy } = useAction();
  const free = (disks.data ?? []).filter((d) => !d.check?.in_use);
  const parts = free.flatMap((d) => (d.children ?? []).filter((p: any) => ["xfs", "ext4"].includes(p.fstype) && !p.mountpoint).map((p: any) => ({ ...p, disk: d })));
  const device = dev || free[0]?.name || "", partition = part || parts[0]?.name || "";
  const old = free.find((d) => d.name === device)?.check?.existing_data ?? [];
  const ok = name && (kind === "disk" ? device && confirm === `/dev/${device}` : kind === "attach" ? partition : kind === "nfs" ? server && exp : true);
  const submit = () => {
    const body: any = { kind, name, comment };
    if (kind === "disk") Object.assign(body, { device, filesystem: fs, confirm });
    if (kind === "attach") body.partition = partition;
    if (kind === "nfs") Object.assign(body, { server, export: exp });
    run(() => api.post("/api/v1/datastores", body), "Adding the datastore").then((r) => r && onClose());
  };
  return (
    <Modal title="Add datastore" icon="storage" size="mid" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind={kind === "disk" ? "danger solid" : "primary"} disabled={busy || !ok} onClick={submit}>{kind === "disk" ? "Erase disk and add" : "Add"}</Btn></>}>
      <div className="form">
        <Field label="Location">
          <select value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="disk">Empty disk of this server (will be erased)</option>
            <option value="attach">Disk that already holds an LSX-BS datastore</option>
            <option value="nfs">NFS share</option>
            <option value="dir">Directory on the system disk</option>
          </select>
        </Field>
        <Field label="Name" help="Letters, digits and . _ -"><input type="text" value={name} autoFocus onChange={(e) => setName(e.target.value)} /></Field>
        {(kind === "disk" || kind === "attach") && <ErrorBox error={disks.error} onRetry={disks.reload} />}
        {kind === "disk" && (disks.data && !free.length ? <div className="alert warn"><Icon name="warn" /><div className="grow">Every disk of this server is in use.</div></div> : <>
          <div className="row" style={{ gap: 12 }}>
            <Field label="Disk"><select value={device} onChange={(e) => { setDev(e.target.value); setConfirm(""); }}>{free.map((d) => <option key={d.name} value={d.name}>/dev/{d.name} — {bytes(d.size)} {d.model ?? ""}</option>)}</select></Field>
            <Field label="File system"><select value={fs} onChange={(e) => setFs(e.target.value)}><option value="xfs">XFS</option><option value="ext4">ext4</option></select></Field>
          </div>
          <div className="alert warn"><Icon name="warn" /><div className="grow">All data on the disk is erased.{old.length > 0 && <> It contains: {old.join(", ")}.</>}</div></div>
          <Field label={<>Type <code>/dev/{device}</code> to confirm</>}><input type="text" value={confirm} spellCheck={false} onChange={(e) => setConfirm(e.target.value)} /></Field>
        </>)}
        {kind === "attach" && (disks.data && !parts.length ? <div className="alert warn"><Icon name="warn" /><div className="grow">No unused XFS or ext4 partition was found.</div></div> :
          <Field label="Partition" help="Nothing is erased; the backups on it are available again."><select value={partition} onChange={(e) => setPart(e.target.value)}>{parts.map((p) => <option key={p.name} value={p.name}>/dev/{p.name} — {bytes(p.size)} {p.fstype} {p.label ?? ""}</option>)}</select></Field>)}
        {kind === "nfs" && <div className="row" style={{ gap: 12 }}>
          <Field label="NFS server"><input type="text" value={server} onChange={(e) => setServer(e.target.value)} /></Field>
          <Field label="Export path"><input type="text" value={exp} placeholder="/exports/backup" onChange={(e) => setExp(e.target.value)} /></Field>
        </div>}
        {kind === "dir" && <div className="small muted">Stored in /lsxbs/datastores/{name || "<name>"}. A separate disk is safer: it survives a new installation of the system.</div>}
        <Field label="Comment"><input type="text" value={comment} onChange={(e) => setComment(e.target.value)} /></Field>
        <div className="small muted">A daily garbage collection and a weekly verification are set up for the new datastore; change them under Jobs.</div>
      </div>
    </Modal>
  );
}

function Disks({ onUse }: { onUse: (kind: string, x: any) => void }) {
  const { data, error, reload } = useAsync(() => api.get<any[]>("/api/v1/disks"));
  const [sel, setSel] = useState<string[]>([]);
  const [smart, setSmart] = useState<any | null>(null);
  const { run, busy } = useAction();
  const cur = data?.find((d) => d.name === sel[0]);
  return (
    <>
      <div className="toolbar">
        <Btn icon="plus" disabled={!cur || cur.check?.in_use} onClick={() => onUse("disk", { device: cur.name })}>Create datastore on disk</Btn>
        <Btn icon="health" disabled={!cur || busy} onClick={() => run(() => api.get(`/api/v1/disks/${enc(cur.name)}/smart`)).then((r) => r && setSmart({ ...r, dev: cur.name }))}>SMART</Btn>
        <div className="grow" />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} onRetry={reload} />
      <Panel flush>
        <DataTable rowKey={(r: any) => r.name} rows={data ?? []} selected={sel} onSelect={setSel} empty="No disks"
          cols={[
            { key: "name", label: "Device", render: (r: any) => <b className="mono">/dev/{r.name}</b> },
            { key: "model", label: "Model", render: (r: any) => `${r.vendor?.trim() ?? ""} ${r.model ?? ""}`.trim() || "—" },
            { key: "serial", label: "Serial number", render: (r: any) => <span className="mono small">{r.serial ?? "—"}</span> },
            { key: "size", label: "Size", num: true, render: (r: any) => bytes(r.size) },
            { key: "check", label: "Use", render: (r: any) => r.check?.in_use ? <span className="small">{r.check.reasons.join("; ")}</span> : r.check?.existing_data?.length ? <span className="small muted">not used; contains {r.check.existing_data.join(", ")}</span> : <span className="badge green">free</span> },
          ]} />
      </Panel>
      {smart && <Modal title={`SMART /dev/${smart.dev}`} icon="health" size="wide" onClose={() => setSmart(null)}>
        {!smart.available ? <div className="muted">{smart.message ?? "The disk does not report SMART data."}</div> : <>
          <div className="kv" style={{ marginBottom: 12 }}>
            <div>Health</div><div><span className={`status ${smart.passed === false ? "error" : "ok"}`}>{smart.passed === false ? "Failing" : "Passed"}</span></div>
            <div>Model</div><div>{smart.model ?? "—"}</div><div>Temperature</div><div>{smart.temperature ? `${smart.temperature} °C` : "—"}</div>
            <div>Power-on time</div><div>{smart.power_on_hours ? `${smart.power_on_hours} h` : "—"}</div>
            {smart.nvme && <><div>Wear</div><div>{smart.nvme.percentage_used}%</div><div>Media errors</div><div>{smart.nvme.media_errors}</div></>}
          </div>
          {smart.attributes.length > 0 && <DataTable rowKey={(r: any) => String(r.id)} rows={smart.attributes} cols={[{ key: "id", label: "ID", num: true }, { key: "name", label: "Attribute" }, { key: "value", label: "Value", num: true },
            { key: "worst", label: "Worst", num: true }, { key: "thresh", label: "Threshold", num: true }, { key: "raw", label: "Raw" }, { key: "failing", label: "", render: (r: any) => r.failing ? <span className="badge red">failing</span> : "" }]} />}
        </>}
      </Modal>}
    </>
  );
}

/* ------------------------------------------------------------------ one datastore */
export function DatastoreView() {
  const { name = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const { storeVersion } = useLive();
  const group = params.get("group");
  const tab = group ? "backups" : params.get("tab") ?? "backups";
  const { data: d, error, reload } = useAsync(() => api.get<any>(`/api/v1/datastores/${enc(name)}`), [name, storeVersion]);
  if (error) return <div className="page"><ErrorBox error={error} onRetry={reload} /></div>;
  if (!d || d.name !== name) return <Loading />;
  return (
    <div className="page">
      <div className="page-head"><h1><Icon name="storage" size={20} /> {d.name}</h1> <DsState d={d} /></div>
      <Tabs tabs={[["backups", "Backups"], ["summary", "Summary"], ["jobs", "Jobs"]]} value={tab} onChange={(t) => setParams({ tab: t })} />
      {!d.available && <div className="alert err"><Icon name="error" /><div className="grow">The datastore is not available. Check that its disk or share ({d.source || d.path}) is connected and mounted.</div></div>}
      {tab === "backups" && d.available && (group ? <Group ds={name} group={group} onBack={() => setParams({})} /> : <Groups ds={name} onOpen={(g) => setParams({ group: g })} />)}
      {tab === "summary" && <Summary d={d} />}
      {tab === "jobs" && <JobTable datastore={name} />}
    </div>
  );
}

function Summary({ d }: { d: any }) {
  const gc = d.gc ?? {};
  return (
    <>
      <div className="grid c2">
        <Panel title="Capacity" icon="storage">
          <Meter label="Used" used={d.used} total={d.capacity} fmt={bytes} />
          <div className="kv" style={{ marginTop: 12 }}>
            <div>Machines</div><div>{d.counts?.groups ?? "—"}</div>
            <div>Backups</div><div>{d.counts?.snapshots ?? "—"}</div>
            <div>Last backup</div><div>{d.counts?.last_backup ? `${ts(d.counts.last_backup)} (${ago(d.counts.last_backup)})` : "—"}</div>
            <div>Type</div><div>{KIND[d.kind]}</div>
            <div>Location</div><div className="mono small">{d.source && <>{d.source} → </>}{d.path}</div>
            <div>Comment</div><div>{d.comment || "—"}</div>
          </div>
        </Panel>
        <Panel title="Last garbage collection" icon="refresh">
          {!gc.finished ? <div className="muted">Not run yet.</div> : <div className="kv">
            <div>Finished</div><div>{ts(gc.finished)}, after {duration(gc.finished - gc.started)}</div>
            <div>Deduplication</div><div><b>{gc.dedup ? `${gc.dedup.toFixed(2)}×` : "—"}</b></div>
            <div>Backed-up data</div><div>{bytes(gc.logical_bytes)}</div>
            <div>Stored</div><div>{bytes(gc.bytes)} in {gc.chunks} chunks</div>
            <div>Removed</div><div>{bytes(gc.removed_bytes)} in {gc.removed} chunks</div>
            <div>Too new to remove</div><div>{bytes(gc.pending_bytes)} in {gc.pending} chunks</div>
            {gc.missing > 0 && <><div>Missing chunks</div><div><span className="badge red">{gc.missing}</span></div></>}
          </div>}
        </Panel>
      </div>
      <Transfers />
    </>
  );
}

function VerifyState({ v }: { v: any }) {
  if (!v) return <span className="muted">not yet</span>;
  return v.state === "ok" ? <span className="status ok" title={ts(v.time)}>OK</span> : <span className="status error" title={(v.errors ?? []).join("\n")}>Damaged</span>;
}

function Groups({ ds, onOpen }: { ds: string; onOpen: (g: string) => void }) {
  const { can } = useSession();
  const { storeVersion } = useLive();
  const { data, error, reload } = useAsync(() => api.get<any[]>(`/api/v1/datastores/${enc(ds)}/groups`), [ds, storeVersion]);
  const [sel, setSel] = useState<string[]>([]);
  const [filter, setFilter] = useState("");
  const [ask, setAsk] = useState<"" | "delete" | "owner" | "prune">("");
  const { run } = useAction();
  const cur = data?.find((g) => `${g.type}/${g.id}` === sel[0]);
  const url = cur && `/api/v1/datastores/${enc(ds)}/groups/${cur.type}/${enc(cur.id)}`;
  const m = can("backup.manage");
  return (
    <>
      <div className="toolbar">
        <Btn icon="folder" disabled={!cur} onClick={() => onOpen(sel[0])}>Show backups</Btn>
        <Btn icon="clock" disabled={!m || !cur} onClick={() => setAsk("prune")}>Prune</Btn>
        <Btn icon="user" disabled={!m || !cur || !can("access.manage")} onClick={() => setAsk("owner")}>Change owner</Btn>
        <Btn icon="trash" kind="danger" disabled={!m || !cur} onClick={() => setAsk("delete")}>Delete all backups</Btn>
        <div className="grow" />
        <input type="search" placeholder="Filter" style={{ width: 170 }} value={filter} onChange={(e) => setFilter(e.target.value)} />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} onRetry={reload} />
      <Panel flush>
        <DataTable rowKey={(r: any) => `${r.type}/${r.id}`} rows={data ?? []} filter={filter} selected={sel} onSelect={setSel} onOpen={(r: any) => onOpen(`${r.type}/${r.id}`)}
          empty="No backups yet. Back up a VM or container from an LSX-VE host."
          cols={[
            { key: "name", label: "Machine", sort: (r: any) => r.name.toLowerCase(), render: (r: any) => <><Icon name={r.type === "ct" ? "container" : "vm"} size={14} style={{ verticalAlign: -2, marginRight: 6 }} /><b>{r.name}</b></> },
            { key: "type", label: "Type", sort: (r: any) => r.type, render: (r: any) => r.type === "ct" ? "Container" : "Virtual machine" },
            { key: "host", label: "Host", sort: (r: any) => r.host },
            { key: "count", label: "Backups", num: true, sort: (r: any) => r.count },
            { key: "last", label: "Last backup", sort: (r: any) => r.last, render: (r: any) => <span title={ts(r.last)}>{ago(r.last)}</span> },
            { key: "size", label: "Size", num: true, sort: (r: any) => r.size, render: (r: any) => bytes(r.size) },
            { key: "verify", label: "Verified", render: (r: any) => r.failed ? <span className="status error">{r.failed} damaged</span> : <VerifyState v={r.verify} /> },
            { key: "owner", label: "Owner", sort: (r: any) => r.owner },
          ]} />
      </Panel>
      {ask === "prune" && cur && <PruneDialog url={url!} name={cur.name} onClose={() => setAsk("")} onDone={reload} />}
      {ask === "owner" && cur && <OwnerDialog url={url!} g={cur} onClose={() => setAsk("")} onDone={reload} />}
      {ask === "delete" && cur && <Confirm danger typed={cur.name} title={`Delete all backups of ${cur.name}`} message={`${cur.count} backups are deleted. This cannot be undone.`} confirmLabel="Delete" onClose={() => setAsk("")}
        onConfirm={() => run(() => api.del(url!), "Backups deleted").then(() => { setSel([]); reload(); })} />}
    </>
  );
}

function OwnerDialog({ url, g, onClose, onDone }: { url: string; g: any; onClose: () => void; onDone: () => void }) {
  const tokens = useAsync(() => api.get<any[]>("/api/v1/tokens"));
  const [owner, setOwner] = useState(g.owner);
  const { run, busy } = useAction();
  return (
    <Modal title={`Owner of ${g.name}`} icon="user" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || owner === g.owner} onClick={() => run(() => api.patch(url, { owner }), "Owner changed").then((r) => { if (r) { onDone(); onClose(); } })}>Change</Btn></>}>
      <div className="form">
        <Field label="Access token" help="The host with this token sees, restores and continues these backups. Use it when a machine moved to another host.">
          <select value={owner} onChange={(e) => setOwner(e.target.value)}>
            {!(tokens.data ?? []).some((t) => t.name === g.owner) && <option value={g.owner}>{g.owner} (no such token)</option>}
            {(tokens.data ?? []).map((t) => <option key={t.id}>{t.name}</option>)}
          </select>
        </Field>
      </div>
    </Modal>
  );
}

function PruneDialog({ url, name, onClose, onDone }: { url: string; name: string; onClose: () => void; onDone: () => void }) {
  const [keep, setKeep] = useState<Keep>({ last: 3, daily: 7, weekly: 4, monthly: 6 });
  const [plan, setPlan] = useState<any[] | null>(null);
  const { run, busy } = useAction();
  const key = JSON.stringify(keep);
  useEffect(() => {
    const t = setTimeout(() => api.post(`${url}/prune`, { keep, dry_run: true }).then((r) => setPlan(r.plan)).catch(() => setPlan(null)), 250);
    return () => clearTimeout(t);
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps
  const n = plan?.filter((p) => !p.keep).length ?? 0;
  return (
    <Modal title={`Prune ${name}`} icon="clock" size="mid" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="danger solid" disabled={busy || !n} onClick={() => run(() => api.post(`${url}/prune`, { keep, dry_run: false }), `${n} backups deleted`).then((r) => { if (r) { onDone(); onClose(); } })}>Delete {n} backups</Btn></>}>
      <div className="form">
        <KeepFields value={keep} onChange={setKeep} />
        <div style={{ maxHeight: 300, overflow: "auto" }}>
          <DataTable rowKey={(r: any) => r.time} rows={plan ?? []} cols={[{ key: "time", label: "Backup", render: (r: any) => ts(epoch(r.time)) },
            { key: "keep", label: "Result", render: (r: any) => r.keep ? <span className="status ok">keep ({r.reason})</span> : <span className="status error">delete</span> }]} />
        </div>
      </div>
    </Modal>
  );
}

const epoch = (t: string) => Date.UTC(+t.slice(0, 4), +t.slice(4, 6) - 1, +t.slice(6, 8), +t.slice(9, 11), +t.slice(11, 13), +t.slice(13, 15)) / 1000;

function Group({ ds, group, onBack }: { ds: string; group: string; onBack: () => void }) {
  const { can } = useSession();
  const { storeVersion } = useLive();
  const [type, id] = [group.slice(0, group.indexOf("/")), group.slice(group.indexOf("/") + 1)];
  const url = `/api/v1/datastores/${enc(ds)}/groups/${type}/${enc(id)}`;
  const { data, error, reload } = useAsync(() => api.get<any[]>(`${url}/snapshots`), [url, storeVersion]);
  const [sel, setSel] = useState<string[]>([]);
  const [ask, setAsk] = useState<"" | "delete" | "notes">("");
  const [notes, setNotes] = useState("");
  const { run, busy } = useAction();
  const cur = data?.find((s) => s.time === sel[0]);
  const m = can("backup.manage");
  const su = cur && `${url}/snapshots/${cur.time}`;
  return (
    <>
      <div className="toolbar">
        <Btn onClick={onBack}>← All machines</Btn>
        <div className="sep" />
        <Btn icon="check" disabled={!cur || !can("jobs.manage") || busy} onClick={() => run(() => api.post(`${su}/verify`), "Verification started")}>Verify</Btn>
        <Btn icon="shield" disabled={!m || !cur || busy} onClick={() => run(() => api.patch(su!, { protected: !cur.protected })).then(reload)}>{cur?.protected ? "Remove protection" : "Protect"}</Btn>
        <Btn icon="edit" disabled={!m || !cur} onClick={() => { setNotes(cur.notes); setAsk("notes"); }}>Notes</Btn>
        <Btn icon="trash" kind="danger" disabled={!m || !cur || cur.protected} onClick={() => setAsk("delete")}>Delete</Btn>
        <div className="grow" />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} onRetry={reload} />
      {!data ? <Loading /> : <Panel flush title={<>{data[0]?.meta?.name ?? id}</>} icon={type === "ct" ? "container" : "vm"}>
        <DataTable rowKey={(r: any) => r.time} rows={data} selected={sel} onSelect={setSel} empty="No backups"
          cols={[
            { key: "epoch", label: "Backup", sort: (r: any) => r.epoch, render: (r: any) => <><b className="nowrap">{ts(r.epoch)}</b> {r.protected && <span className="badge amber">protected</span>}{r.notes && <div className="small muted">{r.notes}</div>}</> },
            { key: "size", label: "Size", num: true, sort: (r: any) => r.size, render: (r: any) => bytes(r.size) },
            { key: "sent", label: "Transferred", num: true, render: (r: any) => bytes(r.stats?.sent) },
            { key: "duration", label: "Duration", num: true, render: (r: any) => r.stats?.duration !== undefined ? (r.stats.duration < 60 ? `${Math.round(r.stats.duration)} s` : duration(r.stats.duration)) : "—" },
            { key: "mode", label: "Mode", render: (r: any) => r.meta?.mode ?? "—" },
            { key: "host", label: "Host", render: (r: any) => r.meta?.host ?? "—" },
            { key: "files", label: "Content", render: (r: any) => <span className="small">{r.files.filter((f: any) => f.kind !== "blob").map((f: any) => `${f.name} (${bytes(f.size, 0)})`).join(", ")}</span> },
            { key: "verify", label: "Verified", render: (r: any) => <VerifyState v={r.verify} /> },
          ]} />
      </Panel>}
      {data?.find((s) => s.verify?.state === "failed") && <div className="alert err"><Icon name="error" /><div className="grow">A damaged backup cannot be restored completely. Start a new backup of the machine: it stores the damaged data again.</div></div>}
      {ask === "notes" && cur && <Modal title={`Notes: ${ts(cur.epoch)}`} icon="edit" onClose={() => setAsk("")}
        footer={<><Btn onClick={() => setAsk("")}>Cancel</Btn><Btn kind="primary" disabled={busy} onClick={() => run(() => api.patch(su!, { notes })).then((r) => { if (r) { setAsk(""); reload(); } })}>Save</Btn></>}>
        <div className="form"><textarea rows={4} value={notes} maxLength={1000} onChange={(e) => setNotes(e.target.value)} aria-label="Notes" /></div>
      </Modal>}
      {ask === "delete" && cur && <Confirm danger title="Delete backup" message={`The backup of ${ts(cur.epoch)} is deleted. This cannot be undone.`} confirmLabel="Delete" onClose={() => setAsk("")}
        onConfirm={() => run(() => api.del(su!), "Backup deleted").then(() => { setSel([]); reload(); })} />}
    </>
  );
}
