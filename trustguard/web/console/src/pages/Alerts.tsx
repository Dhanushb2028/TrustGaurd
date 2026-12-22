import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../api";
import { Badge, Card, Empty, ErrorNote, PageHeader, Spinner, Table, severityTone, td, th } from "../components/ui";
import { KIND, ago, money, until } from "../format";

type Alert = {
  case_id: string; transaction_id: string; member_id: string; severity: string; priority: string; status: string;
  origin: string; summary: string; opened_at: string; sla_due_at: string; amount: number; txn_ts: string;
  transaction_type: string; score: number; band: string; action: string; assignee: string | null; related_count: number;
};
type SortKey = "sla" | "amount" | "severity" | "age" | "score";
const SEV = { critical: 3, high: 2, medium: 1, low: 0 } as Record<string, number>;
const STATUS_LABEL: Record<string, string> = {
  open: "Open", in_review: "In review", awaiting_member: "Waiting on member", escalated: "Escalated", closed: "Closed",
};

export default function Alerts() {
  const [rows, setRows] = useState<Alert[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [status, setStatus] = useState("open");
  const [severity, setSeverity] = useState("");
  const [q, setQ] = useState("");
  const [sort, setSort] = useState<{ key: SortKey; dir: 1 | -1 }>({ key: "sla", dir: 1 });
  const [cursor, setCursor] = useState(0);
  const [now, setNow] = useState(Date.now());
  const nav = useNavigate();

  const load = useCallback(() => {
    const p = new URLSearchParams({ status });
    if (severity) p.set("severity", severity);
    if (q) p.set("q", q);
    api.get<{ alerts: Alert[] }>(`/api/alerts?${p}`).then((r) => { setRows(r.alerts); setError(null); }).catch(setError);
  }, [status, severity, q]);
  useEffect(() => { load(); const t = setInterval(load, 15000); return () => clearInterval(t); }, [load]);
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(t); }, []);

  const sorted = useMemo(() => {
    if (!rows) return [];
    const val = (a: Alert): number => ({
      sla: new Date(a.sla_due_at).getTime() - (a.priority === "urgent" ? 1e12 : 0),
      amount: Number(a.amount), severity: SEV[a.severity] ?? 0, age: -new Date(a.opened_at).getTime(), score: a.score,
    }[sort.key]);
    return [...rows].sort((a, b) => (val(a) - val(b)) * sort.dir);
  }, [rows, sort]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.target as HTMLElement).closest("input, select, textarea")) return;
      if (e.key === "j") setCursor((c) => Math.min(c + 1, sorted.length - 1));
      if (e.key === "k") setCursor((c) => Math.max(c - 1, 0));
      if (e.key === "Enter" && sorted[cursor]) nav(`/cases/${sorted[cursor].case_id}`);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [sorted, cursor, nav]);

  const header = (key: SortKey, label: string) => (
    <th className={th} aria-sort={sort.key === key ? (sort.dir === 1 ? "ascending" : "descending") : "none"}>
      <button className="uppercase tracking-wide font-semibold min-h-[28px]" onClick={() => setSort((s) => ({ key, dir: s.key === key ? (s.dir === 1 ? -1 : 1) : key === "sla" ? 1 : -1 }))}>
        {label}{sort.key === key ? (sort.dir === 1 ? " ↑" : " ↓") : ""}
      </button>
    </th>
  );

  return (
    <div className="flex flex-col gap-4">
      <PageHeader title="Alert queue" sub={<>Urgent first, then by SLA. Keyboard: <kbd>j</kbd>/<kbd>k</kbd> to move, <kbd>Enter</kbd> to open.</>} />
      <Card pad={false}>
        <div className="flex flex-wrap gap-3 p-4 border-b border-line items-end">
          <label className="flex flex-col gap-1 text-xs font-semibold text-slate-600">Status
            <select value={status} onChange={(e) => setStatus(e.target.value)} className="border border-slate-300 rounded-lg px-3 py-2 text-sm font-normal text-slate-900 min-h-[40px]">
              <option value="open">All open</option><option value="new">New</option><option value="in_review">In review</option>
              <option value="awaiting_member">Waiting on member</option><option value="escalated">Escalated</option>
              <option value="closed">Closed</option><option value="all">Everything</option>
            </select>
          </label>
          <label className="flex flex-col gap-1 text-xs font-semibold text-slate-600">Severity
            <select value={severity} onChange={(e) => setSeverity(e.target.value)} className="border border-slate-300 rounded-lg px-3 py-2 text-sm font-normal text-slate-900 min-h-[40px]">
              <option value="">Any</option><option value="critical">Critical</option><option value="high">High</option>
              <option value="medium">Medium</option><option value="low">Low</option>
            </select>
          </label>
          <label className="flex flex-col gap-1 text-xs font-semibold text-slate-600 flex-1 min-w-[200px]">Search
            <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Member, transaction or reason"
                   className="border border-slate-300 rounded-lg px-3 py-2 text-sm font-normal text-slate-900 min-h-[40px]" />
          </label>
          <span className="text-sm text-slate-600 pb-2">{rows ? `${rows.length} alerts` : ""}</span>
        </div>
        <ErrorNote error={error} />
        {!rows ? <Spinner /> : sorted.length === 0 ? <Empty>Nothing in this view. New alerts appear here as transactions are scored.</Empty> : (
          <Table>
            <thead><tr>
              {header("severity", "Severity")}{header("amount", "Amount")}
              <th className={th}>Member</th><th className={th}>Why it was flagged</th><th className={th}>Status</th>
              {header("score", "Score")}{header("age", "Age")}{header("sla", "SLA")}
            </tr></thead>
            <tbody>
              {sorted.map((a, i) => {
                const sla = until(a.sla_due_at, now);
                return (
                  <tr key={a.case_id} onClick={() => nav(`/cases/${a.case_id}`)}
                      className={`cursor-pointer hover:bg-cyan-50/60 ${i === cursor ? "bg-cyan-50 outline outline-2 -outline-offset-2 outline-teal" : ""}`}>
                    <td className={td}><div className="flex flex-col gap-1 items-start">
                      <Badge tone={severityTone(a.severity)}>{a.severity}</Badge>
                      {a.priority === "urgent" && <Badge tone="urgent">Urgent</Badge>}
                    </div></td>
                    <td className={`${td} font-semibold whitespace-nowrap`}>{money(a.amount)}<div className="text-xs font-normal text-slate-500">{KIND[a.transaction_type] ?? a.transaction_type}</div></td>
                    <td className={`${td} font-mono text-xs`}>{a.member_id}</td>
                    <td className={`${td} max-w-[420px]`}>
                      <a href={`/cases/${a.case_id}`} onClick={(e) => { e.preventDefault(); nav(`/cases/${a.case_id}`); }} className="text-slate-900 hover:text-teal">{a.summary}</a>
                      {a.related_count > 0 && <div className="text-xs text-slate-600 mt-0.5">+{a.related_count} related transaction{a.related_count > 1 ? "s" : ""} grouped into this case</div>}
                      {a.origin === "autonomous_hold" && <div className="text-xs text-violet-700 mt-0.5">Held automatically; member asked to confirm</div>}
                    </td>
                    <td className={td}><Badge tone={a.status === "escalated" ? "bad" : a.status === "awaiting_member" ? "shadow" : a.status === "closed" ? "good" : "neutral"}>{STATUS_LABEL[a.status] ?? a.status}</Badge>
                      {a.assignee && <div className="text-xs text-slate-500 mt-1">{a.assignee}</div>}</td>
                    <td className={`${td} tabular-nums`}>{a.score}</td>
                    <td className={`${td} whitespace-nowrap text-slate-600`}>{ago(a.opened_at, now)}</td>
                    <td className={`${td} whitespace-nowrap tabular-nums font-medium ${a.status === "closed" ? "text-slate-400" : sla.overdue ? "text-rose-700" : "text-slate-700"}`}>
                      {a.status === "closed" ? "done" : sla.text}</td>
                  </tr>
                );
              })}
            </tbody>
          </Table>
        )}
      </Card>
    </div>
  );
}
