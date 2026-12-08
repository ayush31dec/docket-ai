import { useQuery } from "@tanstack/react-query";
import { NavLink, Outlet } from "react-router";
import { api } from "../api";
import { useIdentity } from "../identity";

const REPO = "https://github.com/ayush31dec/docket-ai";
const WAITING = ["awaiting_approval", "needs_review"];

const GithubIcon = () => (
  <svg viewBox="0 0 16 16" aria-hidden>
    <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38v-1.33c-2.23.48-2.7-1.07-2.7-1.07-.36-.92-.89-1.17-.89-1.17-.73-.5.06-.49.06-.49.8.06 1.23.83 1.23.83.72 1.22 1.88.87 2.33.66.07-.52.28-.87.5-1.07-1.78-.2-3.65-.89-3.65-3.95 0-.87.31-1.59.83-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82a7.6 7.6 0 0 1 4 0c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.28.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48v2.2c0 .21.15.46.55.38A8 8 0 0 0 16 8c0-4.42-3.58-8-8-8z" />
  </svg>
);
const BookIcon = () => (
  <svg viewBox="0 0 16 16" aria-hidden>
    <path d="M2 2.5A1.5 1.5 0 0 1 3.5 1H13v11.5H4a1 1 0 0 0 0 2h9V15H4a2.5 2.5 0 0 1-2-2.5zM4 11h8V2H3.5a.5.5 0 0 0-.5.5V11.1A2.5 2.5 0 0 1 4 11z" />
  </svg>
);

export function Layout() {
  const { username, role, setUsername, setRole } = useIdentity();
  const waiting = useQuery({
    queryKey: ["packs", WAITING],
    queryFn: () => api.packs(WAITING),
    refetchInterval: 10_000,
    select: (p) => p.length,
  }).data;

  return (
    <div className="shell">
      <aside>
        <div className="brand">&#9670; Docket AI</div>
        <nav>
          <NavLink to="/" end>Upload</NavLink>
          <NavLink to="/batches">Batches</NavLink>
          <NavLink to="/review">Review {!!waiting && <span className="badge">{waiting}</span>}</NavLink>
          <NavLink to="/export">Export</NavLink>
        </nav>
        <div className="grow" />
        <label className="lbl">Your name</label>
        <input value={username} onChange={(e) => setUsername(e.target.value)} placeholder="e.g. Ayush" />
        <label className="lbl">Acting as</label>
        <select value={role} onChange={(e) => setRole(e.target.value as typeof role)}>
          <option value="finance_manager">Finance manager</option>
          <option value="ap_executive">AP executive</option>
        </select>
        <div className="icons">
          <a href={REPO} target="_blank" rel="noreferrer" title="GitHub repo"><GithubIcon /> GitHub</a>
          <a href={`${REPO}#readme`} target="_blank" rel="noreferrer" title="README"><BookIcon /> README</a>
        </div>
      </aside>
      <main>
        <Outlet />
      </main>
    </div>
  );
}
