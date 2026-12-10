/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { TProjectBusinessRole } from "@plane/types";
import { BusinessRolesEditor } from "../../../../apps/web/components/project/settings/business-roles";
import en from "../../../i18n/src/locales/en/repositories.json";
import zh from "../../../i18n/src/locales/zh-CN/repositories.json";

vi.mock("@plane/i18n", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const key = (suffix: string) => `repository_ui.business_roles.${suffix}`;
afterEach(cleanup);

describe("project business roles", () => {
  it("keeps the legacy mapping visible until an admin saves multiple roles", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    function Member() {
      const [value, setValue] = useState<TProjectBusinessRole[]>([]);
      return (
        <BusinessRolesEditor
          value={value}
          permissionRole={15}
          canEdit
          onSave={async (roles) => {
            await onSave(roles);
            setValue(roles);
          }}
        />
      );
    }
    render(<Member />);
    expect(screen.getByText(key("legacy"))).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: key("edit") }));
    fireEvent.click(screen.getByRole("checkbox", { name: key("product_manager") }));
    fireEvent.click(screen.getByRole("checkbox", { name: key("tester") }));
    expect(onSave).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "repository_ui.save" }));
    await waitFor(() => expect(screen.queryByRole("checkbox")).toBeNull());
    expect(onSave).toHaveBeenCalledWith(["product_manager", "tester"]);
    expect(screen.getByText(`${key("product_manager")} / ${key("tester")}`)).toBeTruthy();
  });

  it("clearing roles explicitly restores the legacy mapping", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(<BusinessRolesEditor value={["tester"]} permissionRole={15} canEdit onSave={onSave} />);
    fireEvent.click(screen.getByRole("button", { name: key("edit") }));
    expect(screen.queryByText(key("clear_hint"))).toBeNull();
    fireEvent.click(screen.getByRole("checkbox", { name: key("tester") }));
    fireEvent.click(screen.getByRole("button", { name: "repository_ui.save" }));
    await waitFor(() => expect(onSave).toHaveBeenCalledWith([]));
  });

  it("cancel discards unsaved choices", () => {
    const onSave = vi.fn();
    render(<BusinessRolesEditor value={[]} permissionRole={15} canEdit onSave={onSave} />);
    fireEvent.click(screen.getByRole("button", { name: key("edit") }));
    fireEvent.click(screen.getByRole("checkbox", { name: key("developer") }));
    fireEvent.click(screen.getByRole("button", { name: "cancel" }));
    fireEvent.click(screen.getByRole("button", { name: key("edit") }));
    expect((screen.getByRole("checkbox", { name: key("developer") }) as HTMLInputElement).checked).toBe(false);
    expect(onSave).not.toHaveBeenCalled();
  });

  it("retains failed changes for retry and prevents duplicate saves while pending", async () => {
    let rejectSave!: (reason?: unknown) => void;
    const onSave = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise((_, reject) => {
            rejectSave = reject;
          })
      )
      .mockResolvedValue(undefined);
    render(<BusinessRolesEditor value={[]} permissionRole={15} canEdit onSave={onSave} />);
    fireEvent.click(screen.getByRole("button", { name: key("edit") }));
    fireEvent.click(screen.getByRole("checkbox", { name: key("tester") }));
    fireEvent.click(screen.getByRole("button", { name: "repository_ui.save" }));
    expect((screen.getByRole("button", { name: "repository_ui.save" }) as HTMLButtonElement).disabled).toBe(true);
    rejectSave(new Error("offline"));
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect((screen.getByRole("checkbox", { name: key("tester") }) as HTMLInputElement).checked).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "repository_ui.save" }));
    await waitFor(() => expect(screen.queryByRole("checkbox")).toBeNull());
    expect(onSave).toHaveBeenCalledTimes(2);
  });

  it.each([
    [20, null],
    [5, "guest_hint"],
  ] as const)("shows only the relevant hint for role %s", (role, hint) => {
    render(<BusinessRolesEditor value={["developer"]} permissionRole={role} canEdit onSave={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: key("edit") }));
    if (hint) expect(screen.getByText(key(hint))).toBeTruthy();
    expect(screen.queryByText(key("admin_hint"))).toBeNull();
  });

  it("read-only members cannot open role editing", () => {
    render(<BusinessRolesEditor value={["tester"]} permissionRole={15} canEdit={false} onSave={vi.fn()} />);
    expect(screen.getByText(key("tester"))).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("has matching Chinese and English labels for all role controls", () => {
    expect(Object.keys(zh.repository_ui.business_roles).toSorted()).toEqual(
      Object.keys(en.repository_ui.business_roles).toSorted()
    );
    expect(zh.repository_ui.business_roles.legacy).toBe("沿用原权限");
    expect(en.repository_ui.business_roles.tester).toBe("Tester");
  });
});
