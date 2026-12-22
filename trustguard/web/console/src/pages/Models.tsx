import { useCallback, useEffect, useState } from "react";
import { api, can } from "../api";
import { useSession } from "../App";
import { Badge, Button, Card, Empty, ErrorNote, Modal, PageHeader, Spinner, Stat, Table, td, th } from "../components/ui";
import { dt, money, num, pct } from "../format";

type Version = {
  model_id: string; version: number; status: string; sha256: string; metrics: any; comparison: any; trigger: string;
  created_by: string; created_at: string; approved_at: string | null; approver_role: string | null;
  approved_by_name: string | null; decision_note: string | null; bytes: number;
};
type Data = { versions: Version[]; training: boolean; mode: string; thresholds: { likely_fraud: number; likely_legit: number } };

const STATUS_TONE: Record<string, string> = { active: "good", candidate: "warn", retired: "neutral", rejected: "bad" };

function MetricRows({ m, other }: { m: any; other?: any }) {
  if (!m) return <Empty>No held-out results.</Empty>;
  const rows: [string, string, number | null | undefined, number | null | undefined, boolean][] = [
    ["Ranking quality (average precision)", "average_precision", m.average_precision, other?.average_precision, true],
    ["ROC AUC", "roc_auc", m.roc_auc, other?.roc_auc, true],
    ["Precision when it says likely fraud", "likely_fraud_precision", m.likely_fraud_precision, other?.likely_fraud_precision, true],
    ["Share of fraud it calls likely fraud", "likely_fraud_recall", m.likely_fraud_recall, other?.likely_fraud_recall, true],
    ["Precision in its riskiest 0.5%", "precision_top_0_5pct", m.precision_top_0_5pct, other?.precision_top_0_5pct, true],
    ["Calibration error (lower is better)", "calibration_error", m.calibration_error, other?.calibration_error, false],
  ];
  return (
    <Table>
      <thead><tr><th className={th}>Held-out measure</th><th className={th}>This model</th>{other && <th className={th}>Current champion</th>}</tr></thead>
      <tbody>
        {rows.map(([label, key, v, o, higher]) => {
          const better = other && v != null && o != null && (higher ? v > o : v < o);
          const fmt = (x: number | null | undefined) => x == null ? "n/a" : key === "calibration_error" ? x.toFixed(4) : key === "average_precision" ? x.toFixed(3) : key.includes("precision") || key.includes("recall") ? pct(x) : x.toFixed(3);
          return (
            <tr key={key}><td className={td}>{label}</td>
              <td className={`${td} tabular-nums font-semibold ${better ? "text-emerald-700" : ""}`}>{fmt(v)}</td>
              {other && <td className={`${td} tabular-nums`}>{fmt(o)}</td>}</tr>);
        })}
        <tr><td className={td}>Fraud dollars in its riskiest 0.5%</td><td className={`${td} tabular-nums font-semibold`}>{money(m.fraud_dollars_in_top_0_5pct ?? 0)}</td>
          {other && <td className={`${td} tabular-nums`}>{money(other.fraud_dollars_in_top_0_5pct ?? 0)}</td>}</tr>
        <tr><td className={td}>Fraud it would call likely legit</td><td className={`${td} tabular-nums`}>{num(m.fraud_called_likely_legit)} of {num(m.fraud)}</td>
          {other && <td className={`${td} tabular-nums`}>{num(other.fraud_called_likely_legit)} of {num(other.fraud)}</td>}</tr>
      </tbody>
    </Table>
  );
}

