/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import useSWR from "swr";
import { useTranslation } from "@plane/i18n";
import { repositoryBase, repositoryService, type RepositoryContent } from "@/services/repository.service";
import { actionClass, CopyLink, projectPath, type LocationProps, type Requirement } from "./assets";
import styles from "./reader.module.css";

function resolveUrl(value: string | undefined, source: string) {
  if (!value) return;
  try {
    const url = new URL(value, source);
    if (url.protocol === "https:" || url.protocol === "http:") return url.href;
  } catch {
    return;
  }
}

function Markdown({ file }: { file: RepositoryContent }) {
  const { t } = useTranslation();
  const root = useRef<HTMLElement>(null);
  const [sections, setSections] = useState<{ id: string; title: string; heading: HTMLElement }[]>([]);
  useEffect(() => {
    const nodes = root.current?.querySelectorAll<HTMLElement>("h1,h2,h3");
    setSections(
      Array.from(nodes ?? [], (heading, position) => ({ id: "section-" + position, title: heading.innerText, heading }))
    );
  }, [file.content]);
  return (
    <div className="flex min-w-0 flex-col gap-6 lg:flex-row">
      {sections.length > 1 && (
        <nav
          className="text-sm max-h-52 overflow-y-auto lg:sticky lg:top-6 lg:max-h-[80vh] lg:w-56 lg:shrink-0"
          aria-label={t("requirements.toc")}
        >
          <h2 className="mb-2 font-semibold">{t("requirements.toc")}</h2>
          {sections.map(({ id, title, heading }) => (
            <button
              key={id}
              type="button"
              className={
                "block w-full truncate py-1.5 text-left text-secondary hover:text-primary " +
                (heading.tagName === "H3" ? "pl-4" : "")
              }
              title={title}
              onClick={() => heading.scrollIntoView({ block: "start" })}
            >
              {title}
            </button>
          ))}
        </nav>
      )}
      <article ref={root} className={styles["requirement-document"] + " min-w-0 flex-1"}>
        <ReactMarkdown
          remarkPlugins={[remarkGfm]}
          skipHtml
          components={{
            table: ({ children }) => (
              <div className="overflow-x-auto">
                <table>{children}</table>
              </div>
            ),
            a: ({ href, children }) => (
              <a target="_blank" rel="noopener noreferrer" href={resolveUrl(href, file.source_url)}>
                {children}
              </a>
            ),
            img: ({ src, alt }) => (
              <img
                loading="lazy"
                referrerPolicy="no-referrer"
                src={resolveUrl(
                  typeof src === "string" ? src : undefined,
                  file.source_url.replace("/-/blob/", "/-/raw/")
                )}
                alt={alt ?? ""}
              />
            ),
          }}
        >
          {file.content}
        </ReactMarkdown>
      </article>
    </div>
  );
}

export function Reader({
  location,
  item,
  doc,
}: {
  location: LocationProps;
  item: Requirement;
  doc: NonNullable<Requirement["document"]>;
}) {
  const { t } = useTranslation();
  const { workspace, project } = location;
  const params = new URLSearchParams({ path: doc.path, ref: doc.sha });
  const path = repositoryBase(workspace, project) + `repositories/${doc.repository}/file/?${params}`;
  const { data, error, mutate } = useSWR(path, (url: string) => repositoryService.read<RepositoryContent>(url), {
    shouldRetryOnError: false,
  });
  const valid = data?.commit_sha === doc.sha && data.path === doc.path && data.content?.trim();
  return (
    <>
      <div className="text-sm mb-6 flex flex-wrap items-center gap-3 border-b border-subtle pb-4 text-secondary">
        <Link className={actionClass} to={`/${workspace}/browse/${item.identifier}`}>
          {item.identifier}
        </Link>
        <span>{t(doc.adopted ? "requirements.adopted" : "requirements.draft")}</span>
        <code title={doc.sha}>{doc.sha.slice(0, 12)}</code>
        <CopyLink href={projectPath(location) + "/" + item.id} label={item.identifier + " PRD"} />
        {!error && data && valid && (
          <a className={actionClass} href={data.source_url} target="_blank" rel="noopener noreferrer">
            {t("requirements.source")}
          </a>
        )}
      </div>
      {error || (data && !valid) ? (
        <div role="alert" className="space-y-3">
          <p>{t("requirements.read_error")}</p>
          <button className={actionClass + " mr-4"} type="button" onClick={() => void mutate()}>
            {t("requirements.retry")}
          </button>
          <Link
            className={actionClass}
            to={`/${workspace}/settings/projects/${project}/repositories/?section=documentation`}
          >
            {t("requirements.access")}
          </Link>
        </div>
      ) : data ? (
        <Markdown file={data} />
      ) : (
        <p role="status">{t("requirements.loading")}</p>
      )}
    </>
  );
}
