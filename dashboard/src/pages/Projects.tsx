import { useCallback, useEffect, useState, type FormEvent } from "react";
import { api, FINISHED, type ExtensionInfo, type ImageStatus, type Project, type TaskSummary, type WatcherStatus } from "../api";
import { useLive } from "../live";
import { Link } from "../router";
import { AnalyzeForm } from "../components/AnalyzeForm";
import { ProjectIssues } from "../components/ProjectIssues";
import { STATUS_TEXT, ago, statusTone } from "../stations";

function ImageState({ id }: { id: string }) {
  const [img, setImg] = useState<ImageStatus | null>(null);
  useEffect(() => {
    api.get<ImageStatus>(`/projects/${id}/image`).then(setImg).catch(() => setImg(null));
  }, [id]);
  if (!img) return <span className="muted">Checking image…</span>;
  if (img.mode !== "container") return <span className="muted">Runs on the host</span>;
  if (img.error) return <span className="image-state is-fault" title={img.error}>Docker unavailable</span>;
  return img.built ? (
    <span className="image-state is-ok" title={img.tag ?? ""}>Image ready</span>
  ) : (
    <span className="image-state" title={img.tag ?? ""}>Image builds on the next task</span>
  );
}

function WatchIssues({ p, label, reload }: { p: Project; label: string; reload: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const toggle = async () => {
    setBusy(true);
    setError("");
    try {
      await api.post(`/projects/${p.id}/watch`, { on: !p.watched });
      reload();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="watch">
      <label>
        <input type="checkbox" checked={p.watched} disabled={busy} onChange={toggle} />
        Turn GitHub issues labelled <code>{label}</code> into tasks
      </label>
      {p.watched && (
        <p className="muted">The factory replies in those issues as you: questions, requirements to approve, the pull request.</p>
      )}
      {error && <p className="form-error" role="alert">{error}</p>}
    </div>
  );
}

function ProjectRow({ p, tasks, reload, label, exts }: {
  p: Project; tasks: TaskSummary[]; reload: () => void; label: string; exts: ExtensionInfo[];
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [analyzing, setAnalyzing] = useState(false);
  const active = tasks.filter((t) => !FINISHED.includes(t.status));
  const recent = tasks.filter((t) => FINISHED.includes(t.status)).slice(0, 4);

  const act = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError("");
    try {
      await fn();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <li className="project">
      <div className="project-main">
        <h2 className="project-name"><Link to={`/projects/${p.id}`}>{p.name}</Link></h2>
        <code className="project-path">{p.path}</code>
        <p className="project-facts">
          {p.stack.length > 0 && <span>{p.stack.join(", ")}</span>}
          <span>{p.github ? `GitHub ${p.github}` : p.remote ? `Remote ${p.remote}` : "Local only: delivers to a branch"}</span>
          <ImageState id={p.id} />
        </p>
        {p.github && <WatchIssues p={p} label={label} reload={reload} />}
        {p.github && <ProjectIssues project={p.id} label={label} onStarted={reload} />}
      </div>
      <div className="project-tasks">
        {active.length === 0 && recent.length === 0 && <p className="muted">No tasks yet.</p>}
        <ul>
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
      </div>
      <div className="project-actions">
        <Link className="button is-primary" to={`/projects/${p.id}?tab=chat`}>Ask about the code</Link>
        {exts.map((e) => (
          <Link key={e.name} className="button" to={`/projects/${p.id}?tab=ext-${e.name}`} title={e.description}>
            {e.title}
          </Link>
        ))}
        <Link className="button" to={`/requirements/${p.id}`}>Requirements</Link>
        {analyzing ? (
          <AnalyzeForm project={p.id} label="Start analysis" onCancel={() => setAnalyzing(false)} />
        ) : (
          <button className="button" onClick={() => setAnalyzing(true)}
            title="Reverse-engineer use cases and diagrams from the code, compare them with the docs, and list the gaps; you approve the result">
            Document requirements…
          </button>
        )}
        {confirming ? (
          <span className="confirm" role="alertdialog" aria-label={`Remove ${p.name}`}>
            {active.length > 0 ? (
              <>
                {p.name} has {active.length} task{active.length > 1 ? "s" : ""} in progress: cancel{" "}
                {active.length > 1 ? "them" : "it"} first.
              </>
            ) : tasks.length > 0 ? (
              <>
                Remove {p.name} and its history ({tasks.length} task{tasks.length > 1 ? "s" : ""},
                conversations, logs)? Its repository, branches and pull requests are not touched.
              </>
            ) : (
              <>Stop tracking {p.name}? Its repository is not touched.</>
            )}
            <button className="button is-fault" disabled={busy || active.length > 0}
              onClick={() => act(async () => {
                await api.del(`/projects/${p.id}${tasks.length > 0 ? "?purge=true" : ""}`);
                reload();
              })}>
              {busy ? "Removing…" : "Remove"}
            </button>
            <button className="button is-quiet" onClick={() => setConfirming(false)}>Keep</button>
          </span>
        ) : (
          <button className="button is-quiet" onClick={() => setConfirming(true)}>Remove…</button>
        )}
      </div>
      {error && <p className="form-error" role="alert">{error}</p>}
    </li>
  );
}

function WatcherLine({ w }: { w: WatcherStatus }) {
  if (!w.running) {
    return <p className="watcher-line is-fault">GitHub issues aren't checked: the server was started with --no-watch.</p>;
  }
  const every = Math.round(w.poll_seconds / 60);
  return (
    <p className={`watcher-line${w.last_error ? " is-fault" : ""}`}>
      Checks GitHub issues every {every} min{w.last_poll ? `, last ${ago(w.last_poll)}` : ", first check under way"}.
      {w.last_error && <> Last problem: {w.last_error}</>}
    </p>
  );
}

export function Projects() {
  const [projects, setProjects] = useState<Project[] | null>(null);
  const [tasks, setTasks] = useState<TaskSummary[]>([]);
  const [path, setPath] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [watcher, setWatcher] = useState<WatcherStatus | null>(null);
  const [exts, setExts] = useState<ExtensionInfo[]>([]);

  const load = useCallback(() => {
    Promise.all([
      api.get<Project[]>("/projects"),
      api.get<TaskSummary[]>("/tasks?limit=200"),
      api.get<WatcherStatus>("/watcher"),
    ])
      .then(([p, t, w]) => {
        setProjects(p);
        setTasks(t);
        setWatcher(w);
      })
      .catch((e: Error) => setError(e.message));
  }, []);
  useEffect(load, [load]);
  useEffect(() => {
    api.get<ExtensionInfo[]>("/extensions").then((x) => setExts(x.filter((e) => e.enabled))).catch(() => {});
  }, []);
  useLive(load, (e) => e.type.startsWith("task."));

  const add = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await api.post("/projects", { path: path.trim() });
      setPath("");
      load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="page projects">
      <header className="page-head">
        <h1>Projects</h1>
        {watcher && projects?.some((p) => p.watched) && <WatcherLine w={watcher} />}
      </header>
      <form className="add-project" onSubmit={add}>
        <label htmlFor="project-path" className="field-label">Add a repository by its path on this machine</label>
        <div className="inline">
          <input id="project-path" value={path} onChange={(e) => setPath(e.target.value)}
            placeholder="~/code/my-app" spellCheck={false} autoComplete="off" />
          <button className="button is-primary" disabled={busy || !path.trim()}>Add project</button>
        </div>
        {error && <p className="form-error" role="alert">{error}</p>}
      </form>
      {projects && projects.length === 0 && (
        <p className="empty">No projects yet. Add a git repository above; the factory never changes your checkout.</p>
      )}
      <ul className="project-list">
        {projects?.map((p) => (
          <ProjectRow key={p.id} p={p} tasks={tasks.filter((t) => t.project_id === p.id)} reload={load}
            label={watcher?.label ?? "factory"} exts={exts} />
        ))}
      </ul>
    </div>
  );
}
