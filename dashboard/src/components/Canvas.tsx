// The embedded Excalidraw editor for one requirements diagram (loaded lazily: it's most of the bundle).
import { useEffect, useMemo, useRef } from "react";
import { Excalidraw } from "@excalidraw/excalidraw";
import "@excalidraw/excalidraw/index.css";

window.EXCALIDRAW_ASSET_PATH = "/excalidraw-assets/";

export type Tint = "added" | "changed" | "retired";

const TINT: Record<Tint, { strokeColor: string; backgroundColor: string }> = {
  added: { strokeColor: "#2d7550", backgroundColor: "#dcefe3" },
  changed: { strokeColor: "#b36a00", backgroundColor: "#f8e8cc" },
  retired: { strokeColor: "#8b959d", backgroundColor: "#eceef0" },
};

// Excalidraw's element and API types are deep; the dashboard only needs these fields.
type El = { id: string; version: number; isDeleted?: boolean; strokeColor?: string; backgroundColor?: string; [k: string]: unknown };
type Scene = { elements?: El[]; files?: Record<string, unknown>; appState?: Record<string, unknown> };
interface Api {
  getSceneElements(): readonly El[];
  getFiles(): Record<string, unknown>;
  scrollToContent(target?: unknown, opts?: { fitToContent?: boolean }): void;
}

export interface CanvasHandle {
  /** The scene to save, with any change highlighting taken back out. */
  sceneForSave(): { type: "excalidraw"; version: 2; elements: El[]; files: Record<string, unknown> };
}

export default function Canvas({
  scene,
  tints,
  readOnly,
  onDirty,
  onSelectUseCase,
  handleRef,
}: {
  scene: Scene;
  tints: Record<string, Tint>; // use case id → tint
  readOnly: boolean;
  onDirty: (dirty: boolean) => void;
  onSelectUseCase: (id: string) => void;
  handleRef: { current: CanvasHandle | null };
}) {
  const apiRef = useRef<Api | null>(null);
  const baseline = useRef<string | null>(null);
  const lastSelected = useRef<string | null>(null);

  // tint generated use-case ovals (id "uc:UC-001"); remember what they were
  const { initial, originals } = useMemo(() => {
    const originals = new Map<string, { strokeColor?: string; backgroundColor?: string }>();
    const elements = (scene.elements ?? []).map((el) => {
      const m = /^uc:(UC-\d+)$/.exec(el.id);
      const tint = m ? tints[m[1]] : undefined;
      if (!tint) return el;
      originals.set(el.id, { strokeColor: el.strokeColor, backgroundColor: el.backgroundColor });
      return { ...el, ...TINT[tint], strokeWidth: 2.5 };
    });
    return {
      initial: {
        elements,
        files: scene.files ?? {},
        appState: { viewBackgroundColor: "#ffffff", currentItemFontFamily: 1 },
        scrollToContent: true,
      },
      originals,
    };
  }, [scene, tints]);

  useEffect(() => {
    handleRef.current = {
      sceneForSave() {
        const api = apiRef.current;
        const els = (api?.getSceneElements() ?? []).map((el) => {
          const orig = originals.get(el.id);
          if (!orig) return el;
          const tinted = Object.values(TINT).some(
            (t) => t.strokeColor === el.strokeColor && t.backgroundColor === el.backgroundColor,
          );
          // put the original colours back unless the user recoloured it themselves
          return tinted ? { ...el, ...orig, strokeWidth: (scene.elements ?? []).find((e) => e.id === el.id)?.strokeWidth ?? el.strokeWidth } : el;
        });
        return { type: "excalidraw", version: 2, elements: els as El[], files: api?.getFiles() ?? {} };
      },
    };
    return () => {
      handleRef.current = null;
    };
  }, [handleRef, originals, scene]);

  return (
    <Excalidraw
      excalidrawAPI={(api: unknown) => {
        apiRef.current = api as Api;
      }}
      initialData={initial as never}
      viewModeEnabled={readOnly}
      UIOptions={{
        canvasActions: { loadScene: false, saveToActiveFile: false, toggleTheme: false, clearCanvas: false, export: false },
        tools: { image: false },
      }}
      onChange={(elements: readonly unknown[], appState: { selectedElementIds?: Record<string, boolean> }) => {
        const els = elements as readonly El[];
        const sig = `${els.length}:${els.reduce((a, e) => a + e.version, 0)}`;
        if (baseline.current === null) baseline.current = sig;
        onDirty(sig !== baseline.current);
        const ids = Object.keys(appState.selectedElementIds ?? {});
        const uc = ids.map((id) => /^uc:(UC-\d+)/.exec(id)?.[1]).find(Boolean) ?? null;
        if (uc && uc !== lastSelected.current) onSelectUseCase(uc);
        lastSelected.current = uc;
      }}
    />
  );
}
