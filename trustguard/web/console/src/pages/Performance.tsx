import { useEffect, useState } from "react";
import { Area, AreaChart, Bar, CartesianGrid, ComposedChart, Legend, Line, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api } from "../api";
import { Badge, Card, ErrorNote, PageHeader, Spinner, Stat, Table, td, th } from "../components/ui";
import { day, money, num, pct } from "../format";

export function Graduation({ g }: { g: any }) {
  const rows = [
    ["Reviewed decisions", `${num(g.reviewed_decisions)} of ${num(g.min_reviewed_decisions)}`, g.reviewed_decisions >= g.min_reviewed_decisions],
    ["Analyst agreement", `${pct(g.analyst_agreement)} (target ${pct(g.min_analyst_agreement, 0)})`, (g.analyst_agreement ?? 0) >= g.min_analyst_agreement],
    ["Precision of autonomous-eligible decisions", `${pct(g.precision_autonomous)} (target ${pct(g.min_precision_autonomous, 0)})`, (g.precision_autonomous ?? 0) >= g.min_precision_autonomous],
  ] as const;
  return (
    <div className="flex flex-col gap-3 text-sm">
      <p className="flex flex-wrap gap-2 items-center">Level <strong>{g.level}</strong> of a plan maximum of <strong>{g.plan_cap}</strong> ·
        {g.recommend_upgrade ? <Badge tone="good">Ready to recommend next level</Badge> : g.recommend_downgrade ? <Badge tone="bad">Below target</Badge> : <Badge tone="neutral">Not ready yet</Badge>}</p>
      <ul className="flex flex-col gap-1.5">{rows.map(([k, v, okay]) => (
        <li key={k} className="flex justify-between gap-4"><span>{k}</span><span className={okay ? "text-teal font-semibold" : "text-slate-700"}>{v}</span></li>))}</ul>
      <p className="text-slate-600">{g.explanation} Rolling {g.window_days}-day window. A person always makes the change.</p>
    </div>
  );
}

