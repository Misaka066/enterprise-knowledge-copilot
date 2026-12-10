"use client";

import { Dispatch, SetStateAction, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  clearSettingsDraft,
  readSettingsDraft,
  writeSettingsDraft,
} from "./settings-draft-storage";

function serialized(value: object | null) {
  return value ? JSON.stringify(value) : "";
}

type Options<TServer extends object, TEditable extends object> = {
  storageKey: string;
  serverValue: TServer | null;
  selectEditable: (value: TServer) => TEditable;
  mergeEditable: (server: TServer, editable: TEditable) => TServer;
};

export function usePersistedSettingsDraft<
  TServer extends object,
  TEditable extends object,
>({ storageKey, serverValue, selectEditable, mergeEditable }: Options<TServer, TEditable>) {
  const [draft, setDraft] = useState<TServer | null>(null);
  const [phase, setPhase] = useState<"idle" | "ready" | "conflict">("idle");
  const [restored, setRestored] = useState(false);
  const initializedMarker = useRef("");
  const phaseRef = useRef<typeof phase>("idle");
  const skipPersistMarker = useRef("");
  const baseline = useMemo(
    () => serverValue ? selectEditable(serverValue) : null,
    [selectEditable, serverValue],
  );
  const marker = `${storageKey}:${serialized(baseline)}`;

  useEffect(() => {
    if (!storageKey || !serverValue || !baseline) {
      initializedMarker.current = "";
      phaseRef.current = "idle";
      setPhase("idle");
      setDraft(null);
      setRestored(false);
      return;
    }
    if (initializedMarker.current === marker) return;
    initializedMarker.current = marker;
    skipPersistMarker.current = marker;
    const stored = readSettingsDraft<TEditable>(storageKey);
    if (!stored) {
      phaseRef.current = "ready";
      setPhase("ready");
      setDraft(serverValue);
      setRestored(false);
      return;
    }
    if (serialized(stored.baseline) === serialized(baseline)) {
      phaseRef.current = "ready";
      setPhase("ready");
      setDraft(mergeEditable(serverValue, stored.draft));
      setRestored(serialized(stored.draft) !== serialized(baseline));
      return;
    }
    phaseRef.current = "conflict";
    setPhase("conflict");
    setDraft(serverValue);
    setRestored(false);
  }, [baseline, marker, mergeEditable, serverValue, storageKey]);

  const dirty = Boolean(
    baseline
    && draft
    && serialized(selectEditable(draft)) !== serialized(baseline),
  );

  useEffect(() => {
    if (
      !storageKey
      || !baseline
      || !draft
      || phaseRef.current !== "ready"
      || initializedMarker.current !== marker
    ) return;
    if (skipPersistMarker.current === marker) {
      skipPersistMarker.current = "";
      return;
    }
    const editableDraft = selectEditable(draft);
    if (serialized(editableDraft) === serialized(baseline)) {
      clearSettingsDraft(storageKey);
    } else {
      writeSettingsDraft(storageKey, baseline, editableDraft);
    }
  }, [baseline, draft, marker, selectEditable, storageKey]);

  const reset = useCallback(() => {
    clearSettingsDraft(storageKey);
    phaseRef.current = "ready";
    setPhase("ready");
    setDraft(serverValue);
    setRestored(false);
  }, [serverValue, storageKey]);

  const restoreLocal = useCallback(() => {
    if (!serverValue || !baseline) return;
    const stored = readSettingsDraft<TEditable>(storageKey);
    if (!stored) {
      reset();
      return;
    }
    writeSettingsDraft(storageKey, baseline, stored.draft);
    phaseRef.current = "ready";
    setPhase("ready");
    setDraft(mergeEditable(serverValue, stored.draft));
    setRestored(true);
  }, [baseline, mergeEditable, reset, serverValue, storageKey]);

  const useServer = useCallback(() => reset(), [reset]);

  const clearAfterSave = useCallback(() => {
    clearSettingsDraft(storageKey);
    phaseRef.current = "ready";
    setPhase("ready");
    setRestored(false);
  }, [storageKey]);

  return {
    draft,
    setDraft: setDraft as Dispatch<SetStateAction<TServer | null>>,
    dirty,
    conflict: phase === "conflict",
    restored,
    reset,
    restoreLocal,
    useServer,
    clearAfterSave,
  };
}
