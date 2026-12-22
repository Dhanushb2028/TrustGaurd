import { useCallback, useEffect, useState } from "react";
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, can } from "../api";
import { useSession } from "../App";
import { RuleCard } from "../components/RuleView";
import { Badge, Button, Card, Empty, ErrorNote, Modal, PageHeader, Spinner, Table, severityTone, td, th } from "../components/ui";
import { day, dt, humanize, num } from "../format";

export default function Library() {
  const { me, refresh } = useSession();
  const [rules, setRules] = useState<any[] | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [pending, setPending] = useState<{ kind: "rollback" | "retire"; rule: string; version?: number } | null>(null);
  const [note, setNote] = useState("");
  const approver = can.approve(me.user.role);

  const load = useCallback(() => api.get<{ rules: any[] }>("/api/rules").then((r) => setRules(r.rules)).catch(setError), []);
  useEffect(() => { load(); }, [load]);

  const submit = async () => {
    if (!pending) return;
    try {
      if (pending.kind === "rollback") await api.post(`/api/rules/${pending.rule}/rollback`, { version: pending.version, note });
      else await api.post(`/api/rules/${pending.rule}/retire`, { note });
      setPending(null); setNote(""); load(); refresh();
    } catch (e) { setError(e); }
  };

  return (
    <div className="flex flex-col gap-4">
      <PageHeader title="Rule library" sub="Every rule with its full version history. Versions never change once written: an edit is a new version, and rollback re-activates an earlier one under a new approval." />
      <ErrorNote error={error} />
      <Card pad={false}>
        {!rules ? <Spinner /> : rules.length === 0 ? <Empty>No rules yet. Approve proposals in the approval queue to build the rule set.</Empty> : (
          <Table>
            <thead><tr><th className={th}>Rule</th><th className={th}>Status</th><th className={th}>Version</th><th className={th}>Severity</th><th className={th}>Score</th><th className={th}>Typology</th><th className={th}>Fired</th><th className={th}>Confirmed fraud</th><th className={th}></th></tr></thead>
            <tbody>
              {rules.map((r) => {
                const fired = r.performance.reduce((s: number, p: any) => s + p.fired, 0);
                const conf = r.performance.reduce((s: number, p: any) => s + p.confirmed, 0);
                const isOpen = open === r.rule_id;
                return [
                  <tr key={r.rule_id} className={isOpen ? "bg-cyan-50/60" : ""}>
                    <td className={td}><div className="font-mono text-xs text-slate-500">{r.rule_id}</div><div className="font-medium">{r.name}</div></td>
                    <td className={td}><Badge tone={r.status === "active" ? "good" : r.status === "shadow" ? "shadow" : "neutral"}>{r.status}</Badge></td>
                    <td className={td}>v{r.current_version}</td>
                    <td className={td}><Badge tone={severityTone(r.severity)}>{r.severity}</Badge></td>
                    <td className={`${td} tabular-nums`}>+{r.score}</td>
                    <td className={td}>{humanize(r.typology ?? "general")}</td>
                    <td className={`${td} tabular-nums`}>{r.status === "shadow" ? <span title="would have fired">{num(r.shadow_stats?.would_fire ?? 0)} (shadow)</span> : num(fired)}</td>
                    <td className={`${td} tabular-nums`}>{num(r.status === "shadow" ? r.shadow_stats?.confirmed ?? 0 : conf)}</td>
                    <td className={td}><Button small variant="ghost" onClick={() => setOpen(isOpen ? null : r.rule_id)}>{isOpen ? "Hide" : "History"}</Button></td>
                  </tr>,
                  isOpen && (
                    <tr key={r.rule_id + "-x"}><td colSpan={9} className="p-4 bg-surface border-b border-line">
                      <div className="flex flex-wrap gap-4">
                        <div className="flex-[1_1_380px] min-w-0 flex flex-col gap-3">
                          {r.live && <RuleCard def={r.live.definition} label={`Live: v${r.live.version}`} />}
                          <Card title="Performance by week">
                            {r.performance.length === 0 ? <p className="text-sm text-slate-600">No firings recorded yet.</p> : (
                              <div className="h-52"><ResponsiveContainer><BarChart data={r.performance.map((p: any) => ({ ...p, week: day(p.week) }))}>
                                <CartesianGrid stroke="#E2E8F0" vertical={false} /><XAxis dataKey="week" tick={{ fontSize: 11 }} /><YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
                                <Tooltip /><Legend wrapperStyle={{ fontSize: 12 }} />
                                <Bar dataKey="fired" name="Fired" fill="#94A3B8" /><Bar dataKey="confirmed" name="Confirmed fraud" fill="#0E7490" /><Bar dataKey="cleared" name="Cleared as legit" fill="#F59E0B" />
                              </BarChart></ResponsiveContainer></div>)}
                          </Card>
                        </div>
                        <Card title="Version history" className="flex-[1_1_380px] min-w-0" pad={false} actions={approver && r.live && <Button small variant="danger" onClick={() => setPending({ kind: "retire", rule: r.rule_id })}>Retire</Button>}>
                          <Table><thead><tr><th className={th}>Version</th><th className={th}>Status</th><th className={th}>Approval</th><th className={th}>Created</th><th className={th}></th></tr></thead>
                            <tbody>{[...r.versions].reverse().map((v: any) => (
                              <tr key={v.version}><td className={td}>v{v.version}<div className="text-xs text-slate-500">score {v.definition.score}</div></td>
                                <td className={td}><Badge tone={v.status === "active" ? "good" : v.status === "shadow" ? "shadow" : "neutral"}>{v.status}</Badge></td>
                                <td className={`${td} text-xs`}>{v.approval_decision ? <>{v.approval_decision} by {v.approved_by_name} ({v.approver_role?.replace("_", " ")})<br />{dt(v.approved_at)}</> : "none"}</td>
                                <td className={`${td} text-xs`}>{dt(v.created_at)}<br />{v.created_by}</td>
                                <td className={td}>{approver && v.status === "retired" && v.approval_decision && <Button small onClick={() => setPending({ kind: "rollback", rule: r.rule_id, version: v.version })}>Roll back to v{v.version}</Button>}</td>
                              </tr>))}</tbody></Table>
                        </Card>
                      </div>
                    </td></tr>
                  ),
                ];
              })}
            </tbody>
          </Table>)}
      </Card>
      <Modal open={!!pending} title={pending?.kind === "rollback" ? `Roll back ${pending.rule} to v${pending.version}` : `Retire ${pending?.rule}`} onClose={() => setPending(null)}
        footer={<><Button onClick={() => setPending(null)}>Cancel</Button><Button variant={pending?.kind === "retire" ? "danger" : "primary"} disabled={note.trim().length < 3} onClick={submit}>Confirm</Button></>}>
        <label className="flex flex-col gap-2 text-sm font-semibold">Reason (required, recorded in the audit log)
          <textarea value={note} onChange={(e) => setNote(e.target.value)} rows={3} className="border border-slate-300 rounded-lg px-3 py-2 font-normal" /></label>
      </Modal>
    </div>
  );
}
