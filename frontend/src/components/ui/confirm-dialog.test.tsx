import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ConfirmDialog } from "./confirm-dialog";

describe("ConfirmDialog", () => {
  it("keeps confirmation disabled when the caller blocks the action", () => {
    const onConfirm = vi.fn();
    const view = render(
      <ConfirmDialog
        open
        title="删除知识库"
        description="影响统计中"
        confirmLabel="永久删除"
        requiredText="制度库"
        confirmDisabled
        onConfirm={onConfirm}
        onClose={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByLabelText("输入名称以确认"), {
      target: { value: "制度库" },
    });
    expect(screen.getByRole("button", { name: "永久删除" })).toBeDisabled();

    view.rerender(
      <ConfirmDialog
        open
        title="删除知识库"
        description="影响统计完成"
        confirmLabel="永久删除"
        requiredText="制度库"
        onConfirm={onConfirm}
        onClose={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByLabelText("输入名称以确认"), {
      target: { value: "制度库" },
    });
    const button = screen.getByRole("button", { name: "永久删除" });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    expect(onConfirm).toHaveBeenCalledOnce();
  });

  it("gives simultaneous dialogs distinct accessible titles", () => {
    render(
      <>
        <ConfirmDialog
          open
          title="转移工作区所有权"
          description="确认所有者变更。"
          confirmLabel="确认转移"
          onConfirm={vi.fn()}
          onClose={vi.fn()}
        />
        <ConfirmDialog
          open
          title="移除成员"
          description="确认移除成员。"
          confirmLabel="确认移除"
          onConfirm={vi.fn()}
          onClose={vi.fn()}
        />
      </>,
    );

    const dialogs = document.querySelectorAll("dialog");
    expect(dialogs).toHaveLength(2);
    expect(dialogs[0].getAttribute("aria-labelledby")).not.toBe(dialogs[1].getAttribute("aria-labelledby"));
  });
});