export default function Performance() {
  const [days, setDays] = useState(30);
  const [d, setD] = useState<any>(null);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => { setD(null); api.get(`/api/dashboard?days=${days}`).then(setD).catch(setError); }, [days]);

  return (
    <div className="flex flex-col gap-4">
      <PageHeader title="Performance" sub="Measured from decisions and the outcomes your institution has confirmed. An alert counts as correct only once its fraud is confirmed."
        actions={<label className="flex items-center gap-2 text-sm">Window
          <select value={days} onChange={(e) => setDays(Number(e.target.value))} className="border border-slate-300 rounded-lg px-3 py-2 min-h-[40px]">
            {[7, 30, 60, 90].map((x) => <option key={x} value={x}>Last {x} days</option>)}</select></label>} />
      <ErrorNote error={error} />
      {!d ? <Spinner /> : (<>
        <div className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-6 gap-3">
          <Stat label="Fraud caught" value={num(d.fraud_caught)} sub={`of ${num(d.labeled_fraud)} confirmed`} tone="good" />
          <Stat label="Fraud dollars caught" value={money(d.fraud_dollars_caught, 0)} sub={`of ${money(d.fraud_dollars_total_known, 0)} confirmed`} tone="good" />
          <Stat label="Recall" value={pct(d.recall)} sub="share of confirmed fraud flagged" />
          <Stat label="Precision" value={pct(d.precision)} sub={`${pct(d.precision_among_resolved)} among resolved alerts`} />
          <Stat label="False positive rate" value={pct(d.false_positive_rate, 2)} sub="unconfirmed alerts / non-fraud" />
          <Stat label="Alert volume" value={num(d.alerts_per_1000, 2)} sub="alerts per 1,000 transactions" />
          <Stat label="Analyst hours saved" value={num(d.analyst_hours_saved, 1)} sub="estimate, see basis below" />
          <Stat label="Median time to decision" value={d.median_minutes_to_decision === null ? "n/a" : `${num(d.median_minutes_to_decision, 0)} min`} sub="case opened to closed by an analyst" />
          <Stat label="Model agreement" value={pct(d.model_agreement_rate)} sub={`${num(d.second_opinions)} second opinions`} />
          <Stat label="Open cases" value={num(d.open_cases)} sub={`${num(d.overdue_cases)} past SLA`} tone={d.overdue_cases ? "bad" : undefined} />
          <Stat label="Holds placed" value={num(d.holds)} sub="temporary, member asked to confirm" />
          <Stat label="Transactions" value={num(d.transactions)} sub={`${day(d.window.start)} to ${day(d.window.end)}`} />
        </div>
        <div className="flex flex-wrap gap-4">
          <Card title="Daily volume and fraud caught" className="flex-[2_1_560px] min-w-0">
            <div className="h-72"><ResponsiveContainer><ComposedChart data={d.daily.map((x: any) => ({ ...x, day: x.day.slice(5) }))}>
              <CartesianGrid stroke="#E2E8F0" vertical={false} /><XAxis dataKey="day" tick={{ fontSize: 11 }} />
              <YAxis yAxisId="l" tick={{ fontSize: 11 }} /><YAxis yAxisId="r" orientation="right" tick={{ fontSize: 11 }} allowDecimals={false} />
              <Tooltip /><Legend wrapperStyle={{ fontSize: 12 }} />
              <Area yAxisId="l" dataKey="transactions" name="Transactions" fill="#E2E8F0" stroke="#94A3B8" />
              <Bar yAxisId="r" dataKey="alerts" name="Alerts" fill="#F59E0B" />
              <Line yAxisId="r" dataKey="fraud_caught" name="Fraud caught" stroke="#0E7490" strokeWidth={2} dot={false} />
            </ComposedChart></ResponsiveContainer></div>
          </Card>
          <Card title="Independence curve" className="flex-[1_1_360px] min-w-0">
            <div className="h-60"><ResponsiveContainer><AreaChart data={d.independence_curve.map((x: any) => ({ ...x, pct: x.share_needing_analyst * 100, week: x.week.slice(5) }))}>
              <CartesianGrid stroke="#E2E8F0" vertical={false} /><XAxis dataKey="week" tick={{ fontSize: 11 }} /><YAxis tick={{ fontSize: 11 }} unit="%" />
              <Tooltip formatter={(v: any) => `${Number(v).toFixed(2)}%`} /><Area dataKey="pct" name="Decisions needing an analyst" stroke="#0E7490" fill="#5EEAD4" fillOpacity={0.4} />
            </AreaChart></ResponsiveContainer></div>
            <p className="text-xs text-slate-600 mt-2">Share of decisions each week that needed a person. It falls as rules and the second opinion improve.</p>
          </Card>
        </div>
        <div className="flex flex-wrap gap-4">
          <Card title="Drift indicators" className="flex-[1_1_420px] min-w-0" pad={false}>
            <Table><thead><tr><th className={th}>Signal</th><th className={th}>PSI (last 7 days vs prior)</th><th className={th}>Status</th></tr></thead>
              <tbody>{d.drift.map((x: any) => (<tr key={x.signal}><td className={td}>{x.signal}</td><td className={`${td} tabular-nums`}>{x.psi ?? "n/a"}</td>
                <td className={td}><Badge tone={x.status === "stable" ? "good" : x.status === "watch" ? "warn" : x.status === "drifting" ? "bad" : "neutral"}>{x.status}</Badge></td></tr>))}</tbody></Table>
            <p className="text-xs text-slate-600 px-4 py-3">Population stability index: under 0.1 stable, 0.1 to 0.25 watch, above 0.25 drifting (triggers a rule review).</p>
          </Card>
          <Card title="Autonomy graduation" className="flex-[1_1_420px] min-w-0"><Graduation g={d.graduation} /></Card>
        </div>
        <p className="text-xs text-slate-600">Analyst hours saved: {d.analyst_hours_saved_basis}. Second-opinion fallbacks (timeouts or invalid output): {num(d.second_opinion_fallbacks)}. Rule evaluation p50: {d.rule_eval_p50_ms} ms.</p>
      </>)}
    </div>
  );
}
