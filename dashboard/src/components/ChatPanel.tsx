// Project chat (design §19.2): conversations on the left, the thread and composer on the right.
import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { api, type Chat, type ChatMessage } from "../api";
import { useEventStream, useLive } from "../live";
import { navigate } from "../router";
import { ago } from "../stations";
import { IssueDraft, IssueList } from "./IssueDraft";
import { Markdown } from "./Markdown";
import { MemoryPanel } from "./MemoryPanel";

const SUGGESTIONS = [
  "What does this project do, and where does its main flow start?",
  "How is the code organised? Give me a map of the main modules.",
  "Which parts are tested, and how do I run the tests?",
];

interface IssueContext {
  project: string;
  github: string | null; // issues need a GitHub repo
  branch: string;
  chatId: string;
  reload: () => void;
  latest: number | null; // the newest answer: only it offers to update the local branch
}

/** Under the newest answer read from a local branch GitHub has moved past: update it here. */
function Behind({ m, ctx }: { m: ChatMessage; ctx: IssueContext }) {
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<string | null>(null);
  const [error, setError] = useState("");
  const n = m.behind ?? 0;
  const update = async () => {
    setBusy(true);
    setError("");
    try {
      const out = await api.post<{ branch: string; moved: number }>(`/projects/${ctx.project}/update-local`);
      setDone(out.moved > 0
        ? `Your local ${out.branch} now has GitHub's ${out.moved} newer commit${out.moved > 1 ? "s" : ""}. Ask again to include them.`
        : `Your local ${out.branch} is already up to date with GitHub. Ask again to include its changes.`);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };
  if (done) return <p className="chat-behind is-done" role="status">{done}</p>;
  return (
    <div className="chat-behind" role="note">
      <p>
        Read from your local <code>{ctx.branch}</code>, which is {n} commit{n > 1 ? "s" : ""} behind
        GitHub: newer work isn't in this answer.
      </p>
      <button className="button is-small" disabled={busy} onClick={update}
        title={`Moves your local ${ctx.branch} forward to GitHub's. Only a fast-forward: no merge; your current branch and files are not changed.`}>
        {busy ? "Updating…" : `Update local ${ctx.branch}`}
      </button>
      {error && <p className="form-error" role="alert">{error}</p>}
    </div>
  );
}

function Message({ m, ctx }: { m: ChatMessage; ctx: IssueContext }) {
  const [draft, setDraft] = useState<string | null>(null);
  if (m.role === "user") {
    return (
      <li className="chat-msg is-user">
        <span className="chat-who">You</span>
        <p className="chat-question">{m.text}</p>
      </li>
    );
  }
  if (m.role === "error") {
    return (
      <li className="chat-msg is-error" role="alert">
        <span className="chat-who">No answer</span>
        <p className="brief-text">{m.text}</p>
      </li>
    );
  }
  return (
    <li className="chat-msg is-answer">
      <Markdown
        text={m.text}
        itemAction={ctx.github ? (item) => (
          <button className="item-issue" onClick={() => setDraft(item)}
            title={`Make a GitHub issue in ${ctx.github} from this item`}>
            Make issue
          </button>
        ) : undefined}
      />
      <p className="chat-meta">
        {m.backend}
        {m.seconds != null && <> · {Math.round(m.seconds)} s</>}
        {m.commit && <> · read at <code>{m.commit.slice(0, 10)}</code></>}
        {m.memory && <> · <span className={m.memory.startsWith("memory unavailable") ? "chat-memory is-off" : "chat-memory"}>{m.memory}</span></>}
        {ctx.github && draft === null && (
          <button className="link-button" onClick={() => setDraft(m.text)}>Make an issue from this answer</button>
        )}
      </p>
      {m.behind != null && m.behind > 0 && m.id === ctx.latest && <Behind m={m} ctx={ctx} />}
      {draft !== null && (
        <IssueDraft chatId={ctx.chatId} messageId={m.id} text={draft}
          onCancel={() => setDraft(null)} onDone={() => { setDraft(null); ctx.reload(); }} />
      )}
      {m.issues.length > 0 && <IssueList project={ctx.project} issues={m.issues} onChanged={ctx.reload} />}
    </li>
  );
}

function Thread({ chatId, project, github, branch, onChanged }: {
  chatId: string;
  project: string;
  github: string | null;
  branch: string;
  onChanged: (gone?: boolean) => void;
}) {
  const [chat, setChat] = useState<Chat | null>(null);
  const [text, setText] = useState("");
  const [sending, setSending] = useState<string | null>(null);
  const [writer, setWriter] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [renaming, setRenaming] = useState(false);
  const [title, setTitle] = useState("");
  const [confirming, setConfirming] = useState(false);
  const end = useRef<HTMLDivElement>(null);

  const load = useCallback(() => {
    api.get<Chat>(`/chats/${chatId}`)
      .then((c) => {
        setChat(c);
        if (!c.pending) {
          setSending(null);
          setWriter(null);
        }
      })
      .catch((e: Error) => setError(e.message));
  }, [chatId]);
  useEffect(() => {
    setChat(null);
    setError("");
    setRenaming(false);
    setConfirming(false);
    load();
  }, [load]);
  useLive(load, (e) => e.type.startsWith("chat.") && e.payload.chat_id === chatId, [chatId]);
  useEventStream((e) => setWriter(String(e.payload.backend ?? "")),
    (e) => e.type === "chat.writing" && e.payload.chat_id === chatId, [chatId]);

  const messages = chat?.messages ?? [];
  const pending = Boolean(chat?.pending || sending);
  useEffect(() => {
    // a block body: newer browsers return a promise from scrollIntoView, and an effect must
    // return nothing or a cleanup function
    end.current?.scrollIntoView({ block: "end" });
  }, [messages.length, pending]);

  const send = async (question: string) => {
    const q = question.trim();
    if (!q || pending) return;
    setError("");
    setSending(q);
    setText("");
    try {
      await api.post(`/chats/${chatId}/messages`, { text: q });
      onChanged();
    } catch (e) {
      setSending(null);
      setText(q);
      setError((e as Error).message);
    }
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    void send(text);
  };
  const keys = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void send(text);
    }
  };
  const rename = async (e: FormEvent) => {
    e.preventDefault();
    try {
      await api.patch(`/chats/${chatId}`, { title });
      setRenaming(false);
      load();
      onChanged();
    } catch (err) {
      setError((err as Error).message);
    }
  };
  const remove = async () => {
    try {
      await api.del(`/chats/${chatId}`);
      onChanged(true);
    } catch (err) {
      setError((err as Error).message);
    }
  };

  const last = messages.at(-1);
  const echoed = last?.role === "user" && last.text === sending;
  const latest = [...messages].reverse().find((m) => m.role !== "user")?.id ?? null;
  const shown = sending && !echoed
    ? [...messages, { id: -1, role: "user", text: sending } as ChatMessage]
    : messages;

  return (
    <section className="chat-thread" aria-label="Conversation">
      <header className="chat-thread-head">
        {renaming ? (
          <form className="inline" onSubmit={rename}>
            <input value={title} onChange={(e) => setTitle(e.target.value)} aria-label="Conversation title" autoFocus />
            <button className="button is-small is-primary" disabled={!title.trim()}>Save</button>
            <button type="button" className="button is-small is-quiet" onClick={() => setRenaming(false)}>Cancel</button>
          </form>
        ) : (
          <>
            <h2>{chat?.title ?? "…"}</h2>
            <span className="chat-thread-actions">
              <button className="button is-small is-quiet" disabled={!chat}
                onClick={() => { setTitle(chat?.title ?? ""); setRenaming(true); }}>Rename</button>
              {confirming ? (
                <span className="confirm">
                  Delete this conversation?
                  <button className="button is-small is-fault" onClick={remove}>Delete</button>
                  <button className="button is-small is-quiet" onClick={() => setConfirming(false)}>Keep</button>
                </span>
              ) : (
                <button className="button is-small is-quiet" disabled={pending} onClick={() => setConfirming(true)}>Delete…</button>
              )}
            </span>
          </>
        )}
      </header>
      <ol className="chat-messages" aria-live="polite">
        {chat && shown.length === 0 && (
          <li className="chat-start">
            <p>Ask anything about this project. Answers come from the code on its default branch, with
              file and line references. Nothing is changed.</p>
            <div className="chat-suggestions">
              {SUGGESTIONS.map((s) => (
                <button key={s} className="button" onClick={() => void send(s)}>{s}</button>
              ))}
            </div>
          </li>
        )}
        {shown.map((m) => <Message key={m.id} m={m} ctx={{ project, github, branch, chatId, reload: load, latest }} />)}
        {pending && (
          <li className="chat-msg is-writing" role="status">
            <span className="pulse" aria-hidden="true" />
            {writer ? `${writer} is reading the code…` : "Preparing a read-only copy of the code…"}
          </li>
        )}
      </ol>
      <div ref={end} />
      <form className="chat-composer" onSubmit={submit}>
        <label htmlFor="chat-input" className="sr-only">Your question</label>
        <textarea id="chat-input" value={text} rows={3} onChange={(e) => setText(e.target.value)}
          onKeyDown={keys} placeholder="Ask about this project… (Enter sends, Shift+Enter for a new line)" />
        <button className="button is-primary" disabled={pending || !text.trim()}>Ask</button>
      </form>
      {error && <p className="form-error" role="alert">{error}</p>}
    </section>
  );
}

