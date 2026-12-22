import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { CartesianGrid, ResponsiveContainer, Scatter, ScatterChart, Tooltip, XAxis, YAxis, ZAxis } from "recharts";
import { api, can } from "../api";
import { useSession } from "../App";
import LocationMap, { type Point } from "../components/LocationMap";
import { Badge, Button, Card, ErrorNote, Modal, Spinner, Table, severityTone, td, th } from "../components/ui";
import { KIND, dt, humanize, money } from "../format";

type Detail = any;
const ACTIONS: { key: string; action: string; label: string; variant?: "primary" | "danger" | "good" | "secondary" }[] = [
  { key: "f", action: "mark_fraud", label: "Mark fraud", variant: "danger" },
  { key: "l", action: "mark_legit", label: "Mark legit", variant: "good" },
  { key: "c", action: "contact_member", label: "Contact member" },
  { key: "r", action: "release_hold", label: "Release hold" },
  { key: "e", action: "escalate", label: "Escalate" },
];

export default function CasePage() {
  const { id } = useParams();
  const nav = useNavigate();
  const { me, refresh } = useSession();
  const [d, setD] = useState<Detail | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const [showFeatures, setShowFeatures] = useState(false);
  const canWork = can.work(me.user.role);

  const load = useCallback(() => api.get<Detail>(`/api/cases/${id}`).then(setD).catch(setError), [id]);
  useEffect(() => { load(); }, [load]);

  const act = useCallback(async (action: string, text?: string) => {
    setBusy(true);
    setError(null);
    try {
      await api.post(`/api/cases/${id}/actions`, { action, note: text || null });
      setConfirm(null);
      setNote("");
      await load();
      refresh();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }, [id, load, refresh]);

  const holdActive = d?.hold?.status === "held";
  const closed = d?.case.status === "closed";
  const enabled = (a: string) => canWork && !busy && (a === "release_hold" ? holdActive && !closed : a.startsWith("mark_") ? true : !closed);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (confirm || (e.target as HTMLElement).closest("input, textarea, select")) return;
      if (e.key === "Escape") nav("/alerts");
      const a = ACTIONS.find((x) => x.key === e.key.toLowerCase());
      if (a && enabled(a.action)) setConfirm(a.action);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  const points: Point[] = useMemo(() => !d ? [] : [...d.timeline].reverse()
    .filter((t: any) => t.geo_lat !== null && t.geo_lon !== null).slice(-40)
    .map((t: any) => ({ lat: t.geo_lat, lon: t.geo_lon, current: t.transaction_id === d.transaction.transaction_id,
                        fraud: t.label === "fraud", label: `${dt(t.ts)} · ${money(t.amount)} · ${t.merchant_city ?? t.merchant_name ?? KIND[t.transaction_type]}` })), [d]);
  const chart = useMemo(() => !d ? { normal: [], flagged: [], current: [] } : {
    normal: d.timeline.filter((t: any) => t.transaction_id !== d.transaction.transaction_id && t.label !== "fraud")
      .map((t: any) => ({ x: new Date(t.ts).getTime(), y: Number(t.amount) })),
    flagged: d.timeline.filter((t: any) => t.transaction_id !== d.transaction.transaction_id && t.label === "fraud")
      .map((t: any) => ({ x: new Date(t.ts).getTime(), y: Number(t.amount) })),
    current: [{ x: new Date(d.transaction.ts).getTime(), y: Number(d.transaction.amount) }],
  }, [d]);

  if (!d) return error ? <ErrorNote error={error} /> : <Spinner />;
  const t = d.transaction, dec = d.decision, exp = dec.explanation, so = exp.analyst.second_opinion;
  const outreach = d.outreach.at(-1);

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <Link to="/alerts" className="text-teal font-medium min-h-[36px] inline-flex items-center">← Alert queue</Link>
        <span className="text-slate-400">·</span><span className="text-slate-600">Press <kbd>Esc</kbd> to go back</span>
      </div>
      <div className="bg-white border border-line rounded-xl p-5 flex flex-wrap gap-6 items-start justify-between">
        <div className="flex flex-col gap-2 min-w-0 flex-[1_1_420px]">
          <div className="flex flex-wrap gap-2">
            <Badge tone={severityTone(d.case.severity)}>{d.case.severity}</Badge>
            {d.case.priority === "urgent" && <Badge tone="urgent">Urgent</Badge>}
            <Badge tone={closed ? "good" : d.case.status === "escalated" ? "bad" : "neutral"}>{humanize(d.case.status)}{closed ? `: ${d.case.resolution}` : ""}</Badge>
            {holdActive && <Badge tone="shadow">On hold</Badge>}
            {d.hold?.card_blocked && <Badge tone="bad">Card blocked</Badge>}
          </div>
          <h1 className="font-display text-2xl font-bold text-navy">{money(t.amount)} {KIND[t.transaction_type]?.toLowerCase()}{t.merchant_name ? ` at ${t.merchant_name}` : ""}</h1>
          <p className="text-slate-700">{exp.one_line}</p>
          <div className="text-sm text-slate-600 flex flex-wrap gap-x-5 gap-y-1">
            <span>{dt(t.ts)}</span><span>Member <span className="font-mono">{t.member_id}</span></span>
            <span>{humanize(t.channel)}{t.auth_method ? ` · ${t.auth_method}` : ""}</span>
            {t.merchant_city && <span>{t.merchant_city}, {t.merchant_country}</span>}
            <span>Transaction <span className="font-mono">{t.transaction_id}</span></span>
          </div>
        </div>
        <div className="flex flex-col items-end gap-1">
          <span className="text-xs text-slate-500 uppercase tracking-wide">Risk score</span>
          <span className="font-display text-4xl font-bold text-navy">{dec.score}</span>
          <span className="text-sm text-slate-600">{humanize(dec.band)} · {humanize(dec.action)}</span>
        </div>
      </div>

      <div className="bg-white border border-line rounded-xl p-4 flex flex-wrap gap-2 items-center sticky top-0 z-[500]">
        {ACTIONS.map((a) => (
          <Button key={a.action} variant={a.variant ?? "secondary"} kbd={a.key.toUpperCase()} disabled={!enabled(a.action)} onClick={() => setConfirm(a.action)}>{a.label}</Button>
        ))}
        {!canWork && <span className="text-sm text-slate-600">Your role is read-only.</span>}
        <ErrorNote error={error} />
      </div>

      <div className="flex flex-wrap gap-4 items-start">
        <div className="flex-[2_1_560px] min-w-0 flex flex-col gap-4">
          <Card title="Why TrustGuard flagged this">
            <div className="flex flex-col gap-4">
              {exp.analyst.rules.length === 0 && <p className="text-sm text-slate-600">No rules fired.</p>}
              {exp.analyst.rules.map((r: any) => (
                <div key={r.rule_id} className="border border-line rounded-lg p-4 flex flex-col gap-2">
                  <div className="flex flex-wrap gap-2 items-center justify-between">
                    <strong className="text-[15px]">{r.rule}</strong>
                    <span className="flex gap-2 items-center"><Badge tone={severityTone(r.severity)}>{r.severity}</Badge><span className="text-xs text-slate-500">{r.rule_id} v{r.version} · +{r.score}</span></span>
                  </div>
                  <p className="text-sm text-slate-700">{r.text}</p>
                  {r.signals.length > 0 && (
                    <Table><thead><tr><th className={th}>Signal</th><th className={th}>This transaction</th><th className={th}>Member's normal</th></tr></thead>
                      <tbody>{r.signals.map((s: any) => (
                        <tr key={s.feature}><td className={td}>{s.label}</td><td className={`${td} font-semibold tabular-nums`}>{s.value}</td><td className={`${td} text-slate-600`}>{s.normal ?? "n/a"}</td></tr>
                      ))}</tbody></Table>
                  )}
                </div>
              ))}
              {dec.shadow_fired?.length > 0 && (
                <p className="text-xs text-violet-800 bg-violet-50 rounded-lg px-3 py-2">Shadow rules that would also have fired (not scored): {dec.shadow_fired.map((s: any) => s.name).join("; ")}</p>
              )}
            </div>
          </Card>

          {d.related.length > 1 && (
            <Card title={`Transactions in this case (${d.related.length})`} pad={false}>
              <p className="text-sm text-slate-600 px-5 pt-4">Related alerts for this member are grouped into one case, so the member gets one message and you make one decision. Marking the case labels every transaction below.</p>
              <Table><thead><tr><th className={th}>When</th><th className={th}>Amount</th><th className={th}>Why</th><th className={th}>Score</th><th className={th}>Hold</th><th className={th}>Label</th></tr></thead>
                <tbody>{d.related.map((x: any) => (
                  <tr key={x.transaction_id} className={x.transaction_id === t.transaction_id ? "bg-rose-50" : ""}>
                    <td className={`${td} whitespace-nowrap`}>{dt(x.ts)}</td><td className={`${td} tabular-nums`}>{money(x.amount)}</td>
                    <td className={`${td} text-slate-700`}>{x.summary}</td><td className={`${td} tabular-nums`}>{x.score}</td>
                    <td className={td}>{x.hold_status ? <Badge tone={x.hold_status === "held" ? "shadow" : x.hold_status === "declined" ? "bad" : "good"}>{x.hold_status}</Badge> : ""}</td>
                    <td className={td}>{x.label !== "unknown" ? <Badge tone={x.label === "fraud" ? "bad" : "good"}>{x.label}</Badge> : ""}</td>
                  </tr>))}</tbody></Table>
            </Card>)}

          <Card title="Second opinion">
            {so ? (
              <div className="flex flex-col gap-2 text-sm">
                <div className="flex flex-wrap gap-2 items-center">
                  <Badge tone={so.verdict === "likely_fraud" ? "bad" : so.verdict === "likely_legit" ? "good" : "warn"}>{humanize(so.verdict)}</Badge>
                  <span className="text-slate-600">confidence {(so.confidence * 100).toFixed(0)}%</span>
                  <span className="text-slate-600">· {so.agrees_with_rules ? "agrees with the rules" : "disagrees with the rules"}</span>
                </div>
                <p className="text-slate-800">{so.reasoning}</p>
                {so.additional_signals?.length > 0 && <p className="text-slate-600">Also noticed: {so.additional_signals.join(", ")}</p>}
                <p className="text-xs text-slate-500">Model: {dec.lm_model}. It sees a redacted behavioural summary only.</p>
              </div>
            ) : <p className="text-sm text-slate-600">{exp.analyst.second_opinion_unavailable ? "The second-opinion model did not answer in time; the rules decided alone." : "Not consulted for this band."}</p>}
          </Card>

          <Card title="Member behavior, last 90 days">
            <div className="h-64">
              <ResponsiveContainer>
                <ScatterChart margin={{ top: 8, right: 16, bottom: 8, left: 8 }}>
                  <CartesianGrid stroke="#E2E8F0" />
                  <XAxis dataKey="x" type="number" domain={["dataMin", "dataMax"]} name="Date" tick={{ fontSize: 11 }}
                         tickFormatter={(v) => new Date(v).toLocaleDateString("en-US", { month: "short", day: "numeric" })} />
                  <YAxis dataKey="y" type="number" name="Amount" tick={{ fontSize: 11 }} tickFormatter={(v) => `$${v}`} />
                  <ZAxis range={[36, 36]} />
                  <Tooltip formatter={(v: any, n: any) => n === "Amount" ? money(v) : new Date(v).toLocaleString()} />
                  <Scatter name="Normal" data={chart.normal} fill="#0E7490" fillOpacity={0.55} isAnimationActive={false} />
                  <Scatter name="Confirmed fraud" data={chart.flagged} fill="#EA580C" isAnimationActive={false} />
                  <Scatter name="This transaction" data={chart.current} fill="#E11D48" shape="diamond" isAnimationActive={false} />
                </ScatterChart>
              </ResponsiveContainer>
            </div>
            <p className="text-xs text-slate-500 mt-2">Each dot is one transaction. Teal: normal; orange: confirmed fraud; red diamond: this one.</p>
          </Card>

          <Card title="Recent transactions" pad={false}>
            <Table><thead><tr><th className={th}>When</th><th className={th}>Amount</th><th className={th}>Type</th><th className={th}>Where</th><th className={th}>Device</th><th className={th}>Decision</th></tr></thead>
              <tbody>{d.timeline.slice(0, 25).map((x: any) => (
                <tr key={x.transaction_id} className={x.transaction_id === t.transaction_id ? "bg-rose-50" : ""}>
                  <td className={`${td} whitespace-nowrap`}>{dt(x.ts)}</td><td className={`${td} tabular-nums`}>{money(x.amount)}</td>
                  <td className={td}>{KIND[x.transaction_type]}</td><td className={td}>{x.merchant_name ?? ""}{x.merchant_city ? `, ${x.merchant_city}` : ""}</td>
                  <td className={`${td} font-mono text-xs`}>{x.device_id ?? ""}</td>
                  <td className={td}>{x.action ? humanize(x.action) : "history"}{x.label === "fraud" ? <> · <Badge tone="bad">fraud</Badge></> : null}</td>
                </tr>))}</tbody></Table>
          </Card>
        </div>

        <div className="flex-[1_1_340px] min-w-0 flex flex-col gap-4">
          {(d.hold || outreach) && (
            <Card title="Hold and member contact">
              <div className="flex flex-col gap-3 text-sm">
                {d.hold && <p><strong>Hold:</strong> {humanize(d.hold.status)}{d.hold.resolved_by ? ` by ${d.hold.resolved_by}` : ""} · placed {dt(d.hold.placed_at)}</p>}
                {d.outreach.map((o: any) => (
                  <div key={o.outreach_id} className="border border-line rounded-lg p-3 flex flex-col gap-2">
                    <span className="text-xs text-slate-500">{o.channel.toUpperCase()} · {dt(o.sent_at)} · {humanize(o.status)}</span>
                    <p className="bg-surface rounded-lg px-3 py-2">{o.message}</p>
                    {o.reply_text && <p className="self-end bg-teal text-white rounded-lg px-3 py-1.5 font-semibold">{o.reply_text}</p>}
                    {o.status === "sent" && me.tenant.is_demo && canWork && (
                      <div className="flex flex-wrap gap-2 items-center border-t border-line pt-2">
                        <span className="text-xs text-slate-600">Member simulator (demo):</span>
                        <Button small variant="good" onClick={async () => { await api.post(`/api/outreach/${o.outreach_id}/simulate-reply`, { text: "YES" }); load(); refresh(); }}>Reply YES</Button>
                        <Button small variant="danger" onClick={async () => { await api.post(`/api/outreach/${o.outreach_id}/simulate-reply`, { text: "NO" }); load(); refresh(); }}>Reply NO</Button>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </Card>
          )}
          <Card title="Recent locations"><LocationMap points={points} />
            <p className="text-xs text-slate-500 mt-2">Dashed line joins purchases in time order. Red: this transaction.</p></Card>
          <Card title="Devices" pad={false}>
            <Table><thead><tr><th className={th}>Device</th><th className={th}>First seen</th><th className={th}>Uses</th></tr></thead>
              <tbody>{d.devices.map((v: any) => (
                <tr key={v.device_id} className={v.device_id === t.device_id ? "bg-amber-50" : ""}>
                  <td className={`${td} font-mono text-xs`}>{v.device_id}{v.device_id === t.device_id && <div className="font-sans text-amber-800">this transaction</div>}</td>
                  <td className={`${td} whitespace-nowrap`}>{dt(v.first_seen)}</td><td className={td}>{v.transactions}</td>
                </tr>))}</tbody></Table>
          </Card>
          {d.member_events.length > 0 && (
            <Card title="Account changes, last 30 days">
              <ul className="text-sm flex flex-col gap-1.5">{d.member_events.map((e: any, i: number) => <li key={i}><span className="text-slate-500">{dt(e.ts)}</span> · {humanize(e.event_type)}</li>)}</ul>
            </Card>
          )}
          <Card title="Member-facing message">
            <p className="text-sm text-slate-700">{exp.member}</p>
            <p className="text-xs text-slate-500 mt-2">No rule names, scores or fraud language, by design.</p>
          </Card>
          <Card title="Case history">
            <ol className="text-sm flex flex-col gap-2">{d.events.map((e: any, i: number) => (
              <li key={i} className="flex flex-col"><span className="text-xs text-slate-500">{dt(e.ts)} · {e.actor}</span><span>{humanize(e.action)}{e.note ? `: ${e.note}` : ""}</span></li>
            ))}</ol>
          </Card>
          <Card title="All features" actions={<Button small variant="ghost" onClick={() => setShowFeatures(!showFeatures)}>{showFeatures ? "Hide" : "Show"}</Button>}>
            {showFeatures ? (
              <dl className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-4 gap-y-1 text-xs">{Object.entries(d.features).map(([k, v]) => (
                <div key={k} className="contents"><dt className="text-slate-600 truncate">{k}</dt><dd className="font-mono text-right">{v === null ? "null" : String(v)}</dd></div>
              ))}</dl>
            ) : <p className="text-sm text-slate-600">{Object.keys(d.features).length} point-in-time features, exactly as scored.</p>}
          </Card>
        </div>
      </div>

      <Modal open={!!confirm} title={ACTIONS.find((a) => a.action === confirm)?.label ?? ""} onClose={() => setConfirm(null)}
        footer={<><Button onClick={() => setConfirm(null)}>Cancel</Button>
          <Button variant={confirm === "mark_fraud" ? "danger" : "primary"} disabled={busy} onClick={() => confirm && act(confirm, note)}>Confirm</Button></>}>
        <div className="flex flex-col gap-3 text-sm">
          <p>{{
            mark_fraud: "Close the case as fraud. This labels the transaction for the learning loop" + (holdActive ? " and declines the held transaction." : "."),
            mark_legit: "Close the case as legitimate. This labels the transaction for the learning loop" + (holdActive ? " and releases the hold." : "."),
            contact_member: "Send the member a 'Was this you?' message. Their YES or NO reply updates this case.",
            release_hold: "Release the hold so the transaction goes through. The case stays open for review.",
            escalate: "Escalate to a senior analyst and mark the case urgent.",
          }[confirm ?? ""]}</p>
          <label className="flex flex-col gap-1.5 font-semibold">Note (optional)
            <textarea value={note} onChange={(e) => setNote(e.target.value)} rows={3} className="border border-slate-300 rounded-lg px-3 py-2 font-normal" />
          </label>
        </div>
      </Modal>
    </div>
  );
}
