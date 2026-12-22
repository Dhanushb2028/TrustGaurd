// Thin client for the console API. The session token lives in sessionStorage (cleared when the
// tab closes); the server re-checks the user's role on every request.

const TOKEN_KEY = "tg.console.token";

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

export function getToken(): string | null {
  try {
    return sessionStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string | null) {
  try {
    if (token) sessionStorage.setItem(TOKEN_KEY, token);
    else sessionStorage.removeItem(TOKEN_KEY);
  } catch {
    /* storage unavailable: the session lasts for this page only */
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  if (res.status === 401 && path !== "/api/login") {
    setToken(null);
    window.dispatchEvent(new Event("tg:signed-out"));
  }
  if (!res.ok) {
    let msg = res.statusText;
    try {
      const j = await res.json();
      msg = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail ?? j);
    } catch {
      /* not JSON */
    }
    throw new ApiError(res.status, msg);
  }
  return res.json() as Promise<T>;
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body: unknown = {}) => request<T>("POST", path, body),
  put: <T>(path: string, body: unknown) => request<T>("PUT", path, body),
  patch: <T>(path: string, body: unknown) => request<T>("PATCH", path, body),
  del: <T>(path: string) => request<T>("DELETE", path),
  async download(path: string, filename: string) {
    const res = await fetch(path, { headers: { Authorization: `Bearer ${getToken() ?? ""}` } });
    if (!res.ok) throw new ApiError(res.status, res.statusText);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  },
};

export type Me = {
  user: { name: string; email: string; role: string; id: string };
  tenant: { id: string; slug: string; name: string; is_demo: boolean; plan: string; autonomy_level: number; autonomy_name: string; status: string };
  counts: { pending_rules: number; pending_models: number; open_cases: number; unread_notifications: number };
};

export const can = {
  work: (role: string) => ["analyst", "senior_analyst", "admin"].includes(role),
  approve: (role: string) => ["senior_analyst", "admin"].includes(role),
  admin: (role: string) => role === "admin",
  audit: (role: string) => ["admin", "auditor", "trustguard_support"].includes(role),
};
