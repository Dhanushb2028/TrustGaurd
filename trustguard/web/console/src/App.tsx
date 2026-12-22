import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import { BrowserRouter, NavLink, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { api, can, getToken, setToken, type Me } from "./api";
import { Badge, Spinner } from "./components/ui";
import Login from "./pages/Login";
import Alerts from "./pages/Alerts";
import CasePage from "./pages/Case";
import Approvals from "./pages/Approvals";
import Library from "./pages/Library";
import Autonomous from "./pages/Autonomous";
import Performance from "./pages/Performance";
import Roi from "./pages/Roi";
import Admin from "./pages/Admin";
import Audit from "./pages/Audit";
import Models from "./pages/Models";
import DataImport from "./pages/DataImport";

type Session = { me: Me; refresh: () => Promise<void>; signOut: () => void };
const SessionCtx = createContext<Session | null>(null);
export const useSession = () => {
  const s = useContext(SessionCtx);
  if (!s) throw new Error("no session");
  return s;
};

const Icon = ({ d }: { d: string }) => (
  <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d={d} /></svg>
);

function Shell({ children }: { children: ReactNode }) {
  const { me, signOut } = useSession();
  const loc = useLocation();
  const [menu, setMenu] = useState(false);
  useEffect(() => setMenu(false), [loc.pathname]);
  const role = me.user.role;
  const nav = [
    { to: "/alerts", label: "Alert queue", icon: "M4 6h16M4 12h16M4 18h10", badge: me.counts.open_cases },
    { to: "/rules/approvals", label: "Rule approvals", icon: "M9 12l2 2 4-4M5 4h14v16H5z", badge: me.counts.pending_rules },
    { to: "/rules", label: "Rule library", icon: "M4 5h16v4H4zM4 11h16v4H4zM4 17h10" },
    { to: "/models", label: "Second-opinion model", icon: "M12 3 3 8l9 5 9-5zM3 13l9 5 9-5", badge: me.counts.pending_models },
    { to: "/autonomous", label: "Autonomous actions", icon: "M12 3v4M12 17v4M3 12h4M17 12h4M6 6l2.5 2.5M15.5 15.5 18 18M6 18l2.5-2.5M15.5 8.5 18 6" },
    { to: "/performance", label: "Performance", icon: "M4 19V5M4 19h16M8 15l3-4 3 2 5-6" },
    { to: "/roi", label: "Trial ROI", icon: "M12 2v20M17 6H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6" },
    { to: "/admin", label: "Tenant admin", icon: "M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM19 12a7 7 0 0 0-.1-1.2l2-1.6-2-3.4-2.4 1a7 7 0 0 0-2-1.2L14 3h-4l-.5 2.6a7 7 0 0 0-2 1.2l-2.4-1-2 3.4 2 1.6A7 7 0 0 0 5 12c0 .4 0 .8.1 1.2l-2 1.6 2 3.4 2.4-1c.6.5 1.3.9 2 1.2L10 21h4l.5-2.6c.7-.3 1.4-.7 2-1.2l2.4 1 2-3.4-2-1.6c.1-.4.1-.8.1-1.2z" },
    ...(role === "admin" ? [{ to: "/data-import", label: "Data import", icon: "M12 2v14M6 10l6 6 6-6M3 20h18" }] : []),
    ...(can.audit(role) ? [{ to: "/audit", label: "Audit log", icon: "M6 3h9l3 3v15H6zM9 9h6M9 13h6M9 17h4" }] : []),
  ];
  const sidebar = (
    <nav aria-label="Console" className="flex flex-col gap-1 p-3">
      {nav.map((n) => (
        <NavLink key={n.to} to={n.to} end={n.to === "/rules"}
          className={({ isActive }) => `flex items-center gap-3 rounded-lg px-3 py-2.5 text-[14px] font-medium min-h-[44px] ${isActive ? "bg-navy-2 text-white" : "text-mist hover:bg-navy-2/60 hover:text-white"}`}>
          <Icon d={n.icon} />
          <span className="flex-1">{n.label}</span>
          {n.badge ? <span className="rounded-full bg-gold text-navy text-xs font-bold px-2 py-0.5">{n.badge}</span> : null}
        </NavLink>
      ))}
    </nav>
  );
  return (
    <div className="min-h-full flex flex-col">
      <header className="bg-navy text-white border-b border-navy-line">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 px-4 py-2.5">
          <button className="lg:hidden text-mist min-h-[44px] px-2" aria-label="Menu" aria-expanded={menu} onClick={() => setMenu(!menu)}>
            <Icon d="M4 6h16M4 12h16M4 18h16" />
          </button>
          <div className="flex items-center gap-2.5">
            <svg aria-hidden="true" width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="#5EEAD4" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M12 2.5 4 5.5v6c0 5 3.4 8.6 8 10 4.6-1.4 8-5 8-10v-6z" /><path d="m8.5 12 2.5 2.5 4.5-5" /></svg>
            <span className="font-display font-bold text-lg">TrustGuard AI</span>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-sm text-mist">
            <span className="text-white font-medium">{me.tenant.name}</span>
            {me.tenant.is_demo && <Badge tone="warn">Demo data</Badge>}
            <Badge tone="info">Level {me.tenant.autonomy_level} · {me.tenant.autonomy_name}</Badge>
            <span className="hidden sm:inline">{me.tenant.plan[0].toUpperCase() + me.tenant.plan.slice(1)} plan</span>
          </div>
          <div className="ml-auto flex items-center gap-3 text-sm">
            <span className="text-mist hidden sm:inline">{me.user.name} · <span className="text-white">{me.user.role.replace("_", " ")}</span></span>
            <button className="text-mint hover:text-white font-medium min-h-[40px] px-2" onClick={signOut}>Sign out</button>
          </div>
        </div>
      </header>
      <div className="flex-1 flex flex-wrap">
        <aside className={`${menu ? "block" : "hidden"} lg:block w-full lg:w-60 bg-navy shrink-0`}>{sidebar}</aside>
        <main className="flex-[999_1_560px] min-w-0 p-4 sm:p-6">{children}</main>
      </div>
    </div>
  );
}

function Authed() {
  const [me, setMe] = useState<Me | null>(null);
  const [failed, setFailed] = useState(false);
  const refresh = useCallback(async () => {
    try {
      setMe(await api.get<Me>("/api/me"));
    } catch {
      setFailed(true);
    }
  }, []);
  useEffect(() => {
    refresh();
    const t = setInterval(refresh, 20000);
    return () => clearInterval(t);
  }, [refresh]);
  const signOut = () => {
    setToken(null);
    window.location.href = "/login";
  };
  if (failed) return <Navigate to="/login" replace />;
  if (!me) return <Spinner label="Opening the console" />;
  return (
    <SessionCtx.Provider value={{ me, refresh, signOut }}>
      <Shell>
        <Routes>
          <Route path="/alerts" element={<Alerts />} />
          <Route path="/cases/:id" element={<CasePage />} />
          <Route path="/rules/approvals" element={<Approvals />} />
          <Route path="/rules" element={<Library />} />
          <Route path="/models" element={<Models />} />
          <Route path="/autonomous" element={<Autonomous />} />
          <Route path="/performance" element={<Performance />} />
          <Route path="/roi" element={<Roi />} />
          <Route path="/admin" element={<Admin />} />
          <Route path="/data-import" element={<DataImport />} />
          <Route path="/audit" element={<Audit />} />
          <Route path="*" element={<Navigate to="/alerts" replace />} />
        </Routes>
      </Shell>
    </SessionCtx.Provider>
  );
}

export default function App() {
  const [signedIn, setSignedIn] = useState(!!getToken());
  useEffect(() => {
    const out = () => setSignedIn(false);
    window.addEventListener("tg:signed-out", out);
    return () => window.removeEventListener("tg:signed-out", out);
  }, []);
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/login" element={signedIn ? <Navigate to="/alerts" replace /> : <Login onSignedIn={() => setSignedIn(true)} />} />
        <Route path="/*" element={signedIn ? <Authed /> : <Navigate to="/login" replace />} />
      </Routes>
    </BrowserRouter>
  );
}
