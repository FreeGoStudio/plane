// Copyright (c) 2023-present Plane Software, Inc. and contributors
// SPDX-License-Identifier: AGPL-3.0-only
// See the LICENSE file for details.
/* eslint-disable no-await-in-loop -- One browser page visits candidates serially within the single build slot. */

// Trusted validator runs in a separate, network-disabled container with read-only
// candidate files and no control credentials. Never execute a candidate test script.
const fs = require("node:fs/promises");
const path = require("node:path");
const http = require("node:http");
const { chromium } = require(
  process.env.PROTOTYPE_PLAYWRIGHT_MODULE || "/opt/prototype-validator/node_modules/playwright"
);

async function verify(root) {
  root = await fs.realpath(root);
  const config = JSON.parse(await fs.readFile(path.join(root, "project.config.json"), "utf8"));
  const outputs = config.targets.flatMap((t) => [t.output, t.storybook.output]);
  outputs.push("packages/prototype-player/dist");
  if (
    outputs.some(
      (p) => typeof p !== "string" || p.split("/").some((x) => !x || x === "." || x === "..") || /[\\:%?#]/.test(p)
    )
  )
    throw new Error("invalid output path");
  const mime = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".woff2": "font/woff2",
  };
  const server = http.createServer(async (req, res) => {
    try {
      let name = decodeURIComponent(new URL(req.url, "http://localhost").pathname).slice(1);
      if (name.endsWith("/")) name += "index.html";
      if (!outputs.some((output) => name.startsWith(output + "/"))) throw new Error("outside output");
      const file = await fs.realpath(path.join(root, name));
      if (!file.startsWith(root + path.sep)) throw new Error("outside root");
      const body = await fs.readFile(file);
      res.writeHead(200, { "Content-Type": mime[path.extname(file)] || "application/octet-stream" });
      res.end(body);
    } catch {
      res.writeHead(404);
      res.end();
    }
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  let browser;
  const errors = [];
  let checked = 0;
  try {
    const origin = `http://127.0.0.1:${server.address().port}`;
    browser = await chromium.launch({
      headless: true,
      executablePath: process.env.PROTOTYPE_CHROMIUM || "/usr/bin/chromium",
      args: ["--no-sandbox"],
    });
    const context = await browser.newContext({ serviceWorkers: "block" });
    await context.route("**/*", (route) => {
      const url = route.request().url();
      if (url.startsWith(origin + "/") || url.startsWith("data:") || url.startsWith("blob:")) return route.continue();
      errors.push("external_request");
      return route.abort();
    });
    const page = await context.newPage();
    page.on("pageerror", () => errors.push("page_error"));
    page.on("requestfailed", (request) => {
      if (!request.url().endsWith("/favicon.ico")) errors.push("request_failed");
    });
    page.on("response", (response) => {
      if (response.status() >= 400 && !response.url().endsWith("/favicon.ico")) errors.push("resource_http_error");
    });
    async function load(relative, storyType) {
      const response = await page.goto(origin + "/" + relative, { waitUntil: "networkidle", timeout: 30000 });
      if (!response || response.status() !== 200) throw new Error("entry failed");
      if (storyType) {
        await page.waitForFunction(
          (type) => {
            const rendered = document.querySelector(type === "docs" ? "#storybook-docs" : "#storybook-root");
            return document.body.classList.contains("sb-show-main") && rendered && rendered.childElementCount > 0;
          },
          storyType,
          { timeout: 15000 }
        );
      }
      if (errors.length) throw new Error("browser validation failed: " + [...new Set(errors)].join(","));
      checked++;
      if (checked % 10 === 0) console.error(`Verified ${checked} entries`);
    }
    for (const target of config.targets) {
      await load(target.output + "/index.html");
      await load(target.storybook.output + "/index.html");
      const index = JSON.parse(await fs.readFile(path.join(root, target.storybook.output, "index.json"), "utf8"));
      const entries = Object.values(index.entries || {});
      if (!entries.length) throw new Error("empty story index");
      for (const entry of entries) {
        if (!entry.id || !["story", "docs"].includes(entry.type)) throw new Error("invalid story entry");
        await load(
          target.storybook.output + "/iframe.html?id=" + encodeURIComponent(entry.id) + "&viewMode=" + entry.type,
          entry.type
        );
      }
    }
    return { passed: true, checked, browser: browser.version() };
  } finally {
    await browser?.close();
    await new Promise((resolve) => server.close(resolve));
  }
}

if (require.main === module)
  verify(process.argv[2])
    .then((result) => console.log(JSON.stringify(result)))
    .catch((error) => {
      console.error(error.message);
      process.exitCode = 1;
    });
module.exports = { verify };
