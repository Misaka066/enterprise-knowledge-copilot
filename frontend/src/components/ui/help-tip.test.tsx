import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { HelpTip } from "./help-tip";

describe("HelpTip", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("reveals explanation on hover, keeps it open when hovering the tooltip, and closes on Escape", () => {
    vi.useFakeTimers();
    render(<HelpTip label="向量模型连接" content="用于把文档转换成向量以支持语义搜索。" />);

    const trigger = screen.getByRole("button", { name: "查看「向量模型连接」说明" });
    const tip = screen.getByRole("tooltip", { hidden: true });
    expect(trigger).toHaveAttribute("aria-describedby", tip.id);
    expect(trigger).not.toHaveAttribute("aria-expanded");
    expect(tip).toHaveAttribute("data-open", "false");

    fireEvent.mouseEnter(trigger);
    act(() => {
      vi.advanceTimersByTime(120);
    });
    expect(tip).toHaveAttribute("data-open", "true");

    // WCAG 1.4.13 Hoverable: moving from trigger onto tooltip keeps it open.
    fireEvent.mouseLeave(trigger);
    fireEvent.mouseEnter(tip);
    act(() => {
      vi.advanceTimersByTime(300);
    });
    expect(tip).toHaveAttribute("data-open", "true");

    // WCAG 1.4.13 Dismissible: Escape closes without moving focus.
    fireEvent.keyDown(document, { key: "Escape" });
    expect(tip).toHaveAttribute("data-open", "false");
  });

  it("ignores clicks without opening the tooltip or toggling a surrounding checkbox", () => {
    const onToggle = vi.fn();
    render(
      <div>
        <label>
          <input type="checkbox" onChange={onToggle} />
          <span>示例开关</span>
        </label>
        <HelpTip label="示例开关" content="控制某项能力是否启用。" tone="caution" />
      </div>,
    );

    const trigger = screen.getByRole("button", { name: "查看「示例开关」说明" });
    const tip = screen.getByRole("tooltip", { hidden: true });

    fireEvent.mouseDown(trigger);
    fireEvent.click(trigger);
    expect(tip).toHaveAttribute("data-open", "false");
    expect(onToggle).not.toHaveBeenCalled();

    // Keyboard focus still reveals the tooltip and blur dismisses it.
    vi.useFakeTimers();
    fireEvent.focus(trigger);
    expect(tip).toHaveAttribute("data-open", "true");
    fireEvent.blur(trigger);
    act(() => {
      vi.advanceTimersByTime(120);
    });
    expect(tip).toHaveAttribute("data-open", "false");
  });

  it("prevents default Escape propagation and hides when trigger scrolls off-screen", () => {
    render(<HelpTip label="解析配置" content="决定提取文档文字与表格的引擎深度。" />);
    const trigger = screen.getByRole("button", { name: "查看「解析配置」说明" });
    const tip = screen.getByRole("tooltip", { hidden: true });

    fireEvent.focus(trigger);
    expect(tip).toHaveAttribute("data-open", "true");

    const esc = new KeyboardEvent("keydown", { key: "Escape", cancelable: true, bubbles: true });
    act(() => {
      document.dispatchEvent(esc);
    });
    expect(esc.defaultPrevented).toBe(true);
    expect(tip).toHaveAttribute("data-open", "false");

    // Re-open via focus and simulate scrolling trigger above the viewport.
    fireEvent.focus(trigger);
    expect(tip).toHaveAttribute("data-open", "true");
    vi.spyOn(trigger, "getBoundingClientRect").mockReturnValue({
      top: -120, bottom: -96, left: 40, right: 64, width: 24, height: 24, x: 40, y: -120, toJSON: () => ({}),
    });
    fireEvent.scroll(window);
    expect(tip).toHaveAttribute("data-open", "false");
  });
});