export default function Models() {
  const { me, refresh } = useSession();
  const [data, setData] = useState<Data | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [act, setAct] = useState<{ kind: "approve" | "reject" | "rollback" | "off"; v?: Version } | null>(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const approver = can.approve(me.user.role);

  const load = useCallback(() => api.get<Data>("/api/models").then((d) => {
    setData(d);
    setOpen((o) => o ?? (d.versions.find((v) => v.status === "candidate") ?? d.versions.find((v) => v.status === "active"))?.model_id ?? null);
  }).catch(setError), []);
  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    if (!data?.training) return;
    const t = setInterval(load, 4000);
    return () => clearInterval(t);
  }, [data?.training, load]);

  const submit = async () => {
    if (!act) return;
    setBusy(true);
    try {
      if (act.kind === "approve") await api.post(`/api/models/${act.v!.model_id}/approve`, { note });
      if (act.kind === "reject") await api.post(`/api/models/${act.v!.model_id}/reject`, { reason: note });
      if (act.kind === "rollback") await api.post(`/api/models/${act.v!.model_id}/rollback`, { note });
      if (act.kind === "off") await api.post(`/api/models/turn-off`, { note });
      setAct(null); setNote(""); load(); refresh();
    } catch (e) { setError(e); } finally { setBusy(false); }
  };
  const train = async () => {
    try { await api.post("/api/models/train", {}); load(); } catch (e) { setError(e); }
  };

  const active = data?.versions.find((v) => v.status === "active");
  const sel = data?.versions.find((v) => v.model_id === open) ?? null;
  const h = active?.metrics?.holdout;

  return (
    <div className="flex flex-col gap-4">
      <PageHeader title="Second-opinion model"
        sub="TrustGuard Sentinel is your institution's own model, trained only on your confirmed outcomes. It runs inside TrustGuard on ordinary CPUs: no outside AI service, no per-transaction fee. A new version is a challenger until a senior analyst or admin approves it."
        actions={approver && data?.mode === "sentinel" && <Button variant="primary" disabled={data?.training} onClick={train}>{data?.training ? "Training…" : "Train a challenger"}</Button>} />
      <ErrorNote error={error} />
      {data && data.mode !== "sentinel" && <Card><p className="text-sm">This deployment is set to use a self-hosted language model (<b>{data.mode}</b>) for second opinions instead of Sentinel.</p></Card>}
      {!data ? <Spinner /> : (
        <>
          <div className="grid gap-4 grid-cols-[repeat(auto-fit,minmax(190px,1fr))]">
            <Stat label="Live model" value={active ? `Sentinel v${active.version}` : "None"} sub={active ? `approved ${dt(active.approved_at)} by ${active.approved_by_name ?? active.approver_role}` : "Rules decide alone until a model is approved"} />
            <Stat label="Held-out ranking quality" value={h?.average_precision != null ? h.average_precision.toFixed(3) : "n/a"} sub="average precision, 1.0 is perfect" />
            <Stat label="Calibration error" value={h?.calibration_error != null ? h.calibration_error.toFixed(4) : "n/a"} sub="how far probabilities are from what happened" />
            <Stat label="Verdict cut-offs" value={`≥ ${pct(data.thresholds.likely_fraud, 0)} fraud`} sub={`'likely legit' only at ≤ ${pct(data.thresholds.likely_legit, 0)}; a hold also needs the confidence set in Tenant admin`} />
          </div>

          <Card title="Versions" pad={false} actions={approver && active && <Button small variant="danger" onClick={() => setAct({ kind: "off" })}>Turn off</Button>}>
            {data.versions.length === 0 ? <Empty>No model yet. {approver ? "Train a challenger to start." : "A senior analyst or admin can train one."}</Empty> : (
              <Table>
                <thead><tr><th className={th}>Version</th><th className={th}>Status</th><th className={th}>Trained</th><th className={th}>Trigger</th><th className={th}>Held-out avg precision</th><th className={th}>vs champion</th><th className={th}>Decision</th><th className={th}></th></tr></thead>
                <tbody>{data.versions.map((v) => {
                  const ch = v.comparison?.average_precision_change;
                  return (
                    <tr key={v.model_id} className={open === v.model_id ? "bg-surface" : ""}>
                      <td className={`${td} font-semibold`}>v{v.version}</td>
                      <td className={td}><Badge tone={STATUS_TONE[v.status]}>{v.status}</Badge></td>
                      <td className={`${td} whitespace-nowrap`}>{dt(v.created_at)}</td>
                      <td className={`${td} text-xs`}>{v.trigger}</td>
                      <td className={`${td} tabular-nums`}>{v.metrics?.holdout?.average_precision?.toFixed(3) ?? "n/a"}</td>
                      <td className={`${td} tabular-nums`}>{ch == null ? "first model" : <span className={ch >= 0 ? "text-emerald-700" : "text-rose-700"}>{ch >= 0 ? "+" : ""}{ch.toFixed(3)}</span>}</td>
                      <td className={`${td} text-xs`}>{v.approved_at ? `${v.approved_by_name ?? v.approver_role}, ${dt(v.approved_at)}` : v.decision_note ?? ""}</td>
                      <td className={td}><Button small onClick={() => setOpen(v.model_id)}>Details</Button></td>
                    </tr>);
                })}</tbody>
              </Table>)}
          </Card>

          {sel && (
            <Card title={`Sentinel v${sel.version}`} actions={approver && (
              sel.status === "candidate" ? <><Button small onClick={() => setAct({ kind: "reject", v: sel })}>Reject</Button><Button small variant="primary" onClick={() => setAct({ kind: "approve", v: sel })}>Approve and make live</Button></>
                : sel.status === "retired" ? <Button small onClick={() => setAct({ kind: "rollback", v: sel })}>Roll back to this version</Button> : null)}>
              <div className="flex flex-col gap-4 text-sm">
                <MetricRows m={sel.comparison?.challenger ?? sel.metrics?.holdout} other={sel.status === "candidate" ? sel.comparison?.champion : undefined} />
                <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1.5">
                  <dt className="text-slate-600">Held-out window</dt><dd>{sel.metrics?.holdout_window ? `${dt(sel.metrics.holdout_window.start)} to ${dt(sel.metrics.holdout_window.end)}, ${num(sel.metrics.holdout_window.transactions)} transactions, ${num(sel.metrics.holdout_window.fraud)} confirmed fraud` : "n/a"}</dd>
                  <dt className="text-slate-600">Training window</dt><dd>{sel.metrics?.training_window ? `${num(sel.metrics.training_window.transactions)} transactions, ${num(sel.metrics.training_window.fraud)} confirmed fraud` : "n/a"}</dd>
                  <dt className="text-slate-600">Model</dt><dd>{num(sel.metrics?.trees)} trees over {num(sel.metrics?.features)} features, trained in {sel.metrics?.seconds_to_train}s, {num(sel.bytes / 1024)} KB</dd>
                  <dt className="text-slate-600">SHA-256</dt><dd className="font-mono text-xs break-all">{sel.sha256}</dd>
                  {sel.decision_note && <><dt className="text-slate-600">Note</dt><dd>{sel.decision_note}</dd></>}
                </dl>
                <p className="text-slate-600">Held-out data is later in time than anything the model was trained or calibrated on. Verdicts: "likely fraud" at a calibrated probability of {pct(data.thresholds.likely_fraud, 0)} or more; "likely legit" only at {pct(data.thresholds.likely_legit, 0)} or less; everything between goes to an analyst. The worst automatic step it can contribute to is a temporary hold with a "Was this you?" message, at autonomy level 2 or higher.</p>
              </div>
            </Card>)}
        </>)}

      <Modal open={!!act} title={act?.kind === "approve" ? `Approve Sentinel v${act.v?.version}` : act?.kind === "reject" ? `Reject Sentinel v${act?.v?.version}` : act?.kind === "rollback" ? `Roll back to Sentinel v${act?.v?.version}` : "Turn off the second-opinion model"}
        onClose={() => setAct(null)}
        footer={<><Button onClick={() => setAct(null)}>Cancel</Button><Button variant={act?.kind === "reject" || act?.kind === "off" ? "danger" : "primary"} disabled={busy || note.trim().length < 3} onClick={submit}>Confirm</Button></>}>
        <label className="flex flex-col gap-2 text-sm font-semibold">{act?.kind === "reject" ? "Reason (required)" : "Note for the audit log (required)"}
          {act?.kind === "approve" && <span className="font-normal text-slate-600">It replaces the current model for every new decision within about a second. You can roll back at any time.</span>}
          {act?.kind === "off" && <span className="font-normal text-slate-600">Decisions will use the rules alone until another model is approved.</span>}
          <textarea value={note} onChange={(e) => setNote(e.target.value)} rows={3} className="border border-slate-300 rounded-lg px-3 py-2 font-normal" />
        </label>
      </Modal>
    </div>
  );
}
