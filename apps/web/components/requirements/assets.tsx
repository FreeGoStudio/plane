/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */
import useSWR from "swr";
import { Link } from "react-router";
import { LinkOutline, PagesOutline, ViewsOutline } from "@makeplane/propel/icons";
import { useTranslation } from "@plane/i18n";
import { copyUrlToClipboard } from "@plane/utils";
import { setToast } from "@plane/blocks/toast";
import { repositoryBase, repositoryService } from "@/services/repository.service";

export type LocationProps = { workspace: string; project: string };
type Preview = {
  target: string;
  app: string;
  storybook: string;
  review?: string;
  status?: "approved" | "changes_requested" | "pending";
};
export type Requirement = {
  id: string;
  identifier: string;
  name: string;
  adopted: boolean;
  document: { sha: string; path: string; repository: string; adopted: boolean } | null;
  prototypes: Preview[];
  preview_error?: boolean;
};

export const projectPath = ({ workspace, project }: LocationProps) => `/${workspace}/projects/${project}/requirements`;

export function useAssets({ workspace, project }: LocationProps, issue?: string) {
  return useSWR(
    repositoryBase(workspace, project) + "requirements/" + (issue ? issue + "/" : ""),
    (url: string) => repositoryService.read<{ results: Requirement[] }>(url),
    { shouldRetryOnError: false }
  );
}

export function CopyLink({ href, label }: { href: string; label: string }) {
  const { t } = useTranslation();
  const title = t("requirements.copy") + " · " + label;
  const copy = async () => {
    try {
      await copyUrlToClipboard(href);
      setToast({ type: "success", title: t("requirements.copied"), message: label });
    } catch {
      setToast({ type: "error", title: t("requirements.copy_failed"), message: label });
    }
  };
  return (
    <button
      type="button"
      title={title}
      aria-label={title}
      className="shrink-0 rounded p-1 text-tertiary hover:bg-layer-2 hover:text-primary"
      onClick={() => void copy()}
    >
      <LinkOutline className="size-4" />
    </button>
  );
}

export const actionClass = "font-medium text-accent-primary hover:underline";
export function AssetRows({ item, base }: { item: Requirement; base: string }) {
  const { t } = useTranslation();
  const doc = base + "/" + item.id;
  const read = t(item.adopted ? "requirements.read" : "requirements.read_draft");
  return (
    <div className="text-sm space-y-2">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <PagesOutline className="size-4 shrink-0 text-tertiary" />
        {item.document ? (
          <>
            <span className="inline-flex items-center gap-1">
              <Link to={doc} className={actionClass}>
                {read}
              </Link>
              <CopyLink href={doc} label={read} />
            </span>
            <span className="text-xs text-secondary">
              {t(item.adopted ? "requirements.adopted" : "requirements.draft")}
            </span>
            <code className="text-xs text-tertiary" title={item.document.sha}>
              {item.document.sha.slice(0, 8)}
            </code>
          </>
        ) : (
          <span className="text-tertiary">{t("requirements.unavailable")}</span>
        )}
      </div>
      {item.prototypes.map((p) => (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1" key={p.target}>
          <ViewsOutline className="size-4 shrink-0 text-tertiary" />
          <span className="inline-flex items-center gap-1">
            <a className={actionClass} target="_blank" rel="noopener noreferrer" href={p.app}>
              {t("requirements.app")}
            </a>
            <CopyLink href={p.app} label={t("requirements.app") + " · " + p.target} />
          </span>
          <a className={actionClass} target="_blank" rel="noopener noreferrer" href={p.storybook}>
            Storybook
          </a>
          {p.review && (
            <a className={actionClass} href={p.review} target="_blank" rel="noopener noreferrer">
              {t("requirements.review")}
            </a>
          )}
          <span className="text-xs text-secondary">
            {t("requirements.published")}
            {p.status && " · " + t("requirements." + p.status)}
          </span>
          <span className="text-xs break-all text-tertiary">{p.target}</span>
        </div>
      ))}
      {(item.preview_error || !item.prototypes.length) && (
        <div className="flex items-center gap-3 text-tertiary">
          <ViewsOutline className="size-4" />
          {t(item.preview_error ? "requirements.preview_error" : "requirements.unpublished")}
        </div>
      )}
    </div>
  );
}

export function WorkItemAssets(props: LocationProps & { issue: string }) {
  const { data, error, mutate } = useAssets(props, props.issue);
  const { t } = useTranslation();
  const item = data?.results[0];
  if (error)
    return (
      <button type="button" className="text-sm text-secondary" onClick={() => void mutate()}>
        {t("requirements.load_error")} {t("requirements.retry")}
      </button>
    );
  if (!item) return null;
  const base = projectPath(props);
  return (
    <section className="my-3 rounded-lg border border-subtle p-4">
      <h3 className="text-sm mb-3 font-semibold">
        <Link to={base} className="hover:underline">
          {t("requirements.title")}
        </Link>
      </h3>
      <AssetRows item={item} base={base} />
    </section>
  );
}
