"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";

type UnsavedChangesContextValue = {
  dirty: boolean;
  register: (owner: string, dirty: boolean) => void;
  unregister: (owner: string) => void;
  confirmNavigation: () => boolean;
};

const UnsavedChangesContext = createContext<UnsavedChangesContextValue | null>(null);

export function UnsavedChangesProvider({ children }: { children: React.ReactNode }) {
  const [owners, setOwners] = useState<Record<string, boolean>>({});
  const dirty = Object.values(owners).some(Boolean);
  const register = useCallback((owner: string, nextDirty: boolean) => {
    setOwners((current) => current[owner] === nextDirty
      ? current
      : { ...current, [owner]: nextDirty });
  }, []);
  const unregister = useCallback((owner: string) => {
    setOwners((current) => {
      if (!(owner in current)) return current;
      const next = { ...current };
      delete next[owner];
      return next;
    });
  }, []);
  const confirmNavigation = useCallback(
    () => !dirty || window.confirm("当前页面有未保存修改。确认离开吗？修改会保留在本次浏览器会话中。"),
    [dirty],
  );
  const value = useMemo(
    () => ({ dirty, register, unregister, confirmNavigation }),
    [confirmNavigation, dirty, register, unregister],
  );

  return (
    <UnsavedChangesContext.Provider value={value}>
      {children}
    </UnsavedChangesContext.Provider>
  );
}

export function useUnsavedChanges() {
  const context = useContext(UnsavedChangesContext);
  if (!context) throw new Error("useUnsavedChanges 必须在 UnsavedChangesProvider 内使用");
  return context;
}

export function useUnsavedChangesOwner(owner: string, dirty: boolean) {
  const { register, unregister } = useUnsavedChanges();
  useEffect(() => {
    register(owner, dirty);
    return () => unregister(owner);
  }, [dirty, owner, register, unregister]);
}
