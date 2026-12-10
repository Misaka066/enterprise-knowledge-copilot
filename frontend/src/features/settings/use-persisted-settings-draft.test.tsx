import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { settingsDraftKey, writeSettingsDraft } from "./settings-draft-storage";
import { usePersistedSettingsDraft } from "./use-persisted-settings-draft";

type ServerSettings = {
  editable: string;
  readOnly: string;
};

const key = settingsDraftKey("user-1", "workspace-1", "workspace-policy");
const selectEditable = (value: ServerSettings) => ({ editable: value.editable });
const mergeEditable = (server: ServerSettings, update: { editable: string }) => ({
  ...server,
  ...update,
});

function Probe({ server }: { server: ServerSettings }) {
  const state = usePersistedSettingsDraft({
    storageKey: key,
    serverValue: server,
    selectEditable,
    mergeEditable,
  });
  return (
    <div>
      <span data-testid="value">{state.draft?.editable ?? "loading"}</span>
      <span data-testid="readonly">{state.draft?.readOnly ?? "loading"}</span>
      <span data-testid="conflict">{String(state.conflict)}</span>
      <span data-testid="restored">{String(state.restored)}</span>
      <button type="button" onClick={() => state.setDraft((current) => current ? { ...current, editable: "typed" } : current)}>修改</button>
      <button type="button" onClick={state.restoreLocal}>恢复本地草稿</button>
      <button type="button" onClick={state.useServer}>使用服务器版本</button>
      <button type="button" onClick={state.reset}>撤销</button>
    </div>
  );
}

describe("usePersistedSettingsDraft", () => {
  beforeEach(() => window.sessionStorage.clear());

  it("restores a draft when the server baseline is unchanged", async () => {
    writeSettingsDraft(key, { editable: "server" }, { editable: "local" });
    render(<Probe server={{ editable: "server", readOnly: "fresh-runtime" }} />);

    await waitFor(() => expect(screen.getByTestId("value")).toHaveTextContent("local"));
    expect(screen.getByTestId("readonly")).toHaveTextContent("fresh-runtime");
    expect(screen.getByTestId("restored")).toHaveTextContent("true");
    expect(screen.getByTestId("conflict")).toHaveTextContent("false");
  });

  it("shows the server version and blocks on a changed baseline until resolved", async () => {
    writeSettingsDraft(key, { editable: "old-server" }, { editable: "local" });
    render(<Probe server={{ editable: "new-server", readOnly: "runtime" }} />);

    await waitFor(() => expect(screen.getByTestId("conflict")).toHaveTextContent("true"));
    expect(screen.getByTestId("value")).toHaveTextContent("new-server");

    fireEvent.click(screen.getByRole("button", { name: "恢复本地草稿" }));
    await waitFor(() => expect(screen.getByTestId("conflict")).toHaveTextContent("false"));
    expect(screen.getByTestId("value")).toHaveTextContent("local");
    expect(JSON.parse(window.sessionStorage.getItem(key) ?? "{}").baseline).toEqual({ editable: "new-server" });
  });

  it("persists edits and clears them on reset", async () => {
    render(<Probe server={{ editable: "server", readOnly: "runtime" }} />);
    await screen.findByText("server");

    fireEvent.click(screen.getByRole("button", { name: "修改" }));
    await waitFor(() => expect(window.sessionStorage.getItem(key)).not.toBeNull());
    expect(JSON.parse(window.sessionStorage.getItem(key) ?? "{}").draft).toEqual({ editable: "typed" });

    fireEvent.click(screen.getByRole("button", { name: "撤销" }));
    await waitFor(() => expect(window.sessionStorage.getItem(key)).toBeNull());
    expect(screen.getByTestId("value")).toHaveTextContent("server");
  });
});
