import { useEffect, useRef, type ReactNode } from "react";

export function Card({ title, actions, children, className = "", pad = true }: {
  title?: ReactNode; actions?: ReactNode; children: ReactNode; className?: string; pad?: boolean;
}) {
  return (
    <section className={`bg-white border border-line rounded-xl ${className}`}>
      {(title || actions) && (
        <header className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5 border-b border-line">
          {typeof title === "string" ? <h2 className="font-display font-semibold text-[15px] text-navy">{title}</h2> : title}
          {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
        </header>
      )}
      <div className={pad ? "p-5" : ""}>{children}</div>
    </section>
  );
}

const TONES: Record<string, string> = {
  critical: "bg-rose-100 text-rose-800", high: "bg-orange-100 text-orange-800", medium: "bg-amber-100 text-amber-900",
  low: "bg-slate-100 text-slate-700", urgent: "bg-rose-600 text-white", good: "bg-emerald-100 text-emerald-800",
  info: "bg-cyan-100 text-cyan-900", neutral: "bg-slate-100 text-slate-700", warn: "bg-amber-100 text-amber-900",
  navy: "bg-navy text-white", shadow: "bg-violet-100 text-violet-800", bad: "bg-rose-100 text-rose-800",
};

export function Badge({ tone = "neutral", children }: { tone?: string; children: ReactNode }) {
  return <span className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-xs font-semibold whitespace-nowrap ${TONES[tone] ?? TONES.neutral}`}>{children}</span>;
}

export function Button({ children, onClick, variant = "secondary", disabled, type = "button", title, kbd, small }: {
  children: ReactNode; onClick?: () => void; variant?: "primary" | "secondary" | "danger" | "ghost" | "good";
  disabled?: boolean; type?: "button" | "submit"; title?: string; kbd?: string; small?: boolean;
}) {
  const base = `inline-flex items-center justify-center gap-2 rounded-lg font-semibold transition disabled:opacity-40 disabled:cursor-not-allowed ${small ? "px-3 py-1.5 text-[13px] min-h-[36px]" : "px-4 py-2 text-sm min-h-[40px]"}`;
  const v = {
    primary: "bg-navy text-white hover:bg-navy-2",
    secondary: "bg-white text-slate-900 border border-slate-300 hover:bg-slate-50",
    danger: "bg-rose-700 text-white hover:bg-rose-800",
    good: "bg-teal text-white hover:bg-teal-dark",
    ghost: "text-teal hover:bg-cyan-50",
  }[variant];
  return (
    <button type={type} className={`${base} ${v}`} onClick={onClick} disabled={disabled} title={title}>
      {children}
      {kbd && <kbd className="ml-0.5 opacity-80">{kbd}</kbd>}
    </button>
  );
}

export function Stat({ label, value, sub, tone }: { label: string; value: ReactNode; sub?: ReactNode; tone?: "good" | "bad" }) {
  return (
    <div className="bg-white border border-line rounded-xl px-5 py-4 flex flex-col gap-1 min-w-0">
      <span className="text-[13px] text-slate-600">{label}</span>
      <span className={`font-display text-2xl font-bold ${tone === "good" ? "text-teal" : tone === "bad" ? "text-rose-700" : "text-navy"}`}>{value}</span>
      {sub && <span className="text-xs text-slate-500">{sub}</span>}
    </div>
  );
}

export function Spinner({ label = "Loading" }: { label?: string }) {
  return (
    <div role="status" className="flex items-center gap-3 text-slate-600 text-sm p-6">
      <span className="h-4 w-4 rounded-full border-2 border-teal border-t-transparent animate-spin" aria-hidden="true" />
      {label}…
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="text-sm text-slate-600 p-8 text-center">{children}</div>;
}

export function ErrorNote({ error }: { error: unknown }) {
  if (!error) return null;
  return <div role="alert" className="rounded-lg bg-rose-50 border border-rose-200 text-rose-800 text-sm px-4 py-3">{String((error as Error).message ?? error)}</div>;
}

export function Modal({ title, open, onClose, children, footer }: {
  title: string; open: boolean; onClose: () => void; children: ReactNode; footer?: ReactNode;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    ref.current?.querySelector<HTMLElement>("textarea, input, select, button")?.focus();
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-[1000] bg-slate-900/50 flex items-center justify-center p-4" onClick={onClose}>
      <div ref={ref} role="dialog" aria-modal="true" aria-label={title}
           className="bg-white rounded-2xl shadow-2xl w-full max-w-2xl max-h-[90vh] overflow-auto" onClick={(e) => e.stopPropagation()}>
        <header className="px-6 py-4 border-b border-line flex items-center justify-between gap-4">
          <h2 className="font-display text-lg font-semibold">{title}</h2>
          <button aria-label="Close" className="text-slate-500 hover:text-slate-900 text-2xl leading-none px-2 min-h-[40px]" onClick={onClose}>×</button>
        </header>
        <div className="p-6">{children}</div>
        {footer && <footer className="px-6 py-4 border-t border-line flex flex-wrap justify-end gap-2">{footer}</footer>}
      </div>
    </div>
  );
}

export function PageHeader({ title, sub, actions }: { title: string; sub?: ReactNode; actions?: ReactNode }) {
  return (
    <div className="flex flex-wrap items-end justify-between gap-4 mb-5">
      <div className="min-w-0">
        <h1 className="font-display text-2xl font-bold text-navy">{title}</h1>
        {sub && <p className="text-sm text-slate-600 mt-1 max-w-3xl">{sub}</p>}
      </div>
      {actions && <div className="flex flex-wrap gap-2">{actions}</div>}
    </div>
  );
}

export function Table({ children }: { children: ReactNode }) {
  return <div className="overflow-x-auto"><table className="w-full text-sm border-collapse">{children}</table></div>;
}
export const th = "text-left font-semibold text-slate-600 text-xs uppercase tracking-wide px-4 py-2.5 border-b border-line bg-surface whitespace-nowrap";
export const td = "px-4 py-2.5 border-b border-line align-top";

export const severityTone = (s: string) => ({ critical: "critical", high: "high", medium: "medium", low: "low" }[s] ?? "neutral");
