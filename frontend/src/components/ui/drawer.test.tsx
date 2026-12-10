import { StrictMode } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { Drawer } from "./drawer";

afterEach(() => vi.restoreAllMocks());

it("focuses after a conditionally mounted portal, traps Tab and restores its opener", () => {
  // A frame may run before setMounted commits the portal. Focus must depend
  // on the portal's existence, not on winning that scheduling race.
  vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => { callback(0); return 1; });
  const opener = document.createElement("button");
  document.body.appendChild(opener);
  opener.focus();
  const close = vi.fn();
  const view = render(<StrictMode><Drawer open title="来源详情" onClose={close}><button>定位文档</button></Drawer></StrictMode>);
  const dialog = screen.getByRole("dialog");
  expect(dialog.contains(document.activeElement)).toBe(true);
  fireEvent.keyDown(document, { key: "Tab", shiftKey: true });
  expect(screen.getByRole("button", { name: "定位文档" })).toHaveFocus();
  fireEvent.keyDown(document, { key: "Tab" });
  expect(screen.getByRole("button", { name: "关闭" })).toHaveFocus();
  fireEvent.keyDown(document, { key: "Escape" });
  expect(close).toHaveBeenCalledOnce();
  view.unmount();
  expect(opener).toHaveFocus();
  opener.remove();
});

it("yields Escape and Tab handling while a foreground native dialog is open", () => {
  const close = vi.fn();
  const dialog = document.createElement("dialog");
  dialog.setAttribute("open", "");
  const modalButton = document.createElement("button");
  modalButton.textContent = "确认";
  dialog.appendChild(modalButton);
  document.body.appendChild(dialog);
  try {
    render(<Drawer open title="连接设置" onClose={close}><button>保存</button></Drawer>);
    modalButton.focus();
    const esc = new KeyboardEvent("keydown", { key: "Escape", cancelable: true, bubbles: true });
    document.dispatchEvent(esc);
    expect(close).not.toHaveBeenCalled();
    expect(esc.defaultPrevented).toBe(false);

    const tab = new KeyboardEvent("keydown", { key: "Tab", cancelable: true, bubbles: true });
    document.dispatchEvent(tab);
    expect(tab.defaultPrevented).toBe(false);
    expect(modalButton).toHaveFocus();
  } finally {
    dialog.remove();
  }
});
