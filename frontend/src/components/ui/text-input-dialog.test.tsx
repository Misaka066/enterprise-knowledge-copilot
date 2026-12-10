import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { TextInputDialog } from "./text-input-dialog";

describe("TextInputDialog", () => {
  it("submits a trimmed value and keeps API errors in the dialog", () => {
    const onSubmit = vi.fn();
    render(
      <TextInputDialog
        open
        title="重命名知识库"
        description="更新显示名称。"
        label="知识库名称"
        initialValue="制度库"
        submitLabel="保存名称"
        error="名称已存在"
        onSubmit={onSubmit}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByLabelText("知识库名称")).toHaveValue("制度库");
    expect(screen.getByText("名称已存在")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("知识库名称"), {
      target: { value: "  新制度库  " },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存名称" }));

    expect(onSubmit).toHaveBeenCalledWith("新制度库");
  });

  it("does not submit an empty value and allows cancellation", () => {
    const onSubmit = vi.fn();
    const onClose = vi.fn();
    render(
      <TextInputDialog
        open
        title="新建工作区"
        label="工作区名称"
        submitLabel="创建工作区"
        onSubmit={onSubmit}
        onClose={onClose}
      />,
    );

    expect(screen.getByRole("button", { name: "创建工作区" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(onSubmit).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("does not reuse a title id across dialog instances", () => {
    render(
      <>
        <TextInputDialog
          open
          title="新建工作区"
          label="工作区名称"
          submitLabel="创建工作区"
          onSubmit={vi.fn()}
          onClose={vi.fn()}
        />
        <TextInputDialog
          open
          title="重命名知识库"
          label="知识库名称"
          submitLabel="保存名称"
          onSubmit={vi.fn()}
          onClose={vi.fn()}
        />
      </>,
    );

    const dialogs = document.querySelectorAll("dialog");
    expect(dialogs).toHaveLength(2);
    expect(dialogs[0].getAttribute("aria-labelledby")).not.toBe(dialogs[1].getAttribute("aria-labelledby"));
  });
});
