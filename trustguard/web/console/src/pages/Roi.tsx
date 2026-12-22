import { useEffect, useState } from "react";
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api } from "../api";
import { useSession } from "../App";
import { Button, Card, ErrorNote, PageHeader, Spinner, Stat, Table, td, th } from "../components/ui";
import { day, money, num, pct } from "../format";

export default function Roi() {
  const { me } = useSession();
  const [r, setR] = useState<any>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => { api.get("/api/roi?days=60").then(setR).catch(setError); }, []);
  const exportPdf = async () => {
    setBusy(true);
    try { await api.download("/api/roi.pdf?days=60", `trustguard-trial-roi-${me.tenant.slug}.pdf`); } catch (e) { setError(e); } finally { setBusy(false); }
  };
  if (!r) return error ? <ErrorNote error={error} /> : <Spinner />;
  const t = r.trustguard, b = r.baseline;
  const rows: [string, any, any, (v: any) => string][] = [
    ["Alerts raised", t.alerts, b.alerts, (v) => num(v)],
    ["Alerts per day", t.alerts_per_day, b.alerts_per_day, (v) => num(v, 1)],
    ["Confirmed fraud caught", t.fraud_caught, b.fraud_caught, (v) => num(v)],
    ["Share of confirmed fraud caught (recall)", t.recall, b.recall, (v) => pct(v)],
    ["Alerts that were confirmed fraud (precision)", t.precision, b.precision, (v) => pct(v)],
    ["Fraud dollars caught", t.fraud_dollars_caught, b.fraud_dollars_caught, (v) => money(v, 0)],
    ["Dollars at risk flagged", t.dollars_at_risk_flagged, b.dollars_at_risk_flagged, (v) => money(v, 0)],
    ["Alerts without confirmed fraud", t.alerts_without_confirmed_fraud, b.alerts_without_confirmed_fraud, (v) => num(v)],
  ];
  return (
    <div className="flex flex-col gap-4">
      <PageHeader title="Trial ROI report" sub={<>TrustGuard (observe mode) compared with the institution's current alerting over {num(r.window.days, 0)} days, {day(r.window.start)} to {day(r.window.end)}, {num(r.window.transactions)} transactions.{r.is_demo && <strong> Demo data: fictional institution and transactions.</strong>}</>}
        actions={<Button variant="primary" onClick={exportPdf} disabled={busy}>{busy ? "Preparing…" : "Export PDF"}</Button>} />
      <ErrorNote error={error} />
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <Stat label="Extra fraud caught" value={num(r.fraud_caught_only_by_trustguard)} sub={`missed by the current method; ${num(r.fraud_caught_only_by_baseline)} the other way`} tone="good" />
        <Stat label="Extra fraud dollars caught" value={money(r.additional_fraud_dollars_caught, 0)} sub="during the trial" tone="good" />
        <Stat label="Projected yearly extra" value={money(r.projected_annual_additional_savings, 0)} sub={`vs ${money(r.annual_subscription_cost, 0)} subscription`} />
        <Stat label="Return on subscription" value={r.roi_multiple === null ? "n/a" : `${num(r.roi_multiple, 1)}x`} sub={`net ${money(r.projected_net_annual_benefit, 0)} a year`} tone={r.projected_net_annual_benefit > 0 ? "good" : "bad"} />
      </div>
      <div className="flex flex-wrap gap-4">
        <Card title="Side by side" className="flex-[3_1_560px] min-w-0" pad={false}>
          <Table><thead><tr><th className={th}></th><th className={th}>TrustGuard</th><th className={th}>Current method</th></tr></thead>
            <tbody>{rows.map(([k, a, c, f]) => <tr key={k}><td className={td}>{k}</td><td className={`${td} font-semibold tabular-nums text-teal`}>{f(a)}</td><td className={`${td} tabular-nums`}>{f(c)}</td></tr>)}</tbody></Table>
        </Card>
        <Card title="Confirmed fraud caught" className="flex-[2_1_360px] min-w-0">
          <div className="h-64"><ResponsiveContainer><BarChart data={[
            { name: "Both", v: r.fraud_caught_by_both }, { name: "Only TrustGuard", v: r.fraud_caught_only_by_trustguard },
            { name: "Only current", v: r.fraud_caught_only_by_baseline },
            { name: "Neither", v: r.confirmed_fraud_total - r.fraud_caught_by_both - r.fraud_caught_only_by_trustguard - r.fraud_caught_only_by_baseline }]}>
            <CartesianGrid stroke="#E2E8F0" vertical={false} /><XAxis dataKey="name" tick={{ fontSize: 11 }} /><YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
            <Tooltip /><Legend wrapperStyle={{ fontSize: 12 }} /><Bar dataKey="v" name="Confirmed fraud cases" fill="#0E7490" />
          </BarChart></ResponsiveContainer></div>
        </Card>
      </div>
      <Card title="Method and limits">
        <ul className="text-sm text-slate-700 list-disc pl-5 flex flex-col gap-1.5">
          <li><strong>Current method:</strong> {r.baseline_description}. Change it in Tenant Admin to match the institution's real alert rules.</li>
          {r.notes.map((n: string) => <li key={n}>{n}</li>)}
        </ul>
      </Card>
    </div>
  );
}
