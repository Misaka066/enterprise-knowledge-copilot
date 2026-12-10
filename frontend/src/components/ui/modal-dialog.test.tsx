import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ModalDialog } from "./modal-dialog";

describe("ModalDialog", () => {
  it("opens via showModal and closes on cancel when idle", () => {
    const onClose = vi.fn();
    render(
      <ModalDialog open title="测试对话框" ariaLabel="测试对话框" onClose={onClose}>
        <p>正文</p>
      </ModalDialog>,
    );

    const dialog = screen.getByRole("dialog", { name: "测试对话框" });
    expect(dialog).toHaveAttribute("open");
    expect(dialog).toHaveAttribute("closedby", "any");

    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("blocks dismiss while busy", () => {
    const onClose = vi.fn();
    render(
      <ModalDialog open busy title="处理中" ariaLabel="处理中" onClose={onClose}>
        <p>请稍候</p>
      </ModalDialog>,
    );

    const dialog = screen.getByRole("dialog", { name: "处理中" });
    expect(dialog).toHaveAttribute("closedby", "none");

    const cancelEvent = new Event("cancel", { cancelable: true });
    dialog.dispatchEvent(cancelEvent);
    expect(cancelEvent.defaultPrevented).toBe(true);
    expect(onClose).not.toHaveBeenCalled();
  });
});
