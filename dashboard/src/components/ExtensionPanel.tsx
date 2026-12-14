// A generic tab for an extension (design §19.3): its actions, its runs, and the selected run's
// page in a sandboxed frame. Nothing here knows which extension it shows.
import { useCallback, useEffect, useState } from "react";
import { api, type ExtAction, type ExtRun, type ExtView } from "../api";
import { useEventStream, useLive } from "../live";
import { ago } from "../stations";

// The frame can run the page's scripts but gets an opaque origin: no cookies, no API, no
// access to this page (ADR-19). The server adds the same sandbox as a CSP header.
const SANDBOX = "allow-scripts allow-downloads allow-popups allow-modals";

function ActionRow({ a, busy, run }: { a: ExtAction; busy: boolean; run: (opts: Record<string, string>) => void }) {
  const [opts, setOpts] = useState<Record<string, string>>(() =>
    Object.fromEntries(Object.entries(a.options).map(([k, v]) => [k, v[0]])));
  return (
    <div className="ext-action">
      <div className="inline">
        <button className="button" disabled={busy} onClick={() => run(opts)}>{a.label}</button>
        {Object.entries(a.options).map(([name, values]) => (
          <label key={name} className="ext-option">
            <span className="muted">{name}</span>
            <select value={opts[name]} disabled={busy}
              onChange={(e) => setOpts({ ...opts, [name]: e.target.value })}>
              {values.map((v) => <option key={v} value={v}>{v}</option>)}
            </select>
          </label>
        ))}
      </div>
      {a.hint && <p className="muted">{a.hint}</p>}
    </div>
  );
}

function RunView({ run }: { run: ExtRun }) {
  if (run.status !== "ok" || !run.url) {
    return (
      <div className="ext-failed" role="alert">
        <h3>{run.title} failed</h3>
        <p className="brief-text">{run.message}</p>
        {run.log_url && <a className="button is-small" href={run.log_url} target="_blank" rel="noopener noreferrer">Open the log</a>}
      </div>
    );
  }
  return (
    <div className="ext-view">
      <p className="ext-view-bar">
        <span className="brief-text ext-summary" title={run.message}>{run.message}</span>
        <a className="button is-small" href={run.url} target="_blank" rel="noopener noreferrer">Open in a new tab</a>
        {run.log_url && <a className="button is-small is-quiet" href={run.log_url} target="_blank" rel="noopener noreferrer">Log</a>}
      </p>
      <iframe key={run.url} title={run.title} src={run.url} sandbox={SANDBOX} referrerPolicy="no-referrer" />
    </div>
  );
}

export function ExtensionPanel({ name, project }: { name: string; project: string }) {
  const [view, setView] = useState<ExtView | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [starting, setStarting] = useState(false);

  const load = useCallback(() => {
    api.get<ExtView>(`/ext/${name}/projects/${project}`)
      .then((v) => {
        setView(v);
        setStarting(false);
      })
      .catch((e: Error) => setError(e.message));
  }, [name, project]);
  useEffect(load, [load]);
  useLive(load, (e) => e.type.startsWith(`ext.${name}.`) && e.payload.project_id === project, [name, project]);
  // a failure before any run exists (e.g. Docker is down) only arrives as an event
  useEventStream((e) => {
    setStarting(false);
    setError(String(e.payload.error ?? "failed"));
  }, (e) => e.type === `ext.${name}.failed` && e.payload.project_id === project, [name, project]);

  const run = async (action: string, options: Record<string, string>) => {
    setError("");
    setStarting(true);
    try {
      await api.post(`/ext/${name}/projects/${project}/actions/${action}`, { options });
      setSelected(null);
      load();
    } catch (e) {
      setStarting(false);
      setError((e as Error).message);
    }
  };

  if (!view) return error ? <p className="form-error" role="alert">{error}</p> : <p className="muted">Loading…</p>;
  const busy = Boolean(view.running) || starting;
  const current = view.runs.find((r) => r.id === selected) ?? view.runs.find((r) => r.status === "ok") ?? view.runs[0];
  const runningLabel = view.actions.find((a) => a.id === view.running)?.label;

  return (
    <div className="ext">
      {!view.ready ? (
        <p className="ext-setup">{view.message}</p>
      ) : (
        <div className="ext-actions">
          {view.actions.map((a) => <ActionRow key={a.id} a={a} busy={busy} run={(o) => run(a.id, o)} />)}
        </div>
      )}
      {busy && (
        <p className="ext-running" role="status">
          <span className="pulse" aria-hidden="true" />
          {runningLabel ? `${runningLabel}: working…` : "Starting…"} The result appears here when it's ready.
        </p>
      )}
      {error && <p className="form-error" role="alert">{error}</p>}
      {view.runs.length === 0 ? (
        view.ready && !busy && <p className="empty">Nothing generated for this project yet.</p>
      ) : (
        <div className="ext-body">
          <ul className="ext-runs" aria-label="Generated views">
            {view.runs.map((r) => (
              <li key={r.id}>
                <button className={`${r.id === current?.id ? "is-active" : ""} ${r.status === "ok" ? "" : "is-fault"}`}
                  aria-current={r.id === current?.id} onClick={() => setSelected(r.id)}>
                  <span className="ext-run-title">{r.title}</span>
                  <span className="muted">
                    {r.status === "ok" ? "" : "failed · "}
                    {r.commit && <code>{r.commit.slice(0, 8)}</code>} · {r.at ? ago(r.at) : ""}
                  </span>
                </button>
              </li>
            ))}
          </ul>
          {current && <RunView run={current} />}
        </div>
      )}
    </div>
  );
}