export function ChatPanel({ project, github, branch, selected }: {
  project: string;
  github: string | null;
  branch: string;
  selected: string | null;
}) {
  const [chats, setChats] = useState<Chat[] | null>(null);
  const [error, setError] = useState("");
  const showMemory = selected === "memory";

  const select = useCallback((id: string | null) => {
    navigate(`/projects/${project}?tab=chat${id ? `&chat=${id}` : ""}`);
  }, [project]);
  const load = useCallback(() => {
    api.get<Chat[]>(`/projects/${project}/chats`).then(setChats).catch((e: Error) => setError(e.message));
  }, [project]);
  useEffect(load, [load]);
  useLive(load, (e) => e.type.startsWith("chat.") && e.payload.project_id === project, [project]);

  const current = (showMemory ? null : selected) ?? chats?.[0]?.id ?? null;
  const create = async () => {
    try {
      const c = await api.post<Chat>(`/projects/${project}/chats`, {});
      load();
      select(c.id);
    } catch (e) {
      setError((e as Error).message);
    }
  };
  useEffect(() => {
    // first visit: open a conversation straight away
    if (chats && chats.length === 0 && !selected) void create();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chats]);

  return (
    <div className="chat">
      <nav className="chat-list" aria-label="Conversations">
        <button className="button is-primary" onClick={create}>New conversation</button>
        <ul>
          {chats?.map((c) => (
            <li key={c.id}>
              <button className={c.id === current && !showMemory ? "is-active" : ""} aria-current={c.id === current && !showMemory}
                onClick={() => select(c.id)}>
                <span className="chat-list-title">{c.title}</span>
                <span className="muted">
                  {c.pending ? "answering…" : `${Math.ceil(c.messages_count / 2)} question${c.messages_count > 2 ? "s" : ""}`}
                  {" · "}{ago(c.updated_at)}
                </span>
              </button>
            </li>
          ))}
        </ul>
        <button className={`chat-memory-link${showMemory ? " is-active" : ""}`} aria-current={showMemory}
          onClick={() => select("memory")}>Memory</button>
        {error && <p className="form-error" role="alert">{error}</p>}
      </nav>
      {showMemory ? (
        <MemoryPanel project={project} />
      ) : current ? (
        <Thread key={current} chatId={current} project={project} github={github} branch={branch} onChanged={(gone?: boolean) => { load(); if (gone) select(null); }} />
      ) : (
        <p className="empty">Opening a conversation…</p>
      )}
    </div>
  );
}
