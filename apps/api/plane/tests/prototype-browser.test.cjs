// Copyright (c) 2023-present Plane Software, Inc. and contributors
// SPDX-License-Identifier: AGPL-3.0-only
// See the LICENSE file for details.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { verify } = require("../singularity/prototype-browser.cjs");

async function fixture(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "prototype-browser-test-"));
  t.after(async () => {
    const resolved = path.resolve(root);
    assert.equal(path.dirname(resolved), path.resolve(os.tmpdir()));
    assert.ok(path.basename(resolved).startsWith("prototype-browser-test-"));
    await fs.rm(resolved, { recursive: true });
  });
  await fs.writeFile(
    path.join(root, "project.config.json"),
    JSON.stringify({ targets: [{ output: "app", storybook: { output: "stories" } }] })
  );
  await Promise.all(
    ["app", "stories"].map(async (output) => {
      await fs.mkdir(path.join(root, output));
      await fs.writeFile(path.join(root, output, "index.html"), "<html><body>Preview</body></html>");
    })
  );
  await fs.writeFile(
    path.join(root, "stories/index.json"),
    JSON.stringify({ entries: { example: { id: "example", type: "story" } } })
  );
  await fs.writeFile(
    path.join(root, "stories/iframe.html"),
    '<html><body class="sb-show-main"><div id="storybook-root"><main>Rendered</main></div></body></html>'
  );
  return root;
}

test("valid complete output renders with real Chromium", async (t) => {
  const result = await verify(await fixture(t));
  assert.equal(result.passed, true);
  assert.equal(result.checked, 3);
});
test("missing JavaScript cannot pass validation", async (t) => {
  const root = await fixture(t);
  await fs.writeFile(path.join(root, "app/index.html"), '<script src="missing.js"></script>');
  await assert.rejects(verify(root), /browser validation failed/);
});
test("runtime JavaScript errors cannot pass validation", async (t) => {
  const root = await fixture(t);
  await fs.writeFile(path.join(root, "app/index.html"), '<script>throw new Error("broken")</script>');
  await assert.rejects(verify(root), /browser validation failed/);
});
test("missing story iframe cannot pass validation", async (t) => {
  const root = await fixture(t);
  await fs.unlink(path.join(root, "stories/iframe.html"));
  await assert.rejects(verify(root), /entry failed|ERR_HTTP_RESPONSE_CODE_FAILURE/);
});
