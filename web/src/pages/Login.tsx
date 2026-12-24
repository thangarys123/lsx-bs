// SPDX-License-Identifier: GPL-2.0-only
import { useState } from "react";
import { api, setCsrf } from "../api";
import { Icon, Logo } from "../icons";

const DOCS_URL = "https://lsxve.foghost-liberec.eu/docs/backup-server.html";

/* Pointy-top hexagon of radius r around cx, cy. */
const hex = (cx: number, cy: number, r: number) =>
  [0, 1, 2, 3, 4, 5].map((k) => {
    const a = (Math.PI / 3) * k - Math.PI / 2;
    return `${(cx + r * Math.cos(a)).toFixed(1)},${(cy + r * Math.sin(a)).toFixed(1)}`;
  }).join(" ");

/* The background: a faint honeycomb of outlines and, on both sides of the login card, stacks of hexagonal
   plates - backups piled up on their datastores. LSX-VE and LSX-MC use a filled honeycomb beside the form. */
const R = 52, W = Math.sqrt(3) * R;
const CELLS = (() => {
  const out: { p: string; o: number; f: number }[] = [];
  for (let row = -1; row < 13; row++)
    for (let col = -1; col < 19; col++) {
      const cx = col * W + (row & 1 ? W / 2 : 0), cy = row * 1.5 * R;
      const edge = Math.min(1, Math.hypot((cx - 800) / 800, (cy - 420) / 640));   // calm behind the card
      const h = (row * 11 + col * 17 + row * col * 3 + 40) % 13;                    // fixed pseudo-random pick
      out.push({ p: hex(cx, cy, R - 2), o: +(0.04 + edge * 0.16).toFixed(3), f: h === 4 || h === 9 ? +(edge * 0.09).toFixed(3) : 0 });
    }
  return out;
})();

/* One plate seen from above at an angle: a hexagon squashed to half its height, with a rim of height t. */
const TILT = 0.5;
function Plate({ x, y, r, t, c, o }: { x: number; y: number; r: number; t: number; c: string; o: number }) {
  const w = r * Math.sqrt(3) / 2, h = r * TILT;
  const top = `${x},${y - h} ${x + w},${y - h / 2} ${x + w},${y + h / 2} ${x},${y + h} ${x - w},${y + h / 2} ${x - w},${y - h / 2}`;
  return (
    <g opacity={o}>
      <polygon points={`${x},${y - h} ${x + w},${y - h / 2} ${x + w},${y + h / 2 + t} ${x},${y + h + t} ${x - w},${y + h / 2 + t} ${x - w},${y - h / 2}`} fill="#0a1424" />
      <polygon points={`${x - w},${y + h / 2} ${x},${y + h} ${x},${y + h + t} ${x - w},${y + h / 2 + t}`} fill={c} fillOpacity=".5" />
      <polygon points={`${x + w},${y + h / 2} ${x},${y + h} ${x},${y + h + t} ${x + w},${y + h / 2 + t}`} fill={c} fillOpacity=".28" />
      <polygon points={top} fill={c} fillOpacity=".72" stroke="#bfe3ff" strokeOpacity=".3" strokeWidth="1.5" />
    </g>
  );
}
const BLUE = "#2a6fdb", SKY = "#3d8bfd", TEAL = "#2fc5b0", DARK = "#1b3a68";
/* x, y of the lowest plate, radius, colours from the bottom up */
const STACKS: [number, number, number, string[]][] = [
  [330, 640, 120, [DARK, BLUE, DARK, SKY, DARK, TEAL]],
  [150, 740, 120, [DARK, DARK, BLUE, DARK]],
  [1270, 640, 120, [DARK, BLUE, DARK, DARK, BLUE, DARK, SKY, TEAL]],
  [1450, 740, 120, [DARK, BLUE, DARK, SKY, DARK]],
  [1090, 760, 120, [DARK, BLUE, TEAL]],
  [510, 760, 120, [DARK, SKY]],
];
function Stacks() {
  return (
    <svg className="bsl-art" viewBox="0 0 1600 900" preserveAspectRatio="xMidYMid slice" aria-hidden="true">
      <defs>
        <radialGradient id="bsl-glow" cx="50%" cy="46%" r="65%">
          <stop offset="0" stopColor="#14305a" /><stop offset=".55" stopColor="#0c1a31" /><stop offset="1" stopColor="#080e19" />
        </radialGradient>
      </defs>
      <rect width="1600" height="900" fill="url(#bsl-glow)" />
      {CELLS.map((x, i) => <polygon key={i} points={x.p} fill="#56b4f9" fillOpacity={x.f} stroke="#56b4f9" strokeOpacity={x.o} strokeWidth="1.2" />)}
      {STACKS.map(([x, y, r, cs], s) => cs.map((c, i) => <Plate key={`${s}-${i}`} x={x} y={y - i * 34} r={r} t={20} c={c} o={0.9} />))}
    </svg>
  );
}

export function Login({ hostname, onLogin }: { hostname: string; onLogin: () => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const r = await api.post("/api/v1/auth/login", { username, password });
      setCsrf(r.csrf);
      setPassword("");
      onLogin();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="bsl">
      <Stacks />
      <form className="bsl-card" onSubmit={submit}>
        <div className="bsl-head">
          <Logo size={44} />
          <div><h1>LSX-BS</h1><div className="bsl-tag">Backup Server</div></div>
        </div>
        <label>User name<input type="text" autoFocus autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} /></label>
        <label>Password<input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} /></label>
        {error && <div className="sso-err" role="alert"><Icon name="error" size={13} /><span>{error}</span></div>}
        <button className="bsl-btn" disabled={busy || !username || !password}>{busy ? "Signing in…" : "Log in"}</button>
        <div className="bsl-meta">
          {hostname && <span className="mono"><Icon name="host" size={12} style={{ verticalAlign: -2 }} /> {hostname}</span>}
          <span>Public Development Test Build</span>
        </div>
      </form>
      <footer className="bsl-foot">
        <a href={DOCS_URL} target="_blank" rel="noopener noreferrer">Documentation</a>
        <span>Sessions expire after inactivity. All actions are audited.</span>
      </footer>
    </div>
  );
}
