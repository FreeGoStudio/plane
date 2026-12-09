/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */
import { useState } from "react";
import { Button } from "@makeplane/propel/components/button";
import { useTranslation } from "@plane/i18n";
import type { TProjectBusinessRole } from "@plane/types";

const roles: TProjectBusinessRole[] = ["product_manager", "developer", "tester"];

export function BusinessRolesEditor({
  value,
  permissionRole,
  canEdit,
  onSave,
}: {
  value: TProjectBusinessRole[];
  permissionRole: number;
  canEdit: boolean;
  onSave: (roles: TProjectBusinessRole[]) => Promise<void>;
}) {
  const { t } = useTranslation();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(value);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  const label = value.length
    ? value.map((role) => t(`repository_ui.business_roles.${role}`)).join(" / ")
    : t("repository_ui.business_roles.legacy");
  const hint = permissionRole === 20 ? "admin_hint" : permissionRole === 5 ? "guest_hint" : "hint";

  async function save() {
    setSaving(true);
    setFailed(false);
    try {
      await onSave(draft);
      setEditing(false);
    } catch {
      setFailed(true);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="w-64 max-w-full space-y-2 text-body-sm-regular whitespace-normal">
      <p>{label}</p>
      {canEdit && !editing && (
        <Button
          size="sm"
          stretch="auto"
          variant="secondary"
          label={t("repository_ui.business_roles.edit")}
          onClick={() => {
            setDraft([...value]);
            setFailed(false);
            setEditing(true);
          }}
        />
      )}
      {editing && (
        <fieldset disabled={saving} className="space-y-2">
          <legend className="sr-only">{t("repository_ui.business_roles.title")}</legend>
          {roles.map((role) => (
            <label key={role} className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={draft.includes(role)}
                onChange={(e) => setDraft(e.target.checked ? [...draft, role] : draft.filter((item) => item !== role))}
              />
              {t(`repository_ui.business_roles.${role}`)}
            </label>
          ))}
          <p className="text-secondary">{t(`repository_ui.business_roles.${hint}`)}</p>
          <p className="text-secondary">{t("repository_ui.business_roles.clear_hint")}</p>
          {failed && <p role="alert">{t("repository_ui.failed")}</p>}
          <div className="flex gap-2">
            <Button
              size="sm"
              stretch="auto"
              variant="primary"
              label={t("repository_ui.save")}
              disabled={saving}
              onClick={() => void save()}
            />
            <Button
              size="sm"
              stretch="auto"
              variant="secondary"
              label={t("cancel")}
              disabled={saving}
              onClick={() => setEditing(false)}
            />
          </div>
        </fieldset>
      )}
    </div>
  );
}
