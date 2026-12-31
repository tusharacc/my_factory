import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  api,
  PAUSED,
  qs,
  type Extension,
  type Project,
  type ReqDiff,
  type ReqSnapshot,
  type TaskDetail,
  type UseCase,
} from "../api";
import { useLive } from "../live";
import { Link, navigate } from "../router";
import type { CanvasHandle, Tint } from "../components/Canvas";
import { Gaps, useAnalysis } from "../components/Gaps";
import { AnalyzeForm } from "../components/AnalyzeForm";
import { CorrectionForm } from "../components/CorrectionForm";

const Canvas = lazy(() => import("../components/Canvas"));

const TINT_TEXT: Record<Tint, string> = { added: "New", changed: "Changed", retired: "Retired" };

function ProjectPicker() {
  const [projects, setProjects] = useState<Project[] | null>(null);
  useEffect(() => {
    api.get<Project[]>("/projects").then(setProjects).catch(() => setProjects([]));
  }, []);
  return (
    <div className="page">
      <header className="page-head"><h1>Requirements</h1></header>
      {projects?.length === 0 && <p className="empty">Add a project first, on <Link to="/projects">Projects</Link>.</p>}
      <ul className="picker">
        {projects?.map((p) => (
          <li key={p.id}><Link to={`/requirements/${p.id}`} className="button">{p.name}</Link></li>
        ))}
      </ul>
    </div>
  );
}

function Flow({ title, steps }: { title: string; steps: string[] }) {
  if (steps.length === 0) return null;
  return (
    <>
      <h3>{title}</h3>
      <ul>{steps.map((s, i) => <li key={i}>{s}</li>)}</ul>
    </>
  );
}

function Branches({ title, items }: { title: string; items: Extension[] }) {
  if (items.length === 0) return null;
  return (
    <>
      <h3>{title}</h3>
      {items.map((x, i) => (
        <div key={i} className="branch-flow">
          <p><span className="step-ref">{x.at}</span> {x.condition}</p>
          <ol>{x.steps.map((s, j) => <li key={j}>{s}</li>)}</ol>
        </div>
      ))}
    </>
  );
}

function UseCaseDetail({ uc, actorName, changed, tint, hasSequence, onSequence, onCorrect }: {
  uc: UseCase;
  actorName: (id: string) => string;
  changed: string[];
  tint: Tint | undefined;
  hasSequence: boolean;
  onSequence: () => void;
  onCorrect: (() => void) | null;
}) {
  const mark = (field: string) => (changed.includes(field) ? "is-changed" : "");
  return (
    <article className={`uc-detail ${uc.status === "retired" ? "is-retired" : ""}`}>
      <header>
        <p className="uc-id"><code>{uc.id}</code>{tint && <span className={`tint tint-${tint}`}>{TINT_TEXT[tint]}</span>}</p>
        <h2 className={mark("title")}>{uc.title}</h2>
        {uc.goal && <p className={`uc-goal ${mark("goal")}`}>{uc.goal}</p>}
        <p className={`uc-actors ${mark("primary_actor")} ${mark("secondary_actors")}`}>
          {actorName(uc.primary_actor)}
          {uc.secondary_actors.length > 0 && <span className="muted"> with {uc.secondary_actors.map(actorName).join(", ")}</span>}
        </p>
        <div className="uc-actions">
          {hasSequence && <button type="button" className="button is-small" onClick={onSequence}>Show sequence diagram</button>}
          {onCorrect && <button type="button" className="button is-small" onClick={onCorrect}>Request a correction…</button>}
        </div>
      </header>
      {changed.length > 0 && <p className="changed-note">Changed in this version: {changed.join(", ").replaceAll("_", " ")}</p>}
      <div className={mark("preconditions")}><Flow title="Preconditions" steps={uc.preconditions} /></div>
      {uc.trigger && <div className={mark("trigger")}><h3>Trigger</h3><p>{uc.trigger}</p></div>}
      <div className={mark("main_flow")}>
        <h3>Main flow</h3>
        <ol>{uc.main_flow.map((s, i) => <li key={i}>{s}</li>)}</ol>
      </div>
      <div className={mark("extensions")}><Branches title="Extensions" items={uc.extensions} /></div>
      <div className={mark("errors")}><Branches title="Errors" items={uc.errors} /></div>
      <div className={mark("postconditions")}>
        <Flow title="Afterwards, on success" steps={uc.postconditions.success} />
        <Flow title="Afterwards, on failure" steps={uc.postconditions.failure} />
      </div>
      {uc.acceptance_criteria.length > 0 && (
        <div className={mark("acceptance_criteria")}>
          <h3>Acceptance criteria</h3>
          <dl className="criteria">
            {uc.acceptance_criteria.map((c) => (
              <div key={c.id}><dt><code>{c.id}</code></dt><dd>{c.text}</dd></div>
            ))}
          </dl>
        </div>
      )}
      <div className={mark("nfr")}><Flow title="Quality requirements" steps={uc.nfr} /></div>
      {uc.relations.length > 0 && (
        <div className={mark("relations")}>
          <h3>Related</h3>
          <ul>{uc.relations.map((r, i) => <li key={i}>{r.type} <code>{r.target}</code></li>)}</ul>
        </div>
      )}
      {uc.history.length > 0 && (
        <details className="history">
          <summary>History</summary>
          <ul>
            {[...uc.history].reverse().map((h, i) => (
              <li key={i}>v{h.version}{h.task && <code> {h.task}</code>}: {h.change}</li>
            ))}
          </ul>
        </details>
      )}
    </article>
  );
}

