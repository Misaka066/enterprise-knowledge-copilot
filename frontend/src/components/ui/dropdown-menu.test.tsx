import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ usePathname: () => "/test" }));

import { DropdownMenu, OverlayProvider } from "./dropdown-menu";

function Menus({ onAction = vi.fn() }: { onAction?: () => void }) {
  return (
    <OverlayProvider>
      <DropdownMenu ariaLabel="菜单一" trigger={<button type="button">打开一</button>}>
        <button type="button" role="menuitem" onClick={onAction}>操作一</button>
        <button type="button" role="menuitem">操作二</button>
      </DropdownMenu>
      <DropdownMenu ariaLabel="菜单二" trigger={<button type="button">打开二</button>}>
        <button type="button" role="menuitem">操作三</button>
      </DropdownMenu>
      <button type="button">外部</button>
    </OverlayProvider>
  );
}

describe("DropdownMenu", () => {
  it("keeps only one global menu open", () => {
    render(<Menus />);
    fireEvent.click(screen.getByRole("button", { name: "打开一" }));
    expect(screen.getByRole("menu", { name: "菜单一" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "打开二" }));
    expect(screen.queryByRole("menu", { name: "菜单一" })).not.toBeInTheDocument();
    expect(screen.getByRole("menu", { name: "菜单二" })).toBeInTheDocument();
  });

  it("closes on an outside pointer action", () => {
    render(<Menus />);
    fireEvent.click(screen.getByRole("button", { name: "打开一" }));
    fireEvent.pointerDown(screen.getByRole("button", { name: "外部" }));
    expect(screen.queryByRole("menu", { name: "菜单一" })).not.toBeInTheDocument();
  });

  it("closes on Escape and restores focus to the trigger", async () => {
    render(<Menus />);
    const trigger = screen.getByRole("button", { name: "打开一" });
    fireEvent.click(trigger);
    fireEvent.keyDown(document, { key: "Escape" });

    expect(screen.queryByRole("menu", { name: "菜单一" })).not.toBeInTheDocument();
    await waitFor(() => expect(trigger).toHaveFocus());
  });

  it("supports Arrow, Home and End navigation", async () => {
    render(<Menus />);
    const trigger = screen.getByRole("button", { name: "打开一" });
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    await waitFor(() => expect(screen.getByRole("menuitem", { name: "操作一" })).toHaveFocus());

    fireEvent.keyDown(screen.getByRole("menu", { name: "菜单一" }), { key: "End" });
    expect(screen.getByRole("menuitem", { name: "操作二" })).toHaveFocus();
    fireEvent.keyDown(screen.getByRole("menu", { name: "菜单一" }), { key: "Home" });
    expect(screen.getByRole("menuitem", { name: "操作一" })).toHaveFocus();
    fireEvent.keyDown(screen.getByRole("menu", { name: "菜单一" }), { key: "ArrowUp" });
    expect(screen.getByRole("menuitem", { name: "操作二" })).toHaveFocus();
  });

  it("closes after a menu action", () => {
    const onAction = vi.fn();
    render(<Menus onAction={onAction} />);
    fireEvent.click(screen.getByRole("button", { name: "打开一" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "操作一" }));

    expect(onAction).toHaveBeenCalledOnce();
    expect(screen.queryByRole("menu", { name: "菜单一" })).not.toBeInTheDocument();
  });
});
