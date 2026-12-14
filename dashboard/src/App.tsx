import { useCallback, useEffect, useState } from "react";
import { api, type Stats } from "./api";
import { useConnected, useLive } from "./live";
import { Link, useLocation } from "./router";
import { Floor } from "./pages/Floor";
import { Projects } from "./pages/Projects";
import { TaskPage } from "./pages/Task";
import { RequirementsPage } from "./pages/Requirements";
import { StatsPage } from "./pages/Stats";
import { ProjectPage } from "./pages/Project";

function Rail({ path }: { path: string }) {
  const connected = useConnected();
  const [stats, setStats] = useState<Stats | null>(null);
  const load = useCallback(() => {
    api.get<Stats>("/stats").then(setStats).catch(() => {});
  }, []);
  useEffect(load, [load]);
  useLive(load, (e) => e.type.startsWith("stage.") || e.type.startsWith("task."));

  const waiting = (stats?.tasks.needs_input ?? 0) + (stats?.tasks.awaiting_approval ?? 0);
  const nav = [
    { to: "/", label: "Floor", active: path === "/" || path.startsWith("/tasks") },
    { to: "/projects", label: "Projects", active: path.startsWith("/projects") },
    { to: "/requirements", label: "Requirements", active: path.startsWith("/requirements") },
    { to: "/stats", label: "Stats", active: path.startsWith("/stats") },
  ];
  return (
    <aside className="rail">
      <Link to="/" className="wordmark">
        <span className="wordmark-mark" aria-hidden="true" />
        My Factory
      </Link>
      <nav aria-label="Main">
        <ul className="nav">
          {nav.map((n) => (
            <li key={n.to}>
              <Link to={n.to} className={n.active ? "is-active" : ""} aria-current={n.active ? "page" : undefined}>
                {n.label}
                {n.to === "/" && waiting > 0 && (
                  <span className="nav-badge" title={`${waiting} waiting for you`}>{waiting}</span>
                )}
              </Link>
            </li>
          ))}
        </ul>
      </nav>
      <section className="meters" aria-label="Agent calls today">
        <h2 className="rail-heading">Calls today</h2>
        {stats?.backends.map((b) => {
          const ratio = b.cap > 0 ? Math.min(1, b.used / b.cap) : 0;
          return (
            <div key={b.name} className="meter">
              <div className="meter-row">
                <span>{b.name}</span>
                <span className="meter-count">
                  {b.used}
                  <span className="meter-cap">/{b.cap}</span>
                </span>
              </div>
              <div className={`meter-bar ${ratio >= 1 ? "is-full" : ratio >= 0.8 ? "is-near" : ""}`}>
                <span style={{ width: `${ratio * 100}%` }} />
              </div>
            </div>
          );
        })}
      </section>
      <p className={`link-state ${connected ? "is-live" : ""}`} role="status">
        {connected ? "Live" : "Reconnecting…"}
        {stats && <span className="link-runtime">{stats.runtime === "container" ? "Containers" : "Host mode"}</span>}
      </p>
    </aside>
  );
}

export function App() {
  const { path, query } = useLocation();
  let page;
  const task = path.match(/^\/tasks\/([^/]+)/);
  const req = path.match(/^\/requirements(?:\/([^/]+))?/);
  const proj = path.match(/^\/projects\/([^/]+)/);
  if (task) page = <TaskPage id={decodeURIComponent(task[1])} />;
  else if (proj) page = <ProjectPage id={decodeURIComponent(proj[1])} query={query} />;
  else if (path.startsWith("/projects")) page = <Projects />;
  else if (path.startsWith("/stats")) page = <StatsPage />;
  else if (req) page = <RequirementsPage project={req[1] ? decodeURIComponent(req[1]) : null} query={query} />;
  else page = <Floor />;
  return (
    <div className={`shell ${req ? "is-wide" : ""}`}>
      <Rail path={path} />
      <main className="main" id="main">{page}</main>
    </div>
  );
}
