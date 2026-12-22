import { useCallback, useEffect, useState } from "react";
import { api, can } from "../api";
import { useSession } from "../App";
import { RuleCard } from "../components/RuleView";
import { Badge, Button, Card, Empty, ErrorNote, Modal, PageHeader, Spinner, Table, td, th } from "../components/ui";
import { dt, money, num, pct } from "../format";

type P = any;

function Metric({ label, a, b, fmt = pct, better = "up" }: { label: string; a?: number | null; b?: number | null; fmt?: (v: any) => string; better?: "up" | "down" }) {
  const delta = a !== undefined && a !== null && b !== undefined && b !== null ? b - a : null;
  const good = delta === null ? null : better === "up" ? delta > 0 : delta < 0;
  return (
    <tr><td className={td}>{label}</td><td className={`${td} tabular-nums text-slate-600`}>{a === undefined ? "" : fmt(a)}</td>
      <td className={`${td} tabular-nums font-semibold`}>{fmt(b)}</td>
      <td className={`${td} tabular-nums ${good === null || delta === 0 ? "text-slate-400" : good ? "text-teal" : "text-rose-700"}`}>
        {delta === null || delta === 0 ? "" : `${delta > 0 ? "+" : ""}${fmt === pct ? (delta * 100).toFixed(1) + " pts" : fmt(delta)}`}</td></tr>
  );
}

