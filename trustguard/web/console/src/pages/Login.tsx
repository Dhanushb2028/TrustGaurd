import { useEffect, useState, type FormEvent } from "react";
import { api, setToken } from "../api";
import { Button, ErrorNote } from "../components/ui";

type T = { slug: string; display_name: string; is_demo: boolean };

export default function Login({ onSignedIn }: { onSignedIn: () => void }) {
  const [tenants, setTenants] = useState<T[]>([]);
  const [tenant, setTenant] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api.get<T[]>("/api/login/tenants").then((t) => {
      setTenants(t);
      if (t[0]) setTenant(t[0].slug);
    }).catch(setError);
  }, []);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const r = await api.post<{ token: string }>("/api/login", { tenant, email, password });
      setToken(r.token);
      onSignedIn();
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  const domain = tenant.replace(/-/g, "") + ".demo";
  const fill = (local: string) => {
    setEmail(`${local}@${domain}`);
    setPassword("1234");
  };

  return (
    <div className="min-h-full bg-navy flex items-center justify-center p-4">
      <div className="w-full max-w-md flex flex-col gap-6">
        <div className="flex items-center gap-3 text-white justify-center">
          <svg aria-hidden="true" width="36" height="36" viewBox="0 0 24 24" fill="none" stroke="#5EEAD4" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M12 2.5 4 5.5v6c0 5 3.4 8.6 8 10 4.6-1.4 8-5 8-10v-6z" /><path d="m8.5 12 2.5 2.5 4.5-5" /></svg>
          <span className="font-display font-bold text-2xl">TrustGuard AI</span>
        </div>
        <form onSubmit={submit} className="bg-white rounded-2xl p-7 flex flex-col gap-4 shadow-2xl">
          <div>
            <h1 className="font-display text-xl font-bold text-navy">Analyst console</h1>
            <p className="text-sm text-slate-600 mt-1">Sign in to review alerts and approve rules.</p>
          </div>
          <ErrorNote error={error} />
          <label className="flex flex-col gap-1.5 text-sm font-semibold">Institution
            <select value={tenant} onChange={(e) => setTenant(e.target.value)} className="border border-slate-400 rounded-lg px-3 py-2.5 font-normal min-h-[44px]">
              {tenants.map((t) => <option key={t.slug} value={t.slug}>{t.display_name}</option>)}
            </select>
          </label>
          <label className="flex flex-col gap-1.5 text-sm font-semibold">Email
            <input type="email" autoComplete="username" value={email} onChange={(e) => setEmail(e.target.value)} required
                   className="border border-slate-400 rounded-lg px-3 py-2.5 font-normal min-h-[44px]" />
          </label>
          <label className="flex flex-col gap-1.5 text-sm font-semibold">Password
            <input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} required
                   className="border border-slate-400 rounded-lg px-3 py-2.5 font-normal min-h-[44px]" />
          </label>
          <Button type="submit" variant="primary" disabled={busy || !tenant}>{busy ? "Signing in…" : "Sign in"}</Button>
          <p className="text-xs text-slate-500">Production deployments sign in through the institution's identity provider (SAML or OIDC) with MFA.</p>
        </form>
        {tenants.length > 0 && (
          <div className="bg-navy-2 border border-navy-line rounded-xl p-4 text-sm text-mist flex flex-col gap-2">
            <span className="text-white font-semibold">Demo accounts (fictional institutions)</span>
            <div className="flex flex-wrap gap-2">
              {[["analyst", "Analyst"], ["senior", "Senior analyst"], ["admin", "Admin"], ["auditor", "Auditor"]].map(([l, n]) => (
                <button key={l} type="button" onClick={() => fill(l)} className="rounded-full border border-navy-line px-3 py-1.5 text-mint hover:bg-navy min-h-[36px]">{n}</button>
              ))}
            </div>
            <span className="text-xs">Fills the form with the demo password. Senior analysts and admins can approve rules.</span>
          </div>
        )}
      </div>
    </div>
  );
}
