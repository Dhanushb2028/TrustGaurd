import { conditionLines } from "../format";
import { Badge, severityTone } from "./ui";

export function Conditions({ conditions }: { conditions: any }) {
  return (
    <ul className="font-mono text-[13px] leading-6 bg-surface rounded-lg px-3 py-2">
      {conditionLines(conditions).map((l, i) => (
        <li key={i} style={{ paddingLeft: l.depth * 18 }} className={/^(ALL|ANY|NOT)/.test(l.text) ? "text-violet-800 font-semibold" : ""}>{l.text}</li>
      ))}
    </ul>
  );
}

export function RuleCard({ def, label, muted }: { def: any; label: string; muted?: boolean }) {
  if (!def) return (
    <div className="border border-dashed border-slate-300 rounded-lg p-4 text-sm text-slate-500 flex-1 min-w-[260px]">{label}: none</div>
  );
  return (
    <div className={`border rounded-lg p-4 flex flex-col gap-2 flex-1 min-w-[260px] ${muted ? "border-line bg-slate-50" : "border-teal/40 bg-white"}`}>
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <span className="text-xs font-semibold uppercase tracking-wide text-slate-500">{label}</span>
        <span className="flex gap-1.5"><Badge tone={severityTone(def.severity)}>{def.severity}</Badge><Badge tone="navy">+{def.score}</Badge></span>
      </div>
      <strong className="text-[15px]">{def.name}</strong>
      <Conditions conditions={def.conditions} />
      <p className="text-xs text-slate-600"><span className="font-semibold">Alert text:</span> {def.explanation_template}</p>
    </div>
  );
}
