// SPDX-License-Identifier: GPL-2.0-only
// Jobs of the datastores: garbage collection, prune, verification, sync.
import { ReactNode, useState } from "react";
import { api } from "../api";
import { Icon } from "../icons";
import { useLive } from "../live";
import { useSession } from "../session";
import { Btn, Confirm, DataTable, ErrorBox, Field, Modal, Panel, useAction, useAsync } from "../ui";
import { ago, ts } from "../util";

export type Schedule = { every: "never" | "hour" | "day" | "week" | "month"; at?: string; minute?: number; days?: number[]; day?: number };
export type Keep = Record<string, number>;
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
export const KEEP_RULES: [string, string][] = [["last", "Last"], ["hourly", "Hourly"], ["daily", "Daily"], ["weekly", "Weekly"], ["monthly", "Monthly"], ["yearly", "Yearly"]];

export function ScheduleFields({ value, onChange }: { value: Schedule; onChange: (s: Schedule) => void }) {
  const set = (every: Schedule["every"]) => {
    const at = value.at ?? "02:00";
    onChange(every === "never" ? { every } : every === "hour" ? { every, minute: value.minute ?? 0 } : every === "week" ? { every, at, days: value.days ?? [5] }
      : every === "month" ? { every, at, day: value.day ?? 1 } : { every, at });
  };
  return (
    <>
      <div className="row" style={{ gap: 12, alignItems: "flex-end" }}>
        <Field label="Run">
          <select value={value.every} onChange={(e) => set(e.target.value as Schedule["every"])}>
            <option value="hour">Every hour</option><option value="day">Every day</option><option value="week">On days of the week</option>
            <option value="month">Every month</option><option value="never">Only by hand</option>
          </select>
        </Field>
        {value.every === "hour" && <Field label="At minute"><input type="number" min={0} max={59} value={value.minute ?? 0} onChange={(e) => onChange({ ...value, minute: Number(e.target.value) })} /></Field>}
        {value.every === "month" && <Field label="Day"><input type="number" min={1} max={31} value={value.day ?? 1} onChange={(e) => onChange({ ...value, day: Number(e.target.value) })} /></Field>}
        {["day", "week", "month"].includes(value.every) && <Field label="At"><input type="time" value={value.at} onChange={(e) => onChange({ ...value, at: e.target.value })} /></Field>}
      </div>
      {value.every === "week" && <div className="row" style={{ gap: 12, flexWrap: "wrap" }}>
        {DAYS.map((d, i) => <label key={d} className="check"><input type="checkbox" checked={(value.days ?? []).includes(i)}
          onChange={(e) => onChange({ ...value, days: e.target.checked ? [...(value.days ?? []), i].sort() : (value.days ?? []).filter((x) => x !== i) })} /> {d}</label>)}
      </div>}
    </>
  );
}

export function KeepFields({ value, onChange }: { value: Keep; onChange: (k: Keep) => void }) {
  return (
    <div className="grid c3">
      {KEEP_RULES.map(([k, l]) => <Field key={k} label={`Keep ${l.toLowerCase()}`}>
        <input type="number" min={0} max={10000} value={value[k] || ""} placeholder="0" onChange={(e) => onChange({ ...value, [k]: Number(e.target.value) || 0 })} />
      </Field>)}
    </div>
  );
}
export const keepText = (k: Keep) => KEEP_RULES.filter(([r]) => k?.[r]).map(([r, l]) => `${k[r]} ${l.toLowerCase()}`).join(", ") || "everything";

const KIND_HELP: Record<string, ReactNode> = {
  gc: "Frees the space of deleted backups: removes data that no backup refers to any more.",
  prune: "Deletes old backups of every machine by these rules. Each rule keeps the newest backup of each of its last periods. Protected backups are always kept.",
  verify: "Reads the backups and compares every block with its checksum, so that a failing disk is noticed before you need the backup.",
  sync: "Copies new backups from another LSX-BS to this datastore; only data that is missing here is transferred.",
};

