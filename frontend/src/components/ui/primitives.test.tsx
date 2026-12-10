import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { Alert } from "./alert";
import { BrandMark } from "./brand-mark";
import { Disclosure } from "./disclosure";
import { Drawer } from "./drawer";
import { Icon } from "./icon";
import { StatusBadge } from "./status-badge";
import { Checkbox, Switch } from "./toggle";

describe("UI primitives regression guards", () => {
  it("prevents Icon default h-5 w-5 from overriding caller size classes", () => {
    const { container, rerender } = render(<Icon name="search" className="h-3.5 w-3.5 text-slate-400" />);
    const svg = container.querySelector("svg")!;
    expect(svg.getAttribute("class")).not.toContain("h-5");
    expect(svg.getAttribute("class")).toContain("h-3.5 w-3.5");

    rerender(<Icon name="search" size="sm" />);
    expect(container.querySelector("svg")!.getAttribute("class")).toContain("h-4 w-4");
    expect(container.querySelector("svg")!.getAttribute("class")).not.toContain("h-5");
  });

  it("prevents Drawer default max-w-[24rem] from overriding caller max-w classes", () => {
    render(
      <Drawer open title="移动导航" className="max-w-none" onClose={vi.fn()}>
        <p>内容</p>
      </Drawer>,
    );
    const dialog = screen.getByRole("dialog", { name: "移动导航" });
    expect(dialog.className).toContain("max-w-none");
    expect(dialog.className).not.toContain("max-w-[24rem]");
  });

  it("toggles Switch cleanly once even inside a label and supports Checkbox", () => {
    const onSwitch = vi.fn();
    const onCheck = vi.fn();
    render(
      <div>
        <label>
          <Switch label="开启增强" checked={false} onChange={(e) => onSwitch(e.target.checked)} />
          <span>开启增强</span>
        </label>
        <Checkbox aria-label="允许" checked={false} onChange={(e) => onCheck(e.target.checked)} />
      </div>,
    );

    fireEvent.click(screen.getByRole("switch", { name: "开启增强" }));
    expect(onSwitch).toHaveBeenCalledTimes(1);
    expect(onSwitch).toHaveBeenCalledWith(true);

    const checkbox = screen.getByRole("checkbox", { name: "允许" });
    expect(checkbox.className).toContain("app-checkbox");
    fireEvent.click(checkbox);
    expect(onCheck).toHaveBeenCalledWith(true);
  });

  it("renders Disclosure, BrandMark, Alert live roles, and dotless StatusBadge", () => {
    const { container } = render(
      <div>
        <BrandMark size="md" />
        <Disclosure title="高级参数" meta="2 项">
          <p>参数详情</p>
        </Disclosure>
        <Alert variant="info">常规提示</Alert>
        <Alert variant="error">严重错误</Alert>
        <StatusBadge variant="neutral" dot={false}>分类标签</StatusBadge>
      </div>,
    );

    expect(container.querySelector("svg")).toBeInTheDocument();
    expect(screen.getByText("高级参数")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("常规提示");
    expect(screen.getByRole("alert")).toHaveTextContent("严重错误");
    const badge = screen.getByText("分类标签").parentElement!;
    expect(badge.querySelectorAll("span")).toHaveLength(1);
  });
});
