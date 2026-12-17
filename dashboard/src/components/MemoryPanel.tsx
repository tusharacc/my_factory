// What the chat remembers about a project (design §21.5): the provider, its files (editable)
// or its items, and Clear memory. Provider-agnostic: it renders the view the API returns.
import { useCallback, useEffect, useState } from "react";
import { api, type ProjectMemory } from "../api";
import { useLive } from "../live";

export function MemoryPanel({ project }: { project: string }) {
  const [mem, setMem] = useState<ProjectMemory | null>(null);
  const [error, setError] = useState("");
  const [open, setOpen] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);

  const load = useCallback(() => {
    api.get<ProjectMemory>(`/projects/${project}/memory`)
      .then((m) => { setMem(m); setError(""); })
      .catch((e: Error) => setError(e.message));
  }, [project]);
  useEffect(load, [load]);
  // an answer may have changed the memory
  useLive(load, (e) => e.type === "chat.message" && e.payload.project_id === project, [project]);

  const file = mem?.view.files.find((f) => f.name === open) ?? null;
  const dirty = file !== null && draft !== file.text;

  const act = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError("");
    try {
      await fn();
      load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const save = () => act(async () => {
    await api.put(`/projects/${project}/memory/files/${encodeURI(open ?? "")}`, { text: draft });
  });
  const clear = () => act(async () => {
    await api.del(`/projects/${project}/memory`);
    setConfirming(false);
    setOpen(null);
  });

  if (!mem) return <section className="chat-thread memory-panel"><p className="muted">{error || "Loading memory…"}</p></section>;
  const { view } = mem;
  return (
    <section className="chat-thread memory-panel" aria-label="Chat memory">
      <header className="chat-thread-head">
        <h2>Memory</h2>
        {view.kind !== "none" && (confirming ? (
          <span className="confirm">
            Forget everything the chat remembers about this project?
            <button className="button is-fault" disabled={busy} onClick={clear}>Clear memory</button>
            <button className="button is-quiet" onClick={() => setConfirming(false)}>Keep</button>
          </span>
        ) : (
          <button className="button is-quiet" onClick={() => setConfirming(true)}>Clear memory…</button>
        ))}
      </header>
      <p className="memory-provider"><strong>{mem.title}</strong> <code>{mem.provider}</code>: {mem.description}</p>

      {view.kind === "none" && (
        <div className="memory-off">
          <p>Each conversation starts fresh: only its own earlier messages are sent with a question.</p>
          <p>To let the chat remember across conversations, choose a provider ({mem.providers.filter((p) => p !== "none").join(", ")})
            in the project's <code>.factory.yaml</code> or in <code>~/.factory/config.yaml</code>:</p>
          <pre>{"chat:\n  memory:\n    provider: folder"}</pre>
        </div>
      )}

      {view.kind === "files" && (
        <div className="memory-files">
          {view.files.length === 0 ? <p className="muted">Nothing remembered yet. It fills in as you chat.</p> : (
            <ul>
              {view.files.map((f) => (
                <li key={f.name}>
                  <button className={f.name === open ? "is-active" : ""} disabled={dirty && f.name !== open}
                    onClick={() => { setOpen(f.name); setDraft(f.text); }}>
                    {f.name} <span className="muted">{f.size < 1024 ? `${f.size} B` : `${(f.size / 1024).toFixed(1)} KB`}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
          {file && (
            <div className="memory-editor">
              <textarea value={draft} onChange={(e) => setDraft(e.target.value)} readOnly={!mem.editable}
                aria-label={`Contents of ${file.name}`} spellCheck={false} />
              {mem.editable && (
                <div className="memory-actions">
                  <button className="button is-primary" disabled={!dirty || busy} onClick={save}>{busy ? "Saving…" : "Save"}</button>
                  <button className="button is-quiet" disabled={!dirty} onClick={() => setDraft(file.text)}>Undo changes</button>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {view.kind === "items" && (
        <div className="memory-items">
          <p className="muted">{view.total} remembered item{view.total === 1 ? "" : "s"}{view.items.length < view.total ? ` (showing ${view.items.length})` : ""}</p>
          <ul>
            {view.items.map((i) => (
              <li key={i.id}>{i.text}{(i.type || i.when) && <span className="muted"> · {[i.type, i.when].filter(Boolean).join(", ")}</span>}</li>
            ))}
          </ul>
        </div>
      )}
      {view.note && <p className="muted">{view.note}</p>}
      {error && <p className="form-error" role="alert">{error}</p>}
    </section>
  );
}
