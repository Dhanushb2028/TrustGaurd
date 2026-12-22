export const money = (v: number | string | null | undefined, digits = 2) =>
  v === null || v === undefined || v === "" ? "n/a"
    : `$${Number(v).toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits })}`;

export const pct = (v: number | null | undefined, digits = 1) =>
  v === null || v === undefined ? "n/a" : `${(v * 100).toFixed(digits)}%`;

export const num = (v: number | null | undefined, digits = 0) =>
  v === null || v === undefined ? "n/a" : Number(v).toLocaleString("en-US", { maximumFractionDigits: digits, minimumFractionDigits: digits });

export const dt = (v: string | null | undefined) =>
  v ? new Date(v).toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "n/a";

export const day = (v: string | null | undefined) =>
  v ? new Date(v).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" }) : "n/a";

export function ago(v: string, now = Date.now()) {
  const s = Math.max(0, (now - new Date(v).getTime()) / 1000);
  if (s < 60) return `${Math.floor(s)}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  return `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h`;
}

export function until(v: string, now = Date.now()) {
  const s = (new Date(v).getTime() - now) / 1000;
  const abs = Math.abs(s);
  const txt = abs < 3600 ? `${Math.floor(abs / 60)}m` : abs < 86400 ? `${Math.floor(abs / 3600)}h ${Math.floor((abs % 3600) / 60)}m` : `${Math.floor(abs / 86400)}d`;
  return { overdue: s < 0, text: s < 0 ? `${txt} overdue` : `${txt} left` };
}

export const KIND: Record<string, string> = {
  card_not_present: "Online card", card_present: "Card in person", p2p: "P2P transfer", wire: "Wire", ach: "ACH",
  atm: "ATM", check_deposit: "Check deposit", bill_pay: "Bill pay",
};

export const humanize = (s: string) => s.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());

const OPS: Record<string, string> = {
  eq: "=", neq: "≠", gt: ">", gte: "≥", lt: "<", lte: "≤", in: "is one of", not_in: "is not one of",
  between: "between", contains: "contains", regex: "matches", is_null: "is unknown", is_not_null: "is known",
};

// Render a rule's conditions as readable lines for analysts.
export function conditionLines(node: any, depth = 0): { depth: number; text: string }[] {
  if (!node || typeof node !== "object") return [];
  if (node.all || node.any) {
    const kind = node.all ? "ALL of" : "ANY of";
    const kids = (node.all || node.any) as any[];
    const out = depth === 0 && node.all ? [] : [{ depth, text: kind }];
    const d = depth === 0 && node.all ? depth : depth + 1;
    kids.forEach((k) => out.push(...conditionLines(k, d)));
    return out;
  }
  if (node.not) return [{ depth, text: "NOT" }, ...conditionLines(node.not, depth + 1)];
  const v = Array.isArray(node.value) ? node.value.join(node.op === "between" ? " and " : ", ") : node.value === undefined ? "" : String(node.value);
  return [{ depth, text: `${humanize(node.feature)} ${OPS[node.op] ?? node.op} ${v}`.trim() }];
}
