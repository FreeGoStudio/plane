/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */
import { useState } from "react";
import { Link, useParams } from "react-router";
import { useTranslation } from "@plane/i18n";
import { actionClass, AssetRows, projectPath, useAssets } from "@/components/requirements/assets";
import { Reader } from "@/components/requirements/reader";

export default function RequirementsPage() {
  const { workspaceSlug: workspace = "", projectId: project = "", requirementId } = useParams();
  const location = { workspace, project };
  const base = projectPath(location);
  const { data, error, mutate } = useAssets(location, requirementId);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("all");
  const { t } = useTranslation();
  const items = data?.results.filter(
    (row) =>
      (row.identifier + " " + row.name).toLowerCase().includes(query.trim().toLowerCase()) &&
      (filter === "all" ||
        (filter === "published" && row.prototypes.length > 0) ||
        (filter === "unpublished" && !row.prototypes.length && !row.preview_error) ||
        row.prototypes.some((p) => p.status === filter))
  );
  const first = data?.results[0];
  return (
    <div className="h-full min-h-0 w-full overflow-y-auto bg-surface-1 text-primary">
      <div className="mx-auto max-w-6xl px-4 py-6 sm:px-8">
        <header className="mb-5 flex flex-wrap items-center justify-between gap-3">
          {requirementId ? (
            <Link className={actionClass} to={base}>
              ← {t("requirements.title")}
            </Link>
          ) : (
            <h1 className="text-xl font-semibold">{t("requirements.title")}</h1>
          )}
          {!requirementId && (
            <div className="text-sm flex max-w-full flex-wrap items-center gap-2">
              <input
                type="search"
                className="min-w-0 rounded-md border border-subtle bg-surface-1 px-3 py-2"
                placeholder={t("requirements.search")}
                aria-label={t("requirements.search")}
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
              <select
                className="rounded-md border border-subtle bg-surface-1 px-2 py-2"
                aria-label={t("requirements.filter")}
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
              >
                {["all", "published", "unpublished", "pending", "approved", "changes_requested"].map((k) => (
                  <option key={k} value={k}>
                    {t("requirements." + k)}
                  </option>
                ))}
              </select>
            </div>
          )}
        </header>
        {error ? (
          <p role="alert">
            {t("requirements.load_error")}{" "}
            <button type="button" onClick={() => void mutate()} className={actionClass}>
              {t("requirements.retry")}
            </button>
          </p>
        ) : !data ? (
          <p role="status">{t("requirements.loading")}</p>
        ) : requirementId ? (
          first?.document ? (
            <Reader key={first.id} location={location} item={first} doc={first.document} />
          ) : (
            <p>{t("requirements.unavailable")}</p>
          )
        ) : !items?.length ? (
          <p className="py-12 text-center text-secondary">
            {t(data.results.length ? "requirements.no_match" : "requirements.empty")}
          </p>
        ) : (
          <ul className="divide-y divide-subtle border-y border-subtle">
            {items.map((item) => (
              <li key={item.id} className="py-5">
                <h2 className="text-base mb-3 font-medium break-words">
                  <Link to={`/${workspace}/browse/${item.identifier}`} className="hover:underline">
                    <span className="text-sm mr-3 text-secondary">{item.identifier}</span>
                    {item.name}
                  </Link>
                </h2>
                <AssetRows item={item} base={base} />
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}
