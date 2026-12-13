// One EventSource for the whole dashboard. Pages subscribe and refetch what they show.
import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { eventsUrl, type FactoryEvent } from "./api";

type Listener = (e: FactoryEvent) => void;

interface Live {
  connected: boolean;
  subscribe: (fn: Listener) => () => void;
}

const LiveContext = createContext<Live>({ connected: false, subscribe: () => () => {} });

export function LiveProvider({ children }: { children: ReactNode }) {
  const listeners = useRef(new Set<Listener>());
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    let source: EventSource | null = null;
    let last: number | undefined;
    let retry: number | undefined;
    let stopped = false;

    const open = () => {
      source = new EventSource(eventsUrl(last));
      source.onopen = () => setConnected(true);
      source.onerror = () => {
        // reconnect from the last event seen, so nothing is missed
        setConnected(false);
        source?.close();
        if (!stopped) retry = window.setTimeout(open, 2000);
      };
      source.onmessage = handle;
    };
    const handle = (msg: MessageEvent) => {
      try {
        const ev = JSON.parse(msg.data) as FactoryEvent;
        last = ev.id;
        listeners.current.forEach((fn) => fn(ev));
      } catch {
        /* keep-alive */
      }
    };
    open();
    return () => {
      stopped = true;
      window.clearTimeout(retry);
      source?.close();
    };
  }, []);

  const subscribe = useMemo(
    () => (fn: Listener) => {
      listeners.current.add(fn);
      return () => {
        listeners.current.delete(fn);
      };
    },
    [],
  );
  const value = useMemo<Live>(() => ({ connected, subscribe }), [connected, subscribe]);
  return <LiveContext.Provider value={value}>{children}</LiveContext.Provider>;
}

export function useConnected(): boolean {
  return useContext(LiveContext).connected;
}

/** Calls ``fn`` (debounced) whenever an event passes ``filter``. */
export function useLive(fn: () => void, filter: (e: FactoryEvent) => boolean = () => true,
                        deps: unknown[] = []): void {
  const { subscribe } = useContext(LiveContext);
  const fnRef = useRef(fn);
  fnRef.current = fn;
  useEffect(() => {
    let timer: number | undefined;
    const off = subscribe((e) => {
      if (!filter(e)) return;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => fnRef.current(), 250);
    });
    return () => {
      off();
      window.clearTimeout(timer);
    };
  }, [subscribe, ...deps]);
}

/** Every event that passes ``filter``, as it arrives. */
export function useEventStream(fn: (e: FactoryEvent) => void,
                               filter: (e: FactoryEvent) => boolean, deps: unknown[] = []): void {
  const { subscribe } = useContext(LiveContext);
  const fnRef = useRef(fn);
  fnRef.current = fn;
  useEffect(() => subscribe((e) => filter(e) && fnRef.current(e)),
    [subscribe, ...deps]);
}