export default function Approvals() {
  const { me, refresh } = useSession();
  const [list, setList] = useState<P[] | null>(null);
  const [status, setStatus] = useState("pending");
  const [sel, setSel] = useState<string | null>(null);
  const [runs, setRuns] = useState<any>(null);
  const [error, setError] = useState<unknown>(null);
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState("");
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [check, setCheck] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  const approver = can.approve(me.user.role);

  const load = useCallback(async () => {
    try {
      const [p, r] = await Promise.all([api.get<{ proposals: P[] }>(`/api/rules/proposals?status=${status}`), api.get<any>("/api/rules/runs")]);
      setList(p.proposals);
      setRuns(r);
      setSel((s) => (s && p.proposals.some((x) => x.proposal_id === s) ? s : p.proposals[0]?.proposal_id ?? null));
    } catch (e) { setError(e); }
  }, [status]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => { if (!runs?.running) return; const t = setInterval(load, 3000); return () => clearInterval(t); }, [runs?.running, load]);

  const p = list?.find((x) => x.proposal_id === sel);
  const doAct = async (fn: () => Promise<unknown>) => {
    setBusy(true); setError(null);
    try { await fn(); setRejecting(false); setEditing(false); setReason(""); await load(); refresh(); } catch (e) { setError(e); } finally { setBusy(false); }
  };
  const approve = (mode: "activate" | "shadow", definition?: any) =>
    doAct(() => api.post(`/api/rules/proposals/${p.proposal_id}/approve`, { mode, definition: definition ?? null }));
  const startEdit = () => { setDraft(JSON.stringify(p.definition, null, 2)); setCheck(null); setEditing(true); };
  const runCheck = async () => {
    try { setCheck(await api.post("/api/rules/lint", { definition: JSON.parse(draft), backtest: true })); }
    catch (e) { setCheck({ issues: [{ level: "error", message: String((e as Error).message) }] }); }
  };

  const bt = p?.backtest ?? {};
  return (
    <div className="flex flex-col gap-4">
      <PageHeader title="Rule approval queue"
        sub="Every rule the AI proposes waits here. Nothing goes live until a senior analyst or admin approves it, and the database enforces that."
        actions={approver && <>
          <Button onClick={() => doAct(() => api.post("/api/rules/generate", { kind: "update" }))} disabled={busy || runs?.running}>
            {runs?.running ? "Rule review running…" : "Run rule review now"}</Button>
        </>} />
      <ErrorNote error={error} />
      <div className="flex flex-wrap gap-4 items-start">
        <Card className="flex-[1_1_300px] min-w-0" pad={false} title={
          <div className="flex gap-1" role="tablist">
            {["pending", "shadow", "approved", "rejected"].map((s) => (
              <button key={s} role="tab" aria-selected={status === s} onClick={() => setStatus(s)}
                className={`px-3 py-1.5 rounded-lg text-sm font-medium min-h-[36px] ${status === s ? "bg-navy text-white" : "text-slate-600 hover:bg-surface"}`}>
                {s[0].toUpperCase() + s.slice(1)}</button>))}
          </div>}>
          {!list ? <Spinner /> : list.length === 0 ? <Empty>No {status} proposals.</Empty> : (
            <ul className="divide-y divide-line">{list.map((x) => (
              <li key={x.proposal_id}>
                <button onClick={() => { setSel(x.proposal_id); setEditing(false); }}
                  className={`w-full text-left px-4 py-3 flex flex-col gap-1 min-h-[44px] ${x.proposal_id === sel ? "bg-cyan-50" : "hover:bg-surface"}`}>
                  <span className="flex gap-2 items-center flex-wrap">
                    <Badge tone={x.kind === "new" ? "info" : x.kind === "modify" ? "warn" : "bad"}>{x.kind}</Badge>
                    <span className="text-xs text-slate-500 font-mono">{x.rule_id}</span>
                    <span className="text-xs text-slate-500">{x.created_by}</span>
                  </span>
                  <span className="text-sm font-medium text-slate-900 line-clamp-2">{x.definition?.name ?? `Retire ${x.rule_id}: ${x.current?.definition?.name ?? ""}`}</span>
                  <span className="text-xs text-slate-600">Holdout precision {pct(x.backtest?.after?.precision ?? x.backtest?.before?.precision)} · {num(x.backtest?.after?.alerts_per_day ?? 0, 1)} alerts/day</span>
                </button></li>))}</ul>)}
        </Card>

        <div className="flex-[3_1_620px] min-w-0 flex flex-col gap-4">
          {!p ? null : (<>
            <Card title={p.definition?.name ?? `Retire ${p.rule_id}`} actions={approver && ["pending", "shadow"].includes(p.status) && (<>
              {p.kind !== "retire" && p.status === "pending" && <Button onClick={() => approve("shadow")} disabled={busy}>Send to shadow mode</Button>}
              {p.kind !== "retire" && p.status === "pending" && <Button onClick={startEdit} disabled={busy}>Edit, then approve</Button>}
              <Button variant="danger" onClick={() => setRejecting(true)} disabled={busy}>Reject</Button>
              <Button variant="primary" onClick={() => approve("activate")} disabled={busy}>{p.status === "shadow" ? "Promote to active" : p.kind === "retire" ? "Approve retirement" : "Approve"}</Button>
            </>)}>
              <div className="flex flex-col gap-4">
                <div className="flex flex-wrap gap-2 text-xs text-slate-600 items-center">
                  <Badge tone={p.kind === "new" ? "info" : p.kind === "modify" ? "warn" : "bad"}>{p.kind}</Badge>
                  <span className="font-mono">{p.rule_id}</span>
                  <span>Proposed {dt(p.created_at)} by {p.created_by}{p.run ? ` (${p.run.generator}${p.run.model ? `, ${p.run.model}` : ""}, ${p.run.kind} run)` : ""}</span>
                  {p.status !== "pending" && <Badge tone={p.status === "rejected" ? "bad" : p.status === "shadow" ? "shadow" : "good"}>{p.status}</Badge>}
                </div>
                {!approver && <p className="text-sm bg-amber-50 text-amber-900 rounded-lg px-3 py-2">Only senior analysts and admins can approve or reject rules. You can review the evidence.</p>}
                <div><h3 className="text-sm font-semibold mb-1">Why the AI proposes this</h3><p className="text-sm text-slate-700">{p.rationale}</p>
                  {p.expected?.addresses_rejection && <p className="text-sm text-slate-700 mt-1"><strong>How it addresses an earlier rejection:</strong> {p.expected.addresses_rejection}</p>}</div>
                <div className="flex flex-wrap gap-3">
                  <RuleCard def={p.current?.definition} label={p.current ? `Live now (v${p.current.version}, ${p.current.status})` : "Live now"} muted />
                  <RuleCard def={p.definition} label={p.kind === "retire" ? "After" : "Proposed"} />
                </div>
                {p.review_reason && <p className="text-sm bg-surface rounded-lg px-3 py-2"><strong>Reviewer note:</strong> {p.review_reason} {p.reviewer_name ? `(${p.reviewer_name})` : ""}</p>}
              </div>
            </Card>

            <Card title="Backtest on held-out data" actions={bt.window && <span className="text-xs text-slate-600">{bt.window.start?.slice(0, 10)} to {bt.window.end?.slice(0, 10)} · {num(bt.window.transactions)} transactions · {bt.window.fraud} confirmed fraud</span>}>
              <div className="flex flex-col gap-4">
                <Table><thead><tr><th className={th}>This rule</th><th className={th}>Before</th><th className={th}>After</th><th className={th}>Change</th></tr></thead>
                  <tbody>
                    <Metric label="Precision (alerts that were fraud)" a={bt.before?.precision} b={bt.after?.precision} />
                    <Metric label="Recall (share of fraud caught)" a={bt.before?.recall} b={bt.after?.recall} />
                    <Metric label="Alerts per day" a={bt.before?.alerts_per_day} b={bt.after?.alerts_per_day} fmt={(v) => num(v, 2)} better="down" />
                    <Metric label="Fraud dollars caught" a={bt.before?.fraud_dollars_caught} b={bt.after?.fraud_dollars_caught} fmt={(v) => money(v, 0)} />
                  </tbody></Table>
                {bt.rule_set_before && (
                  <Table><thead><tr><th className={th}>Whole rule set (score ≥ suspicious)</th><th className={th}>Before</th><th className={th}>After</th><th className={th}>Change</th></tr></thead>
                    <tbody>
                      <Metric label="Precision" a={bt.rule_set_before.precision} b={bt.rule_set_after?.precision} />
                      <Metric label="Recall" a={bt.rule_set_before.recall} b={bt.rule_set_after?.recall} />
                      <Metric label="Analyst alerts per day" a={bt.rule_set_before.alerts_per_day} b={bt.rule_set_after?.alerts_per_day} fmt={(v) => num(v, 2)} better="down" />
                    </tbody></Table>)}
                <div className="text-xs text-slate-600 flex flex-wrap gap-x-6 gap-y-1">
                  {bt.training && <span>Training window: precision {pct(bt.training.precision)}, recall {pct(bt.training.recall)}</span>}
                  {p.expected?.expected_precision !== undefined && <span>Generator's own estimate: precision {pct(p.expected.expected_precision)}{p.expected.expected_alerts_per_day ? `, ${p.expected.expected_alerts_per_day} alerts/day` : ""}</span>}
                </div>
                {p.lint?.length > 0 && <ul className="text-sm flex flex-col gap-1">{p.lint.map((l: any, i: number) => (
                  <li key={i}><Badge tone={l.level === "error" ? "bad" : "warn"}>{l.code}</Badge> {l.message}</li>))}</ul>}
              </div>
            </Card>

            {p.samples && (p.samples.caught?.length > 0 || p.samples.false_positives?.length > 0) && (
              <div className="flex flex-wrap gap-4">
                {[["Would have caught", p.samples.caught, "good"], ["Would have flagged wrongly", p.samples.false_positives, "bad"]].map(([title, rows, tone]: any) => (
                  <Card key={title} title={title} className="flex-1 min-w-[280px]" pad={false}>
                    {rows?.length ? <Table><thead><tr><th className={th}>Transaction</th><th className={th}>When</th><th className={th}>Amount</th></tr></thead>
                      <tbody>{rows.map((r: any) => <tr key={r.transaction_id}><td className={`${td} font-mono text-xs`}>{r.transaction_id}</td><td className={td}>{dt(r.event_ts)}</td><td className={`${td} tabular-nums`}><Badge tone={tone}>{money(r.amount)}</Badge></td></tr>)}</tbody></Table>
                      : <Empty>None in the holdout window.</Empty>}
                  </Card>))}
              </div>)}
          </>)}

          {runs && (
            <Card title="Rule generation runs" pad={false} actions={<span className="text-xs text-slate-600">Generator: {runs.model} (in-house)</span>}>
              <Table><thead><tr><th className={th}>When</th><th className={th}>Kind</th><th className={th}>Trigger</th><th className={th}>Generator</th><th className={th}>Result</th><th className={th}>Took</th></tr></thead>
                <tbody>{runs.runs.slice(0, 8).map((r: any) => (
                  <tr key={r.run_id}><td className={`${td} whitespace-nowrap`}>{dt(r.created_at)}</td><td className={td}>{r.kind}</td><td className={`${td} text-xs`}>{r.trigger}</td>
                    <td className={td}>{r.model ?? r.generator}</td>
                    <td className={td}>{r.status === "succeeded" ? `${r.summary?.proposed ?? 0} proposed` : <Badge tone={r.status === "failed" ? "bad" : "info"}>{r.status}</Badge>}{r.error ? <div className="text-xs text-rose-700">{r.error}</div> : null}</td>
                    <td className={`${td} tabular-nums whitespace-nowrap`}>{r.finished_at ? `${num((new Date(r.finished_at).getTime() - new Date(r.created_at).getTime()) / 1000)} s` : ""}</td></tr>))}</tbody></Table>
            </Card>)}
        </div>
      </div>

      <Modal open={rejecting} title="Reject this proposal" onClose={() => setRejecting(false)}
        footer={<><Button onClick={() => setRejecting(false)}>Cancel</Button><Button variant="danger" disabled={busy || reason.trim().length < 3}
          onClick={() => doAct(() => api.post(`/api/rules/proposals/${p.proposal_id}/reject`, { reason }))}>Reject</Button></>}>
        <label className="flex flex-col gap-2 text-sm font-semibold">Reason (required)
          <span className="font-normal text-slate-600">Your reason is shown to the rule generator the next time it runs, so it can learn what your institution does not want.</span>
          <textarea value={reason} onChange={(e) => setReason(e.target.value)} rows={4} className="border border-slate-300 rounded-lg px-3 py-2 font-normal" />
        </label>
      </Modal>

      <Modal open={editing} title="Edit, then approve" onClose={() => setEditing(false)}
        footer={<><Button onClick={() => setEditing(false)}>Cancel</Button><Button onClick={runCheck}>Check and backtest</Button>
          <Button variant="primary" disabled={busy || !check || check.issues?.some((i: any) => i.level === "error")}
            onClick={() => approve("activate", JSON.parse(draft))}>Approve edited rule</Button></>}>
        <div className="flex flex-col gap-3 text-sm">
          <p className="text-slate-600">Edit the rule definition. It is checked by the same compiler and linter as AI proposals, and backtested before you can approve it.</p>
          <textarea value={draft} onChange={(e) => { setDraft(e.target.value); setCheck(null); }} rows={16} spellCheck={false}
            className="font-mono text-xs border border-slate-300 rounded-lg px-3 py-2" aria-label="Rule definition (JSON)" />
          {check && (<div className="flex flex-col gap-1">
            {check.issues.length === 0 && <p className="text-teal font-semibold">No problems found.</p>}
            {check.issues.map((i: any, k: number) => <p key={k}><Badge tone={i.level === "error" ? "bad" : "warn"}>{i.code ?? i.level}</Badge> {i.message}</p>)}
            {check.backtest && <p>Backtest: precision {pct(check.backtest.after.precision)}, recall {pct(check.backtest.after.recall)}, {num(check.backtest.after.alerts_per_day, 2)} alerts/day.</p>}
          </div>)}
        </div>
      </Modal>
    </div>
  );
}
