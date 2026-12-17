/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router";

const require = createRequire(import.meta.url);
const ts = require("typescript");

function loadComponent(file, data) {
  const output = {};
  const code = ts.transpileModule(readFileSync(new URL(file, import.meta.url), "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
  }).outputText;
  new Function("exports", "require", code)(output, (name) => {
    if (name === "@plane/i18n") return { useTranslation: () => ({ t: (key) => key }) };
    if (name === "@/services/repository.service") return { repositoryBase: () => "/api/" };
    if (name === "swr") return () => ({ data });
    if (name === "./assets") return loadComponent("./assets.tsx", data);
    if (name === "./reader.module.css" || name === "@plane/utils" || name === "@plane/blocks/toast") return {};
    if (name === "@makeplane/propel/icons")
      return { PagesOutline: () => null, ViewsOutline: () => null, LinkOutline: () => null };
    return require(name);
  });
  return output;
}
const location = { workspace: "company", project: "p" };
const doc = { path: "req/prd.md", sha: "a".repeat(40), repository: "r", adopted: true };
const row = { id: "i", identifier: "REQ-1", adopted: true, document: doc, prototypes: [] };
function widget(results) {
  const { WorkItemAssets } = loadComponent("./assets.tsx", { results });
  return renderToStaticMarkup(
    React.createElement(MemoryRouter, {}, React.createElement(WorkItemAssets, { ...location, issue: "i" }))
  );
}

test("ordinary items have no panel and unpublished requirements have no preview action", () => {
  assert.equal(widget([]), "");
  const html = widget([row]);
  assert.match(html, /requirements.unpublished/);
  assert.doesNotMatch(html, /requirements.app/);
  assert.match(html, /company\/projects\/p\/requirements\/i/);
});

test("published targets link to the app, Storybook and the existing review", () => {
  const html = widget([
    {
      ...row,
      prototypes: [{ target: "pos", app: "/app", storybook: "/story", review: "/decision", status: "pending" }],
    },
  ]);
  for (const path of ["/app", "/story", "/decision"]) assert.ok(html.includes('href="' + path + '"'));
  assert.match(html, /requirements.pending/);
  assert.equal(html.match(/aria-label="requirements.copy/g).length, 2);
});
function reader(commit) {
  const { Reader } = loadComponent("./reader.tsx", {
    path: doc.path,
    commit_sha: commit,
    source_url: "https://git.example/-/blob/abc/req/prd.md",
    content: "# Purchase\n\n| Name | Count |\n|---|---|\n| Bread | 2 |\n\n![cart](cart.png)\n\n<script>bad()</script>",
  });
  return renderToStaticMarkup(
    React.createElement(MemoryRouter, {}, React.createElement(Reader, { location, item: row, doc }))
  );
}
test("the reader only shows the selected file revision and renders safe GFM", () => {
  const html = reader(doc.sha);
  assert.match(html, /<table>/);
  assert.match(html, /raw\/abc\/req\/cart.png/);
  assert.doesNotMatch(html, /bad\(\)/);
  const other = reader("b".repeat(40));
  assert.match(other, /requirements.read_error/);
  assert.doesNotMatch(other, /Purchase/);
});