function ApprovalBar({ task, reload }: { task: TaskDetail; reload: () => void }) {
  const [comment, setComment] = useState("");
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const act = async (path: string, body: unknown = {}) => {
    setBusy(true);
    setError("");
    try {
      await api.post(path, body);
      reload();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="approval-bar" role="region" aria-label="Approval">
      <p>
        <Link to={`/tasks/${task.id}`}>{task.title}</Link> is waiting for your approval of these requirements.
      </p>
      <div className="approval-buttons">
        <button className="button is-attend" disabled={busy} onClick={() => act(`/tasks/${task.id}/approve`)}>Approve and continue</button>
        <button className="button" disabled={busy} onClick={() => setOpen(!open)} aria-expanded={open}>Request changes…</button>
      </div>
      {open && (
        <form className="revise-inline" onSubmit={(e) => { e.preventDefault(); act(`/tasks/${task.id}/request-changes`, { comment }); }}>
          <label htmlFor="req-comment" className="sr-only">What should change</label>
          <input id="req-comment" value={comment} onChange={(e) => setComment(e.target.value)} placeholder="What should the requirements say instead?" />
          <button className="button" disabled={busy || !comment.trim()}>Send</button>
        </form>
      )}
      {error && <p className="form-error" role="alert">{error}</p>}
    </div>
  );
}

export function RequirementsPage({ project, query }: { project: string | null; query: URLSearchParams }) {
  const taskId = query.get("task");
  const at = query.get("at");
  const [snap, setSnap] = useState<ReqSnapshot | null>(null);
  const [task, setTask] = useState<TaskDetail | null>(null);
  const [diff, setDiff] = useState<ReqDiff | null>(null);
  const [error, setError] = useState("");
  const [highlight, setHighlight] = useState(true);
  const [selected, setSelected] = useState<string | null>(query.get("uc"));
  const [diagram, setDiagram] = useState("use-case.excalidraw");
  const [scene, setScene] = useState<object | null>(null);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState("");
  // "all" for the whole set of use cases, else a use case id
  const [correcting, setCorrecting] = useState<string | null>(null);
  const canvas = useRef<CanvasHandle | null>(null);
  const analysis = useAnalysis(taskId, task?.updated_at);

  const load = useCallback(() => {
    if (!project) return;
    setError("");
    api.get<ReqSnapshot>(`/projects/${project}/requirements${qs({ task: taskId, at })}`)
      .then(setSnap)
      .catch((e: Error) => setError(e.message));
    if (taskId) api.get<TaskDetail>(`/tasks/${taskId}`).then(setTask).catch(() => setTask(null));
    else setTask(null);
  }, [project, taskId, at]);
  useEffect(load, [load]);
  useLive(load, (e) => !!taskId && e.task_id === taskId && e.type.startsWith("task."), [taskId]);

  // what this revision changed: the task's edits, or this version against the one before it
  useEffect(() => {
    setDiff(null);
    if (!project || !snap?.exists) return;
    let url: string | null = null;
    if (taskId) url = `/projects/${project}/requirements/diff${qs({ task: taskId })}`;
    else if (snap.versions.length > 0) {
      const idx = at ? snap.versions.findIndex((v) => v.sha === at) : 0;
      const cur = snap.versions[Math.max(0, idx)];
      const prev = snap.versions[Math.max(0, idx) + 1];
      url = `/projects/${project}/requirements/diff${qs({ from_: prev?.sha ?? `${cur.sha}~1`, to: cur.sha })}`;
    }
    if (url) api.get<ReqDiff>(url).then(setDiff).catch(() => setDiff(null));
  }, [project, taskId, at, snap]);

  useEffect(() => {
    setScene(null);
    setDirty(false);
    setSaved("");
    if (!project || !snap?.diagrams.includes(diagram)) return;
    api.get<object>(`/projects/${project}/requirements/diagrams/${diagram}${qs({ task: taskId, at })}`)
      .then(setScene)
      .catch((e: Error) => setError(e.message));
  }, [project, taskId, at, diagram, snap]);

  const tints = useMemo(() => {
    const t: Record<string, Tint> = {};
    if (!diff) return t;
    diff.added.forEach((id) => (t[id] = "added"));
    Object.keys(diff.changed).forEach((id) => (t[id] = "changed"));
    diff.retired.forEach((id) => (t[id] = "retired"));
    return t;
  }, [diff]);

  if (!project) return <ProjectPicker />;

  const req = snap?.requirements;
  const ucs = req?.use_cases ?? [];
  // open on what changed, unless the user picked one
  const current = ucs.find((u) => u.id === selected) ?? ucs.find((u) => tints[u.id]) ?? ucs[0];
  const actorName = (id: string) => req?.actors.find((a) => a.id === id)?.name ?? id;
  const latest = !at || at === snap?.versions[0]?.sha;
  const taskPaused = !!task && PAUSED.includes(task.status);
  const editable = taskId ? taskPaused : latest;
  const readOnlyWhy = taskId
    ? taskPaused ? "" : "Layout edits are saved while the task waits for you."
    : latest ? "" : "This is an older version. Pick the latest to edit the layout.";
  const seqName = (id: string) => `seq-${id}.excalidraw`;
  // corrections are about the project's requirements as they are now
  const canCorrect = !taskId && latest && !!snap?.exists;
  const correctingUc = correcting && correcting !== "all" ? ucs.find((u) => u.id === correcting) ?? null : null;

  const switchDiagram = (name: string) => {
    if (dirty && !window.confirm("Discard your unsaved layout changes?")) return;
    setDiagram(name);
  };
  const save = async () => {
    if (!canvas.current) return;
    setSaving(true);
    setSaved("");
    try {
      const r = await api.put<{ saved: boolean; where: string; commit?: string; kind?: string; notes?: string[] }>(
        `/projects/${project}/requirements/diagrams/${diagram}${qs({ task: taskId })}`,
        canvas.current.sceneForSave(),
      );
      setDirty(false);
      setSaved(!r.saved ? "No layout changes to save."
        : taskId ? "Saved to the task branch."
        : [`Saved and merged: ${r.where}`, ...(r.notes ?? [])].join(" "));
    } catch (e) {
      setSaved("");
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const diagramLabel = (name: string) => (name === "use-case.excalidraw" ? "Use cases" : `${name.slice(4, -11)} sequence`);
  const seqUc = diagram.startsWith("seq-") ? diagram.slice(4, -11) : null;

  return (
    <div className="req-page">
      <header className="req-head">
        <div className="req-title">
          <h1>{req?.system.name ?? "Requirements"}</h1>
          {snap?.exists && <span className="req-version">v{snap.version}</span>}
        </div>
        <div className="req-source">
          {taskId ? (
            <p>
              Proposed by <Link to={`/tasks/${taskId}`}><code>{taskId}</code></Link>{" "}
              <Link to={`/requirements/${project}`} className="muted">Show the main branch instead</Link>
            </p>
          ) : (
            snap && snap.versions.length > 0 && (
              <label>
                <span className="field-label">Version</span>
                <select value={at ?? snap.versions[0].sha} onChange={(e) => {
                  const v = e.target.value;
                  navigate(`/requirements/${project}${qs({ at: v === snap.versions[0].sha ? null : v })}`);
                }}>
                  {snap.versions.map((v) => (
                    <option key={v.sha} value={v.sha}>
                      v{v.version}, {new Date(v.date).toLocaleDateString()}: {v.subject.slice(0, 60)}
                    </option>
                  ))}
                </select>
              </label>
            )
          )}
          {canCorrect && (
            <button type="button" className="button is-small" onClick={() => setCorrecting("all")}>Request a correction…</button>
          )}
          {diff && !diff.summary.startsWith("no change") && (
            <label className="toggle">
              <input type="checkbox" checked={highlight} disabled={dirty} onChange={(e) => setHighlight(e.target.checked)} />
              Highlight what changed
            </label>
          )}
        </div>
      </header>

      {task?.status === "awaiting_approval" && <ApprovalBar task={task} reload={load} />}
      {correcting && project && (
        <CorrectionForm
          key={correcting}
          project={project}
          useCase={correctingUc && { id: correctingUc.id, title: correctingUc.title }}
          onClose={() => setCorrecting(null)}
        />
      )}
      {error && <p className="form-error req-error" role="alert">{error}</p>}

      {snap && !snap.exists && (
        <div className="req-empty">
          <p>
            {taskId ? "This task hasn't written requirements yet."
              : `No requirements in ${snap.path} on the ${snap.ref ?? "main"} branch yet.`}
          </p>
          {!taskId && snap.pending.length > 0 && (
            <div className="req-pending">
              <p>
                {snap.pending.length === 1 ? "A task has" : "Tasks have"} written requirements that
                aren't on {snap.ref ?? "main"} yet. Merge {snap.pending.length === 1 ? "its" : "the"} pull
                request to make them the project's requirements, or view them now:
              </p>
              <ul>
                {snap.pending.map((t) => (
                  <li key={t.id}>
                    <Link to={`/requirements/${project}?task=${t.id}`}>{t.title}</Link>{" "}
                    <code>{t.id}</code>
                    <> · {t.status.replace(/_/g, " ")}</>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {!taskId && snap.pending.length === 0 && (
            <AnalyzeForm project={project} label="Document requirements from the code" />
          )}
        </div>
      )}

      {snap?.exists && req && (
        <div className="req-body">
          <nav className="uc-list" aria-label="Use cases">
            <h2 className="pane-heading">Use cases</h2>
            <ul>
              {ucs.map((u) => {
                const tint = highlight ? tints[u.id] : undefined;
                return (
                  <li key={u.id}>
                    <button type="button" onClick={() => setSelected(u.id)} aria-current={current?.id === u.id}
                      className={`uc-item ${current?.id === u.id ? "is-selected" : ""} ${u.status === "retired" ? "is-retired" : ""} ${tint ? `tint-edge-${tint}` : ""}`}>
                      <code>{u.id}</code>
                      <span className="uc-item-title">{u.title}</span>
                      {tint && <span className={`tint tint-${tint}`}>{TINT_TEXT[tint]}</span>}
                    </button>
                  </li>
                );
              })}
            </ul>
            {diff && highlight && !diff.summary.startsWith("no change") && <p className="diff-summary">{diff.summary}</p>}
            {analysis && (
              <section className="req-gaps" aria-labelledby="gaps-h">
                <h2 id="gaps-h" className="pane-heading">Documentation gaps{analysis.gaps?.length ? ` (${analysis.gaps.length})` : ""}</h2>
                <Gaps report={analysis} compact onUseCase={setSelected} />
              </section>
            )}
          </nav>

          <section className="canvas-pane" aria-label="Diagram">
            <div className="canvas-bar">
              <div className="diagram-tabs" role="tablist" aria-label="Diagrams">
                {[...snap.diagrams].sort((a, b) => (a === "use-case.excalidraw" ? -1 : b === "use-case.excalidraw" ? 1 : a.localeCompare(b))).map((d) => (
                  <button key={d} role="tab" type="button" aria-selected={diagram === d} className={diagram === d ? "is-active" : ""} onClick={() => switchDiagram(d)}>
                    {diagramLabel(d)}
                  </button>
                ))}
              </div>
              <div className="canvas-save">
                {readOnlyWhy && <span className="muted">{readOnlyWhy}</span>}
                {saved && <span className="saved" role="status">{saved}</span>}
                {editable && (
                  <button className="button is-primary" disabled={!dirty || saving} onClick={save}
                    title={taskId ? "Commits the layout to the task branch" : "Commits the layout and merges it into the default branch (pushed to GitHub when there is a remote)"}>
                    {saving ? "Saving…" : "Save layout"}
                  </button>
                )}
              </div>
            </div>
            {seqUc && highlight && tints[seqUc] && (
              <p className={`seq-note tint-edge-${tints[seqUc]}`}>{seqUc} is {TINT_TEXT[tints[seqUc]].toLowerCase()} in this version.</p>
            )}
            <div className="canvas">
              {scene ? (
                <Suspense fallback={<p className="empty">Loading the editor…</p>}>
                  <Canvas
                    key={`${diagram}:${taskId}:${at}:${highlight}`}
                    scene={scene}
                    tints={highlight ? tints : {}}
                    readOnly={!editable}
                    onDirty={setDirty}
                    onSelectUseCase={setSelected}
                    handleRef={canvas}
                  />
                </Suspense>
              ) : (
                <p className="empty">{snap.diagrams.includes(diagram) ? "Loading…" : "This diagram isn't generated yet."}</p>
              )}
            </div>
          </section>

          <aside className="uc-pane" aria-label="Use case">
            {current && (
              <UseCaseDetail
                uc={current}
                actorName={actorName}
                changed={highlight ? diff?.changed[current.id] ?? [] : []}
                tint={highlight ? tints[current.id] : undefined}
                hasSequence={snap.diagrams.includes(seqName(current.id)) && diagram !== seqName(current.id)}
                onSequence={() => switchDiagram(seqName(current.id))}
                onCorrect={canCorrect ? () => setCorrecting(current.id) : null}
              />
            )}
          </aside>
        </div>
      )}
    </div>
  );
}
