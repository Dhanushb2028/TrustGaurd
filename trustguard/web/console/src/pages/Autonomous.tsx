import { useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { api, can } from "../api";
import { useSession } from "../App";
import { Badge, Button, Card, Empty, ErrorNote, PageHeader, Spinner, Stat, Table, td, th } from "../components/ui";
import { KIND, dt, humanize, money } from "../format";

const LABEL: Record<string, string> = {
  hold: "Placed hold", member_outreach: "Messaged member", release_on_yes: "Released on YES", card_block: "Blocked card",
  escalate_no_reply: "Escalated: no reply", escalate_member_no: "Escalated: member said NO", autonomy_downgrade: "Stepped down autonomy",
};

export default function Autonomous() {
  const { me } = useSession();
  const [rows, setRows] = useState<any[] | null>(null);
  const [filter, setFilter] = useState("unreviewed");
  const [error, setError] = useState<unknown>(null);
  const load = useCallback(() => api.get<{ actions: any[] }>("/api/autonomous-actions").then((r) => setRows(r.actions)).catch(setError), []);
  useEffect(() => { load(); }, [load]);
  const review = async (id: string, verdict: string) => {
    try { await api.post(`/api/autonomous-actions/${id}/review`, { verdict }); load(); } catch (e) { setError(e); }
  };
  const shown = useMemo(() => (rows ?? []).filter((r) => filter === "all" || (filter === "unreviewed" ? !r.review_verdict : r.review_verdict === filter)), [rows, filter]);
  const counts = useMemo(() => {
    const r = rows ?? [];
    return { total: r.length, unreviewed: r.filter((x) => !x.review_verdict).length, correct: r.filter((x) => x.review_verdict === "correct").length,
             incorrect: r.filter((x) => x.review_verdict === "incorrect").length };
  }, [rows]);

  return (
    <div className="flex flex-col gap-4">
      <PageHeader title="Autonomous actions" sub={`Everything TrustGuard did on its own, with its reasoning. At Level ${me.tenant.autonomy_level} analysts review ${me.tenant.autonomy_level >= 3 ? "a sample and every edge case" : "every autonomous action"} after the fact; verdicts feed the graduation metrics.`} />
      <ErrorNote error={error} />
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <Stat label="Actions" value={counts.total} /><Stat label="Awaiting review" value={counts.unreviewed} />
        <Stat label="Marked correct" value={counts.correct} tone="good" /><Stat label="Marked incorrect" value={counts.incorrect} tone={counts.incorrect ? "bad" : undefined} />
      </div>
      <Card pad={false} title={<div className="flex gap-1">{["unreviewed", "correct", "incorrect", "all"].map((f) => (
        <button key={f} onClick={() => setFilter(f)} className={`px-3 py-1.5 rounded-lg text-sm font-medium min-h-[36px] ${filter === f ? "bg-navy text-white" : "text-slate-600 hover:bg-surface"}`}>{humanize(f)}</button>))}</div>}>
        {!rows ? <Spinner /> : shown.length === 0 ? <Empty>No actions in this view.</Empty> : (
          <Table><thead><tr><th className={th}>When</th><th className={th}>Action</th><th className={th}>Transaction</th><th className={th}>Reasoning</th><th className={th}>Outcome</th><th className={th}>Review</th></tr></thead>
            <tbody>{shown.map((a) => (
              <tr key={a.action_id}>
                <td className={`${td} whitespace-nowrap`}>{dt(a.created_at)}<div className="text-xs text-slate-500">Level {a.autonomy_level}</div></td>
                <td className={td}><Badge tone={a.action_type.startsWith("escalate") || a.action_type === "card_block" ? "bad" : a.action_type === "release_on_yes" ? "good" : "shadow"}>{LABEL[a.action_type] ?? a.action_type}</Badge></td>
                <td className={td}>{money(a.amount)} {KIND[a.transaction_type]?.toLowerCase()}{a.merchant_name ? ` at ${a.merchant_name}` : ""}
                  <div className="text-xs"><span className="font-mono text-slate-500">{a.member_id}</span>{a.case_id && <> · <Link className="text-teal" to={`/cases/${a.case_id}`}>case</Link></>}</div></td>
                <td className={`${td} max-w-[420px] text-slate-700`}>{a.reasoning}</td>
                <td className={td}>{a.outcome ?? <span className="text-slate-400">pending</span>}</td>
                <td className={`${td} whitespace-nowrap`}>{a.review_verdict ? (
                  <span><Badge tone={a.review_verdict === "correct" ? "good" : "bad"}>{a.review_verdict}</Badge><div className="text-xs text-slate-500 mt-1">{a.reviewer}</div></span>
                ) : can.work(me.user.role) ? (
                  <span className="flex gap-1.5"><Button small variant="good" onClick={() => review(a.action_id, "correct")}>Correct</Button><Button small onClick={() => review(a.action_id, "incorrect")}>Incorrect</Button></span>
                ) : <span className="text-slate-400">not reviewed</span>}</td>
              </tr>))}</tbody></Table>)}
      </Card>
    </div>
  );
}
