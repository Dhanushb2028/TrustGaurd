import { useCallback, useEffect, useState } from "react";
import { api, can } from "../api";
import { useSession } from "../App";
import { Badge, Button, Card, ErrorNote, Modal, PageHeader, Spinner, Table, td, th } from "../components/ui";
import { day, dt, humanize, money, num } from "../format";
import { Graduation } from "./Performance";

const input = "border border-slate-300 rounded-lg px-3 py-2 min-h-[40px] font-normal";

export default function Admin() {
  const { me, refresh } = useSession();
  const [d, setD] = useState<any>(null);
  const [error, setError] = useState<unknown>(null);
  const [saved, setSaved] = useState("");
  const [level, setLevel] = useState<number | null>(null);
  const [reason, setReason] = useState("");
  const [form, setForm] = useState<any>(null);
  const [newUser, setNewUser] = useState({ email: "", display_name: "", role: "analyst", password: "", access_hours: "" });
  const [userOpen, setUserOpen] = useState(false);
  const [secret, setSecret] = useState<any>(null);
  const isAdmin = can.admin(me.user.role);

  const load = useCallback(() => api.get<any>("/api/admin").then((x) => {
    setD(x);
    const s = x.settings;
    setForm({ uncertain: s.band_thresholds.uncertain, suspicious: s.band_thresholds.suspicious, critical: s.band_thresholds.critical,
      hold_min_confidence: s.hold_min_confidence, qc_sample_rate: s.qc_sample_rate, reply_window: s.outreach.reply_window_minutes,
      channel: s.outreach.channel, block_card_on_no: s.block_card_on_no, max_alerts_per_day: s.max_alerts_per_day,
      sla_normal: s.sla_hours.normal, sla_urgent: s.sla_hours.urgent, labels_per_update: s.learning.labels_per_update,
      auto_update: s.learning.auto_update, notify_admins_on_downgrade: s.notifications.notify_admins_on_downgrade,
      notify_on_critical: s.notifications.notify_on_critical, retention_days: s.retention_days,
      card_amount: s.baseline.card_amount, wire_amount: s.baseline.wire_amount, txn_count_1h: s.baseline.txn_count_1h });
  }).catch(setError), []);
  useEffect(() => { load(); }, [load]);

  const run = async (fn: () => Promise<unknown>, msg: string) => {
    setError(null); setSaved("");
    try { await fn(); setSaved(msg); await load(); refresh(); } catch (e) { setError(e); }
  };
  const saveSettings = () => run(() => api.put("/api/admin/settings", {
    band_thresholds: { uncertain: +form.uncertain, suspicious: +form.suspicious, critical: +form.critical },
    hold_min_confidence: +form.hold_min_confidence, qc_sample_rate: +form.qc_sample_rate,
    outreach: { channel: form.channel, reply_window_minutes: +form.reply_window }, block_card_on_no: !!form.block_card_on_no,
    max_alerts_per_day: +form.max_alerts_per_day, sla_hours: { normal: +form.sla_normal, urgent: +form.sla_urgent },
    learning: { labels_per_update: +form.labels_per_update, auto_update: !!form.auto_update },
    notifications: { notify_admins_on_downgrade: !!form.notify_admins_on_downgrade, notify_on_critical: !!form.notify_on_critical },
    retention_days: +form.retention_days,
    baseline: { ...d.settings.baseline, card_amount: +form.card_amount, wire_amount: +form.wire_amount, txn_count_1h: +form.txn_count_1h,
      description: `Static thresholds: card amount of $${Number(form.card_amount).toLocaleString()} or more, any wire of $${Number(form.wire_amount).toLocaleString()} or more, foreign card-present purchase, or ${form.txn_count_1h}+ transactions in an hour` },
  }), "Settings saved and recorded in the audit log.");

  if (!d || !form) return error ? <ErrorNote error={error} /> : <Spinner />;
  const F = ({ k, label, type = "number", step, min, max }: { k: string; label: string; type?: string; step?: string; min?: number; max?: number }) => (
    <label className="flex flex-col gap-1 text-sm font-semibold">{label}
      <input type={type} step={step} min={min} max={max} value={form[k]} disabled={!isAdmin}
        onChange={(e) => setForm({ ...form, [k]: e.target.value })} className={input} /></label>
  );
  const C = ({ k, label }: { k: string; label: string }) => (
    <label className="flex items-center gap-3 text-sm min-h-[40px]"><input type="checkbox" checked={!!form[k]} disabled={!isAdmin}
      onChange={(e) => setForm({ ...form, [k]: e.target.checked })} className="w-5 h-5" />{label}</label>
  );
  const t = d.tenant, cap = d.plan_limits.max_autonomy_level;

  return (
    <div className="flex flex-col gap-4">
      <PageHeader title="Tenant admin" sub={isAdmin ? "Changes are recorded in the audit log with your name." : "Read-only: only admins can change these settings."} />
      <ErrorNote error={error} />
      {saved && <div role="status" className="rounded-lg bg-emerald-50 border border-emerald-200 text-emerald-900 text-sm px-4 py-3">{saved}</div>}

      <div className="flex flex-wrap gap-4">
        <Card title="Institution and plan" className="flex-[1_1_340px] min-w-0">
          <dl className="grid grid-cols-[auto_1fr] gap-x-6 gap-y-2 text-sm">
            <dt className="text-slate-600">Institution</dt><dd className="font-medium">{t.name} {t.is_demo && <Badge tone="warn">Demo</Badge>}</dd>
            <dt className="text-slate-600">Plan</dt><dd>{humanize(t.plan)} · {money(d.plan_limits.monthly_price_usd, 0)}/month · up to {num(d.plan_limits.max_members)} members</dd>
            <dt className="text-slate-600">Status</dt><dd>{humanize(t.status)}{t.trial_ends_at ? ` · trial ends ${day(t.trial_ends_at)}` : ""}</dd>
            <dt className="text-slate-600">Autonomy cap</dt><dd>Level {cap} on this plan</dd>
            <dt className="text-slate-600">Time zone</dt><dd>{t.timezone}</dd>
          </dl>
          <div className="mt-4 overflow-x-auto"><Table><thead><tr><th className={th}>Plan</th><th className={th}>Price</th><th className={th}>Members</th><th className={th}>Levels</th></tr></thead>
            <tbody>{Object.entries(d.plans).map(([k, p]: any) => <tr key={k} className={k === t.plan ? "bg-cyan-50" : ""}><td className={td}>{humanize(k)}</td><td className={td}>{money(p.monthly_price_usd, 0)}/mo</td><td className={td}>{num(p.max_members)}</td><td className={td}>0 to {p.max_autonomy_level}</td></tr>)}</tbody></Table></div>
        </Card>

        <Card title="Autonomy level" className="flex-[2_1_520px] min-w-0">
          <div className="flex flex-col gap-4">
            <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
              {[0, 1, 2, 3].map((l) => {
                const selected = (level ?? t.autonomy_level) === l, allowed = l <= cap;
                return (
                  <button key={l} disabled={!isAdmin || !allowed} onClick={() => setLevel(l)} aria-pressed={selected}
                    className={`rounded-xl border p-3 text-left min-h-[88px] flex flex-col gap-1 ${selected ? "border-teal bg-cyan-50 ring-2 ring-teal" : "border-line"} ${!allowed ? "opacity-40" : "hover:border-teal"}`}>
                    <span className="font-display text-xl font-bold text-navy">{l}</span>
                    <span className="text-sm font-semibold">{d.autonomy_levels[l]}</span>
                    {t.autonomy_level === l && <span className="text-xs text-teal font-semibold">current</span>}
                    {!allowed && <span className="text-xs text-slate-600">needs a higher plan</span>}
                  </button>);
              })}
            </div>
            {isAdmin && level !== null && level !== t.autonomy_level && (
              <div className="flex flex-wrap gap-2 items-end">
                <label className="flex flex-col gap-1 text-sm font-semibold flex-1 min-w-[240px]">Reason (required)
                  <input value={reason} onChange={(e) => setReason(e.target.value)} className={input} placeholder="e.g. trial complete, graduation criteria met" /></label>
                <Button variant="primary" disabled={reason.trim().length < 3} onClick={() => run(() => api.post("/api/admin/autonomy", { level, reason }), `Autonomy set to level ${level}.`).then(() => { setLevel(null); setReason(""); })}>Change to level {level}</Button>
              </div>)}
            <div className="border-t border-line pt-3"><Graduation g={d.graduation} /></div>
          </div>
        </Card>
      </div>

      <Card title="Thresholds and operations" actions={isAdmin && <Button variant="primary" onClick={saveSettings}>Save settings</Button>}>
        <div className="flex flex-col gap-5">
          <fieldset className="flex flex-col gap-3"><legend className="text-sm font-semibold text-navy mb-2">Score bands</legend>
            <div className="grid grid-cols-2 md:grid-cols-4 gap-3">{F({ k: "uncertain", label: "Uncertain from", min: 1, max: 100 })}{F({ k: "suspicious", label: "Suspicious from", min: 1, max: 100 })}
              {F({ k: "critical", label: "Critical from", min: 1, max: 100 })}{F({ k: "max_alerts_per_day", label: "Alert budget per day", min: 1 })}</div></fieldset>
          <fieldset className="flex flex-col gap-3"><legend className="text-sm font-semibold text-navy mb-2">Second opinion and holds</legend>
            <div className="grid grid-cols-2 md:grid-cols-4 gap-3">{F({ k: "hold_min_confidence", label: "Hold needs confidence ≥", step: "0.05", min: 0, max: 1 })}
              {F({ k: "qc_sample_rate", label: "QC sample rate", step: "0.01", min: 0, max: 1 })}
              <label className="flex flex-col gap-1 text-sm font-semibold">Member contact channel
                <select value={form.channel} disabled={!isAdmin} onChange={(e) => setForm({ ...form, channel: e.target.value })} className={input}>
                  <option value="sms">SMS (no links)</option><option value="email">Email</option><option value="push">Push</option></select></label>
              {F({ k: "reply_window", label: "Reply window (minutes)", min: 1 })}</div>
            {C({ k: "block_card_on_no", label: "Block the card when a member replies NO" })}</fieldset>
          <fieldset className="flex flex-col gap-3"><legend className="text-sm font-semibold text-navy mb-2">SLA, learning, notifications and retention</legend>
            <div className="grid grid-cols-2 md:grid-cols-4 gap-3">{F({ k: "sla_normal", label: "SLA hours (normal)", min: 1 })}{F({ k: "sla_urgent", label: "SLA hours (urgent)", min: 1 })}
              {F({ k: "labels_per_update", label: "New labels before a rule review", min: 1 })}{F({ k: "retention_days", label: "Data retention (days)", min: 30 })}</div>
            <div className="flex flex-wrap gap-x-8">{C({ k: "auto_update", label: "Run a rule review automatically" })}{C({ k: "notify_on_critical", label: "Notify analysts on critical alerts" })}
              {C({ k: "notify_admins_on_downgrade", label: "Notify admins on autonomy step-down" })}</div></fieldset>
          <fieldset className="flex flex-col gap-3"><legend className="text-sm font-semibold text-navy mb-2">Current method (for the trial ROI comparison)</legend>
            <div className="grid grid-cols-2 md:grid-cols-3 gap-3">{F({ k: "card_amount", label: "Card alert at or above ($)", min: 1 })}{F({ k: "wire_amount", label: "Wire alert at or above ($)", min: 1 })}
              {F({ k: "txn_count_1h", label: "Transactions per hour", min: 1 })}</div></fieldset>
        </div>
      </Card>

      <div className="flex flex-wrap gap-4">
        <Card title="Users and roles" className="flex-[2_1_560px] min-w-0" pad={false} actions={isAdmin && <Button small onClick={() => setUserOpen(true)}>Add user</Button>}>
          <Table><thead><tr><th className={th}>Name</th><th className={th}>Role</th><th className={th}>Last sign-in</th><th className={th}>Status</th></tr></thead>
            <tbody>{d.users.map((u: any) => (
              <tr key={u.user_id}><td className={td}><div className="font-medium">{u.display_name}</div><div className="text-xs text-slate-500">{u.email}</div></td>
                <td className={td}>{isAdmin && u.user_id !== me.user.id ? (
                  <select value={u.role} onChange={(e) => run(() => api.patch(`/api/admin/users/${u.user_id}`, { role: e.target.value }), "Role changed.")} className={input}>
                    {d.roles.map((r: string) => <option key={r} value={r}>{humanize(r)}</option>)}</select>) : humanize(u.role)}
                  {u.access_expires_at && <div className="text-xs text-amber-800">break-glass until {dt(u.access_expires_at)}</div>}</td>
                <td className={`${td} text-xs`}>{u.last_login_at ? dt(u.last_login_at) : "never"}</td>
                <td className={td}>{isAdmin && u.user_id !== me.user.id ? (
                  <Button small variant={u.active ? "secondary" : "good"} onClick={() => run(() => api.patch(`/api/admin/users/${u.user_id}`, { active: !u.active }), "User updated.")}>{u.active ? "Deactivate" : "Reactivate"}</Button>
                ) : <Badge tone={u.active ? "good" : "neutral"}>{u.active ? "active" : "inactive"}</Badge>}</td></tr>))}</tbody></Table>
          {!d.users.length && <p className="text-sm text-slate-600 p-4">User management is visible to admins and auditors.</p>}
          <p className="text-xs text-slate-600 px-4 py-3">Analysts work cases. Senior analysts also approve rules. Admins manage settings. Auditors are read-only, including the audit log. TrustGuard support access is break-glass: time-limited and logged.</p>
        </Card>
        <div className="flex-[1_1_360px] min-w-0 flex flex-col gap-4">
          <Card title="Data connections">
            <dl className="text-sm grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5">
              <dt className="text-slate-600">Transactions</dt><dd>{num(d.data_connections.transactions)} · last {dt(d.data_connections.last_transaction)}</dd>
              <dt className="text-slate-600">Real time</dt><dd className="font-mono text-xs">{d.data_connections.realtime_endpoint}</dd>
              <dt className="text-slate-600">Batch</dt><dd className="font-mono text-xs">{d.data_connections.batch_endpoint}</dd>
              <dt className="text-slate-600">Rule generator</dt><dd>{d.data_connections.rule_model} (runs inside TrustGuard)</dd>
              <dt className="text-slate-600">Second opinion</dt><dd>{d.data_connections.second_opinion}</dd>
            </dl>
          </Card>
          {isAdmin && (
            <Card title="API keys" pad={false} actions={<Button small onClick={() => run(async () => setSecret(await api.post("/api/admin/api-keys", { label: "console-issued" })), "Key issued.")}>Issue key</Button>}>
              <Table><thead><tr><th className={th}>Key</th><th className={th}>Created</th><th className={th}></th></tr></thead>
                <tbody>{d.api_keys.map((k: any) => (<tr key={k.key_id}><td className={`${td} font-mono text-xs`}>{k.key_id}<div className="font-sans text-slate-500">{k.label}</div></td>
                  <td className={`${td} text-xs`}>{day(k.created_at)}</td>
                  <td className={td}>{k.revoked_at ? <Badge>revoked</Badge> : <Button small variant="danger" onClick={() => run(() => api.del(`/api/admin/api-keys/${k.key_id}`), "Key revoked.")}>Revoke</Button>}</td></tr>))}</tbody></Table>
            </Card>)}
          <Card title="Notifications">
            {d.notifications.length === 0 ? <p className="text-sm text-slate-600">None.</p> : (
              <ul className="text-sm flex flex-col gap-2">{d.notifications.slice(0, 8).map((n: any) => (
                <li key={n.notification_id} className={n.read_at ? "text-slate-500" : ""}><span className="text-xs text-slate-500">{dt(n.created_at)} · {humanize(n.kind)}</span><div>{n.message}</div></li>))}</ul>)}
            {d.notifications.some((n: any) => !n.read_at) && <div className="mt-3"><Button small onClick={() => run(() => api.post("/api/notifications/read"), "Marked as read.")}>Mark all read</Button></div>}
          </Card>
        </div>
      </div>

      <Card title="Decision policy" pad={false}>
        <Table><thead><tr><th className={th}>Rule band</th><th className={th}>Second opinion</th><th className={th}>Levels 0 to 1</th><th className={th}>Levels 2 to 3</th></tr></thead>
          <tbody>{d.policy_table.map((r: string[], i: number) => <tr key={i}>{r.map((c, j) => <td key={j} className={td}>{c}</td>)}</tr>)}</tbody></Table>
        <p className="text-xs text-slate-600 px-4 py-3">Level 0 records the decision only. The worst automatic action anywhere is a temporary hold and a "Was this you?" message; a YES releases it at once.</p>
      </Card>

      <Modal open={userOpen} title="Add user" onClose={() => setUserOpen(false)} footer={<><Button onClick={() => setUserOpen(false)}>Cancel</Button>
        <Button variant="primary" onClick={() => run(() => api.post("/api/admin/users", { ...newUser, access_hours: newUser.access_hours ? +newUser.access_hours : null }), "User added.").then(() => setUserOpen(false))}>Add</Button></>}>
        <div className="grid sm:grid-cols-2 gap-3">
          {(["display_name", "email", "password"] as const).map((k) => (
            <label key={k} className="flex flex-col gap-1 text-sm font-semibold">{humanize(k)}
              <input type={k === "password" ? "password" : k === "email" ? "email" : "text"} value={newUser[k]} onChange={(e) => setNewUser({ ...newUser, [k]: e.target.value })} className={input} /></label>))}
          <label className="flex flex-col gap-1 text-sm font-semibold">Role
            <select value={newUser.role} onChange={(e) => setNewUser({ ...newUser, role: e.target.value })} className={input}>{d.roles.map((r: string) => <option key={r} value={r}>{humanize(r)}</option>)}</select></label>
          {newUser.role === "trustguard_support" && <label className="flex flex-col gap-1 text-sm font-semibold">Access hours (1 to 72)
            <input type="number" min={1} max={72} value={newUser.access_hours} onChange={(e) => setNewUser({ ...newUser, access_hours: e.target.value })} className={input} /></label>}
        </div>
        <p className="text-xs text-slate-600 mt-3">Passwords need at least 10 characters. Production sign-in goes through your identity provider with MFA.</p>
      </Modal>
      <Modal open={!!secret} title="New API key" onClose={() => setSecret(null)} footer={<Button variant="primary" onClick={() => setSecret(null)}>Done</Button>}>
        {secret && <div className="flex flex-col gap-2 text-sm"><p>{secret.note}</p><p>Key id: <code className="font-mono">{secret.key_id}</code></p>
          <p className="break-all">Secret: <code className="font-mono bg-surface px-2 py-1 rounded">{secret.secret}</code></p>
          <Button small onClick={() => navigator.clipboard.writeText(secret.secret).catch(() => undefined)}>Copy secret</Button></div>}
      </Modal>
    </div>
  );
}
