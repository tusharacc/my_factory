// One project (design §19.1): Chat, one tab per enabled extension, and an overview.
import { useCallback, useEffect, useState } from "react";
import { api, FINISHED, type ExtensionInfo, type Project, type TaskSummary } from "../api";
import { ChatPanel } from "../components/ChatPanel";
import { ExtensionPanel } from "../components/ExtensionPanel";
import { useLive } from "../live";
import { Link, navigate } from "../router";
import { STATUS_TEXT, ago, statusTone } from "../stations";

type ProjectDetail = Project & { tasks: TaskSummary[] };

function Overview({ p }: { p: ProjectDetail }) {
  const active = p.tasks.filter((t) => !FINISHED.includes(t.status));
  const recent = p.tasks.filter((t) => FINISHED.includes(t.status)).slice(0, 10);
  return (
    <div className="project-overview">
      <dl className="facts">
        <dt>Path</dt><dd><code>{p.path}</code></dd>
        <dt>Languages</dt><dd>{p.stack.join(", ") || "not detected"}</dd>
        <dt>Default branch</dt><dd><code>{p.default_branch ?? "main"}</code></dd>
        <dt>Delivers to</dt>
        <dd>{p.github ? `merged into ${p.default_branch ?? "main"}, installed, pushed to GitHub ${p.github}` : `merged into the local ${p.default_branch ?? "main"} (no GitHub remote)`}</dd>
        <dt>GitHub issues</dt><dd>{p.watched ? "watched: labelled issues become tasks" : "not watched"}</dd>
      </dl>
      <h3>Tasks</h3>
      {active.length + recent.length === 0 ? (
        <p className="muted">No tasks yet.</p>
      ) : (
        <ul className="project-task-list">
          {[...active, ...recent].map((t) => (
            <li key={t.id} className={`tone-${statusTone(t.status)}`}>
              <Link to={`/tasks/${t.id}`}>
                <span className="dot" aria-hidden="true" />
                <span className="project-task-title">{t.title}</span>
                <span className="muted">{STATUS_TEXT[t.status]}, {ago(t.updated_at)}</span>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function ProjectPage({ id, query }: { id: string; query: URLSearchParams }) {
  const [p, setP] = useState<ProjectDetail | null>(null);
  const [exts, setExts] = useState<ExtensionInfo[]>([]);
  const [error, setError] = useState("");

  const load = useCallback(() => {
    api.get<ProjectDetail>(`/projects/${id}`).then(setP).catch((e: Error) => setError(e.message));
    api.get<ExtensionInfo[]>("/extensions").then((x) => setExts(x.filter((e) => e.enabled))).catch(() => setExts([]));
  }, [id]);
  useEffect(load, [load]);
  useLive(load, (e) => e.type.startsWith("task.") && e.payload !== null);

  const tabs = [
    { id: "chat", label: "Chat" },
    ...exts.map((e) => ({ id: `ext-${e.name}`, label: e.title })),
    { id: "overview", label: "Overview" },
  ];
  const tab = tabs.some((t) => t.id === query.get("tab")) ? query.get("tab")! : "chat";

  if (error) return <div className="page"><p className="form-error" role="alert">{error}</p></div>;
  if (!p) return <div className="page"><p className="muted">Loading…</p></div>;
  return (
    <div className={`page project-page tab-${tab}`}>
      <header className="page-head project-head">
        <p className="crumbs"><Link to="/projects">Projects</Link> /</p>
        <h1>{p.name}</h1>
        <span className="project-head-links">
          <Link className="button is-small" to={`/requirements/${p.id}`}>Requirements</Link>
        </span>
      </header>
      <div className="tabs" role="tablist" aria-label={`${p.name} sections`}>
        {tabs.map((t) => (
          <button key={t.id} role="tab" id={`tab-${t.id}`} aria-selected={tab === t.id}
            aria-controls={`panel-${t.id}`} className={tab === t.id ? "is-active" : ""}
            onClick={() => navigate(`/projects/${p.id}?tab=${t.id}`)}>
            {t.label}
          </button>
        ))}
      </div>
      <div className="tab-panel" role="tabpanel" id={`panel-${tab}`} aria-labelledby={`tab-${tab}`}>
        {tab === "chat" && <ChatPanel project={p.id} github={p.github} branch={p.default_branch ?? "main"} selected={query.get("chat")} />}
        {tab === "overview" && <Overview p={p} />}
        {tab.startsWith("ext-") && <ExtensionPanel name={tab.slice(4)} project={p.id} />}
      </div>
    </div>
  );
}