function JobDialog({ job, datastore, onClose, onSaved }: { job: any | null; datastore?: string; onClose: () => void; onSaved: () => void }) {
  const stores = useAsync(() => api.get<any[]>("/api/v1/datastores"));
  const remotes = useAsync(() => api.get<any[]>("/api/v1/remotes"));
  const [kind, setKind] = useState<string>(job?.kind ?? "prune");
  const [ds, setDs] = useState<string>(job?.datastore ?? datastore ?? "");
  const [sched, setSched] = useState<Schedule>(job?.schedule ?? { every: "day", at: "02:00" });
  const [keep, setKeep] = useState<Keep>(job?.options.keep ?? { daily: 7, weekly: 4, monthly: 6 });
  const [days, setDays] = useState<number>(job?.options.reverify_days ?? 30);
  const [remote, setRemote] = useState<number>(job?.options.remote ?? 0);
  const [vanished, setVanished] = useState<boolean>(job?.options.remove_vanished ?? false);
  const [comment, setComment] = useState<string>(job?.comment ?? "");
  const { run, busy } = useAction();
  const store = ds || stores.data?.[0]?.name || "";
  const rem = remote || remotes.data?.[0]?.id || 0;
  const save = async () => {
    const options = kind === "prune" ? { keep } : kind === "verify" ? { reverify_days: days } : kind === "sync" ? { remote: rem, remove_vanished: vanished } : {};
    const body = { kind, datastore: store, schedule: sched, options, comment };
    const r = await run(() => job ? api.patch(`/api/v1/jobs/${job.id}`, body) : api.post("/api/v1/jobs", body), "Job saved");
    if (r) { onSaved(); onClose(); }
  };
  return (
    <Modal title={job ? `Edit job: ${job.title}` : "Add job"} icon="clock" size="mid" onClose={onClose}
      footer={<><Btn onClick={onClose}>Cancel</Btn><Btn kind="primary" disabled={busy || !store || (kind === "sync" && !rem)} onClick={save}>Save</Btn></>}>
      <div className="form">
        <div className="row" style={{ gap: 12 }}>
          <Field label="Job">
            <select value={kind} disabled={!!job} onChange={(e) => setKind(e.target.value)}>
              <option value="prune">Prune old backups</option><option value="gc">Garbage collection</option><option value="verify">Verification</option><option value="sync">Sync from another LSX-BS</option>
            </select>
          </Field>
          <Field label="Datastore">
            <select value={store} disabled={!!job || !!datastore} onChange={(e) => setDs(e.target.value)}>{(stores.data ?? []).map((d) => <option key={d.name}>{d.name}</option>)}</select>
          </Field>
        </div>
        <div className="small muted">{KIND_HELP[kind]}</div>
        <ScheduleFields value={sched} onChange={setSched} />
        {kind === "prune" && <KeepFields value={keep} onChange={setKeep} />}
        {kind === "verify" && <Field label="Verify again after (days)" help="0: every backup in every run."><input type="number" min={0} max={3650} value={days} onChange={(e) => setDays(Number(e.target.value))} /></Field>}
        {kind === "sync" && <>
          <Field label="Remote server" help={remotes.data && !remotes.data.length ? "Add the other server first: Access & Remotes > Remote servers." : undefined}>
            <select value={rem} onChange={(e) => setRemote(Number(e.target.value))}>{(remotes.data ?? []).map((r) => <option key={r.id} value={r.id}>{r.name} ({r.address}, {r.datastore})</option>)}</select>
          </Field>
          <label className="check"><input type="checkbox" checked={vanished} onChange={(e) => setVanished(e.target.checked)} /> Delete copied backups that no longer exist on the remote server</label>
        </>}
        <Field label="Comment"><input type="text" value={comment} onChange={(e) => setComment(e.target.value)} /></Field>
      </div>
    </Modal>
  );
}

const STATE: Record<string, [string, string]> = { ok: ["ok", "OK"], error: ["error", "Failed"], damaged: ["error", "Damaged backups"], "": ["inactive", "Never run"] };

