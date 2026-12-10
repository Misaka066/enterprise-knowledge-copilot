"use client";

import { useEffect, useState } from "react";
import { createWorkspace } from "@/lib/api/domains/workspaces";
import type { Workspace } from "@/lib/api/types";
import { TextInputDialog } from "@/components/ui/text-input-dialog";

type CreateWorkspaceDialogProps = {
  open: boolean;
  token: string;
  onClose: () => void;
  onCreated: (workspace: Workspace) => Promise<void> | void;
};

export function CreateWorkspaceDialog({ open, token, onClose, onCreated }: CreateWorkspaceDialogProps) {
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (open) setError("");
  }, [open]);

  async function handleCreate(name: string) {
    if (!token || creating) return;
    setCreating(true);
    setError("");
    try {
      const workspace = await createWorkspace(token, name);
      await onCreated(workspace);
      onClose();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "工作区创建失败");
    } finally {
      setCreating(false);
    }
  }

  return (
    <TextInputDialog
      open={open}
      title="新建工作区"
      description="工作区用于隔离资料、会话、成员和 AI 设置。"
      label="工作区名称"
      placeholder="例如：市场团队"
      maxLength={120}
      submitLabel="创建工作区"
      busy={creating}
      error={error}
      onSubmit={(name) => void handleCreate(name)}
      onClose={() => {
        if (!creating) onClose();
      }}
    />
  );
}
