import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { Badge, Button, Card, ErrorNote, PageHeader, Spinner, Table, td, th } from "../components/ui";

export default function Audit() {
  const [rows, setRows] = useState<any[] | null>(null);
  const [action, setAction] = useState("");
  const [verify, setVerify] = useState<any>(null);
  const [error, setError] = useState<unknown>(null);
  const load = useCallback((before?: number) => {
    const p = new URLSearchParams({ limit: "100" });
    if (action) p.set("action", action);
    if (before) p.set("before", String(before));
    api.get<{ entries: any[] }>(`/api/audit?${p}`).then((r) => setRows((prev) => (before ? [...(prev ?? []), ...r.entries] : r.entries))).catch(setError);
  }, [action]);
  useEffect(() => { setRows(null); load(); }, [load]);

  return (
    <div className="flex flex-col gap-4">
      <PageHeader title="Audit log" sub="Append-only and hash-chained: each entry includes the hash of the one before it, so any edit, deletion or reordering breaks the chain."
        actions={<Button variant="primary" onClick={() => api.get("/api/audit/verify").then(setVerify).catch(setError)}>Verify chain</Button>} />
      <ErrorNote error={error} />
      {verify && (
        <div role="status" className={`rounded-lg border px-4 py-3 text-sm ${verify.ok ? "bg-emerald-50 border-emerald-200 text-emerald-900" : "bg-rose-50 border-rose-200 text-rose-900"}`}>
          {verify.ok ? `Chain verified: ${verify.entries.toLocaleString()} entries, head #${verify.head_seq} ${verify.head_hash.slice(0, 16)}…` : `Verification FAILED: ${verify.error}`}
        </div>)}
      <Card pad={false} title={<label className="flex items-center gap-2 text-sm">Filter by action
        <select value={action} onChange={(e) => setAction(e.target.value)} className="border border-slate-300 rounded-lg px-3 py-1.5 min-h-[36px]">
          <option value="">All</option><option value="rule.">Rules</option><option value="case.">Cases</option><option value="autonomous.">Autonomous</option>
          <option value="outreach.">Member outreach</option><option value="tenant.">Tenant</option><option value="console.">Sign-ins</option><option value="transaction.">Transactions</option>
        </select></label>}>
        {!rows ? <Spinner /> : (<>
          <Table><thead><tr><th className={th}>#</th><th className={th}>Time</th><th className={th}>Actor</th><th className={th}>Action</th><th className={th}>Entity</th><th className={th}>Details</th><th className={th}>Hash</th></tr></thead>
            <tbody>{rows.map((r) => (
              <tr key={r.seq}><td className={`${td} tabular-nums`}>{r.seq}</td><td className={`${td} whitespace-nowrap text-xs`}>{new Date(r.ts_us / 1000).toLocaleString()}</td>
                <td className={`${td} text-xs`}>{r.actor}</td><td className={td}><Badge tone="info">{r.action}</Badge></td>
                <td className={`${td} text-xs font-mono`}>{r.entity_type}:{r.entity_id.length > 20 ? r.entity_id.slice(0, 18) + "…" : r.entity_id}</td>
                <td className={`${td} text-xs font-mono max-w-[360px] break-all text-slate-600`}>{r.payload.length > 220 ? r.payload.slice(0, 220) + "…" : r.payload}</td>
                <td className={`${td} text-xs font-mono text-slate-500`}>{r.entry_hash.slice(0, 10)}…</td></tr>))}</tbody></Table>
          {rows.length > 0 && rows.at(-1).seq > 1 && <div className="p-4"><Button small onClick={() => load(rows.at(-1).seq)}>Load older</Button></div>}
        </>)}
      </Card>
    </div>
  );
}