export function JobTable({ datastore }: { datastore?: string }) {
  const { can } = useSession();
  const { storeVersion } = useLive();
  const { data, error, reload } = useAsync(() => api.get<any[]>(`/api/v1/jobs${datastore ? `?datastore=${encodeURIComponent(datastore)}` : ""}`), [storeVersion, datastore]);
  const [sel, setSel] = useState<string[]>([]);
  const [edit, setEdit] = useState<any | null | undefined>(undefined);
  const [del, setDel] = useState(false);
  const { run, busy } = useAction();
  const cur = data?.find((j) => String(j.id) === sel[0]);
  const m = can("jobs.manage");
  return (
    <>
      <div className="toolbar">
        <Btn icon="plus" disabled={!m} onClick={() => setEdit(null)}>Add job</Btn>
        <Btn icon="edit" disabled={!m || !cur} onClick={() => setEdit(cur)}>Edit</Btn>
        <Btn icon="play" disabled={!m || !cur || busy} onClick={() => run(() => api.post(`/api/v1/jobs/${cur.id}/run`), "Job started")}>Run now</Btn>
        <Btn icon="power" disabled={!m || !cur || busy} onClick={() => run(() => api.patch(`/api/v1/jobs/${cur.id}`, { enabled: !cur.enabled })).then(reload)}>{cur && !cur.enabled ? "Enable" : "Disable"}</Btn>
        <Btn icon="trash" kind="danger" disabled={!m || !cur} onClick={() => setDel(true)}>Remove</Btn>
        <div className="grow" />
        <Btn icon="refresh" onClick={reload}>Refresh</Btn>
      </div>
      <ErrorBox error={error} onRetry={reload} />
      <Panel flush>
        <DataTable rowKey={(r: any) => String(r.id)} rows={data ?? []} selected={sel} onSelect={setSel} onOpen={(r: any) => m && setEdit(r)} empty="No jobs"
          cols={[
            { key: "title", label: "Job", sort: (r: any) => r.title, render: (r: any) => <><b>{r.title}</b>{r.comment && <div className="small muted">{r.comment}</div>}</> },
            ...(datastore ? [] : [{ key: "datastore", label: "Datastore", sort: (r: any) => r.datastore }]),
            { key: "schedule_text", label: "Schedule", render: (r: any) => r.enabled ? r.schedule_text : <span className="muted">disabled</span> },
            { key: "options", label: "Options", render: (r: any) => <span className="small">{r.kind === "prune" ? `keep ${keepText(r.options.keep)}` : r.kind === "verify" ? (r.options.reverify_days ? `again after ${r.options.reverify_days} days` : "all backups") : r.kind === "sync" && r.options.remove_vanished ? "removes vanished backups" : ""}</span> },
            { key: "last_state", label: "Last run", render: (r: any) => <><span className={`status ${STATE[r.last_state]?.[0]}`}>{STATE[r.last_state]?.[1]}</span>{r.last_run && <span className="small muted"> {ago(r.last_run)}</span>}
              {r.last_message && <div className="small muted">{r.last_message}</div>}</> },
            { key: "next_run", label: "Next run", sort: (r: any) => r.next_run ?? 0, render: (r: any) => r.enabled && r.next_run ? <span className="nowrap">{ts(r.next_run)}</span> : "—" },
          ]} />
      </Panel>
      {edit !== undefined && <JobDialog job={edit} datastore={datastore} onClose={() => setEdit(undefined)} onSaved={reload} />}
      {del && cur && <Confirm danger title="Remove job" message={`${cur.title} of ${cur.datastore} is no longer run. Backups are not deleted.`} confirmLabel="Remove" onClose={() => setDel(false)}
        onConfirm={() => run(() => api.del(`/api/v1/jobs/${cur.id}`), "Job removed").then(() => { setSel([]); reload(); })} />}
    </>
  );
}

export function JobsPage() {
  return (
    <div className="page">
      <div className="page-head"><h1><Icon name="clock" size={20} /> Jobs</h1></div>
      <JobTable />
    </div>
  );
}
