// Copyright (c) 2023-present Plane Software, Inc. and contributors
// SPDX-License-Identifier: AGPL-3.0-only
// See the LICENSE file for details.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { randomBytes } from "node:crypto";
import { Vault, canonical, Cipher } from "../src/vault.js";
import { Plane, PlaneError, invoke, type Transport } from "../src/core.js";
import { createGateway, tools } from "../src/main.js";
const id = "11111111-1111-4111-8111-111111111111",
  decision = "22222222-2222-4222-8222-222222222222";

test("WBS updates forward versioned analysis and explicit per-task decisions", async () => {
  const f = fixture();
  const base = { workspace: "test", project_id: id, item_id: decision };
  await invoke(f.plane, "bearer", "start_wbs", {
    ...base,
    mode: "update",
    confirmed: true,
    expected_updated_at: "2026-11-23T00:00:00Z",
    idempotency_key: "update-123",
  });
  assert.equal(JSON.parse(f.calls.at(-1)!.body!).mode, "update");
  await invoke(f.plane, "bearer", "start_wbs", {
    ...base,
    mode: "regenerate",
    confirmed: true,
    expected_updated_at: "2026-11-23T00:00:00Z",
    idempotency_key: "regenerate-123",
  });
  assert.equal(JSON.parse(f.calls.at(-1)!.body!).mode, "regenerate");
  await invoke(f.plane, "bearer", "review_wbs", {
    ...base,
    run_id: id,
    result_digest: "a".repeat(64),
    decision: "approve",
    source_confirmed: true,
    choices: { T1: "append" },
  });
  const body = JSON.parse(f.calls.at(-1)!.body!);
  assert.deepEqual(body.choices, { T1: "append" });
  assert.equal(body.source_confirmed, true);
  f.vault.close();
});

test("document reviews bind exact versions and cannot forge human overrides", async () => {
  const f = fixture();
  const base = { workspace: "test", project_id: id, item_id: decision };
  await invoke(f.plane, "bearer", "configure_requirement_review", {
    ...base,
    draft_branch: "draft/POS-1",
    adopted_branch: "POS-1",
    paths: ["requirements/req1"],
    expected_revision: 0,
  });
  assert.match(f.calls.at(-1)!.url.pathname, /requirement-review\/configure\/$/);
  await invoke(f.plane, "bearer", "get_requirement_review", { ...base, source_sha: "a".repeat(40), offset: 20 });
  assert.equal(f.calls.at(-1)!.url.searchParams.get("source_sha"), "a".repeat(40));
  assert.equal(f.calls.at(-1)!.url.searchParams.get("offset"), "20");
  const adopt = { ...base, run_id: id, target_sha: "b".repeat(40), idempotency_key: "adopt-12345" };
  await assert.rejects(invoke(f.plane, "bearer", "adopt_requirement_revision", { ...adopt, override: true }));
  await invoke(f.plane, "bearer", "adopt_requirement_revision", adopt);
  assert.equal(JSON.parse(f.calls.at(-1)!.body!).target_sha, "b".repeat(40));
  f.vault.close();
});
function fixture() {
  const path = join(mkdtempSync(join(tmpdir(), "singularity-ts-")), "vault.sqlite"),
    key = randomBytes(32).toString("base64url"),
    vault = new Vault(path, key);
  const state = { actor: "alice", revoked: false, status: 200, ambiguous: false, fail: false };
  const calls: { url: URL; method: string; headers: Record<string, string>; body?: string }[] = [];
  const send: Transport = async (url, method, headers, body) => {
    calls.push({ url, method, headers, body });
    if (url.pathname.endsWith("exchange/"))
      return {
        status: state.revoked ? 401 : 200,
        data: {
          connection_id: state.actor,
          subject: state.actor,
          scope: "projects:read workitems:read workitems:write capabilities:read",
          expires_at: Date.now() / 1000 + 600,
          access_token: "downstream-test",
          expires_in: 300,
        },
      };
    if (state.fail) throw new Error("upstream secret must not leak");
    if (state.status !== 200) return { status: state.status, data: { secret: "upstream secret must not leak" } };
    const project = { id, workspace: "test", name: "POS", identifier: "POS" };
    if (url.pathname.endsWith("projects/"))
      return { status: 200, data: { results: state.ambiguous ? [project, project] : [project], next_offset: null } };
    if (url.pathname.endsWith("prepare/")) return { status: 202, data: { decision_id: decision } };
    return { status: 200, data: { id, status: method === "POST" ? "created" : "read" } };
  };
  const plane = new Plane("https://plane.test", "exchange-test", vault, send);
  return { path, key, vault, state, calls, plane };
}
const prepare = {
  intent: "prepare_create",
  project_ref: "POS",
  title: "讨论 😀",
  description_markdown: "Private discussion",
  workspace: "test",
};
test("module assignment uses native routes, IDs and pagination without deleting work items", async () => {
  const f = fixture();
  const base = { workspace: "test", project_id: id, module_id: decision };
  await invoke(f.plane, "bearer", "list_project_modules", {
    workspace: "test",
    project_id: id,
    query: { per_page: 10 },
  });
  assert.equal(f.calls.at(-1)!.url.pathname, `/api/v1/workspaces/test/projects/${id}/modules/`);
  assert.equal(f.calls.at(-1)!.url.searchParams.get("per_page"), "10");
  await invoke(f.plane, "bearer", "list_module_work_items", { ...base, query: { cursor: "1:0:0" } });
  const path = `/api/v1/workspaces/test/projects/${id}/modules/${decision}/module-issues/`;
  assert.equal(f.calls.at(-1)!.url.pathname, path);
  assert.equal(f.calls.at(-1)!.url.searchParams.get("cursor"), "1:0:0");
  await invoke(f.plane, "bearer", "assign_module_work_items", { ...base, item_ids: [id, decision] });
  assert.equal(f.calls.at(-1)!.method, "POST");
  assert.equal(f.calls.at(-1)!.url.pathname, path);
  assert.deepEqual(JSON.parse(f.calls.at(-1)!.body!), { issues: [id, decision] });
  assert.equal(f.calls.at(-1)!.headers.Authorization, "Bearer downstream-test");
  await invoke(f.plane, "bearer", "remove_module_work_item", { ...base, item_id: id });
  assert.equal(f.calls.at(-1)!.method, "DELETE");
  assert.equal(f.calls.at(-1)!.url.pathname, path + id + "/");
  await Promise.all(
    [[], ["invalid"]].map((item_ids) =>
      assert.rejects(invoke(f.plane, "bearer", "assign_module_work_items", { ...base, item_ids }))
    )
  );
  f.state.status = 403;
  await assert.rejects(
    invoke(f.plane, "bearer", "assign_module_work_items", { ...base, item_ids: [id] }),
    (error: unknown) => error instanceof PlaneError && error.status === 403
  );
  f.state.fail = true;
  await assert.rejects(
    invoke(f.plane, "bearer", "assign_module_work_items", { ...base, item_ids: [id] }),
    (error: unknown) =>
      error instanceof PlaneError && error.code === "outcome_unknown_check_module_work_items_before_retry"
  );
  f.vault.close();
});
test("module creation forwards fields and preserves native errors without blind retries", async () => {
  const f = fixture();
  const base = { workspace: "test", project_id: id };
  const fields = {
    name: "Delivery",
    description: "Scope",
    members: [decision],
    lead: id,
    start_date: "2026-11-18",
    target_date: null,
    status: "planned",
  };
  await invoke(f.plane, "bearer", "create_module", { ...base, fields });
  assert.equal(f.calls.at(-1)!.method, "POST");
  assert.equal(f.calls.at(-1)!.url.pathname, `/api/v1/workspaces/test/projects/${id}/modules/`);
  assert.deepEqual(JSON.parse(f.calls.at(-1)!.body!), fields);
  await assert.rejects(invoke(f.plane, "bearer", "create_module", { ...base, fields: {} }));
  await assert.rejects(invoke(f.plane, "bearer", "create_module", { ...base, fields: { name: "" } }));
  f.state.status = 403;
  await assert.rejects(
    invoke(f.plane, "bearer", "create_module", { ...base, fields }),
    (error: unknown) => error instanceof PlaneError && error.status === 403
  );
  f.state.fail = true;
  await assert.rejects(
    invoke(f.plane, "bearer", "create_module", { ...base, fields }),
    (error: unknown) =>
      error instanceof PlaneError && error.code === "outcome_unknown_check_project_modules_before_retry"
  );
  f.vault.close();
});
test("module update and delete preserve PATCH semantics and native failures", async () => {
  const f = fixture();
  const base = { workspace: "test", project_id: id, module_id: decision };
  const fields = { description: "Updated", target_date: null, members: [] };
  await invoke(f.plane, "bearer", "update_module", { ...base, fields });
  assert.equal(f.calls.at(-1)!.method, "PATCH");
  assert.equal(f.calls.at(-1)!.url.pathname, `/api/v1/workspaces/test/projects/${id}/modules/${decision}/`);
  assert.deepEqual(JSON.parse(f.calls.at(-1)!.body!), fields);
  await invoke(f.plane, "bearer", "delete_module", base);
  assert.equal(f.calls.at(-1)!.method, "DELETE");
  assert.equal(f.calls.at(-1)!.body, undefined);
  await assert.rejects(invoke(f.plane, "bearer", "delete_module", { ...base, module_id: "bad" }));
  for (const status of [400, 403, 404]) {
    f.state.status = status;
    // Each native failure must remain a failure, including repeated deletion.
    // eslint-disable-next-line no-await-in-loop
    await assert.rejects(
      invoke(f.plane, "bearer", "delete_module", base),
      (error: unknown) => error instanceof PlaneError && error.status === status
    );
  }
  f.state.fail = true;
  await assert.rejects(
    invoke(f.plane, "bearer", "update_module", { ...base, fields }),
    (error: unknown) =>
      error instanceof PlaneError && error.code === "outcome_unknown_check_project_modules_before_retry"
  );
  f.vault.close();
});
test("native and repository tools with no secret/user/admin parameters", () => {
  assert.equal(tools.length, 32);
  for (const tool of tools) {
    assert.doesNotMatch(JSON.stringify(tool.inputSchema), /user_id|access_token|password/);
  }
  assert(tools.some((t) => t.name === "delete_work_item"));
});
test("repository reads return a safe authorization link and retry after connection", async () => {
  const f = fixture();
  let connected = false;
  const send: Transport = async (url, method, headers, body) => {
    if (url.pathname.includes("/ai-repositories/"))
      return connected
        ? { status: 200, data: { content: "README", commit_sha: "a".repeat(40) } }
        : {
            status: 403,
            data: {
              error: "repository_authorization_required",
              status: "authorization_required",
              authorization_url: `https://plane.test/test/settings/projects/${id}/repositories/?repository=${decision}`,
              message: "Connect in Plane, then retry",
            },
          };
    return f.plane.send(url, method, headers, body);
  };
  const plane = new Plane("https://internal.test", "test", f.vault, send, "https://plane.test");
  const args = { project_ref: "POS", repository_id: decision, operation: "file", path: "README.md" };
  const challenge = await invoke(plane, "bearer", "read_project_repository", args);
  assert.equal(challenge.status, "authorization_required");
  assert.match(String(challenge.authorization_url), /https:\/\/plane.test\//);
  connected = true;
  assert.equal((await invoke(plane, "bearer", "read_project_repository", args)).content, "README");
  f.vault.close();
});
test("repository permission and network failures do not trigger login", async () => {
  const f = fixture();
  for (const error of ["upstream_access_denied", "upstream_unavailable", "upstream_rate_limited"]) {
    const send: Transport = async (url, method, headers, body) =>
      url.pathname.includes("/ai-repositories/")
        ? { status: 403, data: { error, secret: "never return" } }
        : f.plane.send(url, method, headers, body);
    const plane = new Plane("https://plane.test", "test", f.vault, send);
    // Independent failures share the fixture but never authorize a different identity.
    assert.deepEqual(
      // eslint-disable-next-line no-await-in-loop
      await invoke(plane, "bearer", "read_project_repository", {
        project_ref: "POS",
        repository_id: decision,
        operation: "tree",
      }),
      { status: "read_failed", error }
    );
  }
  f.vault.close();
});
test("old Plane grants explain required consent without suggesting repository login", async () => {
  const f = fixture();
  const send: Transport = async (url, method, headers, body) =>
    url.pathname.includes("/ai-repositories/")
      ? { status: 403, data: { error: "repository_scope_required" } }
      : f.plane.send(url, method, headers, body);
  const result = await invoke(
    new Plane("https://plane.test", "test", f.vault, send),
    "bearer",
    "list_project_repositories",
    { project_ref: "POS" }
  );
  assert.equal(result.status, "plane_authorization_required");
  assert.equal(result.required_scope, "repositories:read");
  assert.equal(result.authorization_url, undefined);
  f.vault.close();
});
test("bound repository reads return a safe authorization link and retry after connection", async () => {
  const f = fixture();
  let connected = false;
  const send: Transport = async (url, method, headers, body) => {
    if (url.pathname.includes("/ai-bound-repositories/"))
      return connected
        ? { status: 200, data: { content: "README", commit_sha: "a".repeat(40) } }
        : {
            status: 403,
            data: {
              error: "repository_authorization_required",
              status: "authorization_required",
              authorization_url: `https://plane.test/test/settings/projects/${id}/repositories/?repository=${decision}`,
              message: "Connect in Plane, then retry",
            },
          };
    return f.plane.send(url, method, headers, body);
  };
  const plane = new Plane("https://internal.test", "test", f.vault, send, "https://plane.test");
  const args = { project_ref: "POS", role: "documentation", operation: "file", path: "README.md" };
  const challenge = await invoke(plane, "bearer", "read_bound_project_repository", args);
  assert.equal(challenge.status, "authorization_required");
  assert.match(String(challenge.authorization_url), /https:\/\/plane.test\//);
  connected = true;
  assert.equal((await invoke(plane, "bearer", "read_bound_project_repository", args)).content, "README");
  f.vault.close();
});
test("repository address mismatch explains deployment configuration without leaking upstream details", async () => {
  const f = fixture();
  const send: Transport = async (url, method, headers, body) =>
    /\/ai-(?:bound-)?repositories\//.test(url.pathname)
      ? { status: 403, data: { error: "address_not_allowed", secret: "never return", address: "private address" } }
      : f.plane.send(url, method, headers, body);
  const plane = new Plane("https://plane.test", "test", f.vault, send);
  for (const path of [
    `projects/${id}/ai-repositories/${decision}/tree/`,
    `projects/${id}/ai-bound-repositories/documentation/file/`,
  ]) {
    // eslint-disable-next-line no-await-in-loop
    const result = await plane.request("bearer", "GET", path);
    assert.equal(result.status, "read_failed");
    assert.equal(result.error, "address_not_allowed");
    assert.match(String(result.message), /deployment network configuration/);
    assert.equal(result.authorization_url, undefined);
    assert.equal(result.secret, undefined);
    assert.equal(result.address, undefined);
  }
  f.vault.close();
});

test("bound repository permission and network failures do not trigger login", async () => {
  const f = fixture();
  for (const error of ["upstream_access_denied", "upstream_unavailable", "upstream_rate_limited"]) {
    const send: Transport = async (url, method, headers, body) =>
      url.pathname.includes("/ai-bound-repositories/")
        ? { status: 403, data: { error, secret: "never return" } }
        : f.plane.send(url, method, headers, body);
    const plane = new Plane("https://plane.test", "test", f.vault, send);
    // Independent failures share the fixture but never authorize a different identity.
    assert.deepEqual(
      // eslint-disable-next-line no-await-in-loop
      await invoke(plane, "bearer", "read_bound_project_repository", {
        project_ref: "POS",
        role: "documentation",
        operation: "tree",
      }),
      { status: "read_failed", error }
    );
  }
  f.vault.close();
});
test("bound repository grants explain required consent without suggesting repository login", async () => {
  const f = fixture();
  const send: Transport = async (url, method, headers, body) =>
    url.pathname.includes("/ai-bound-repositories/")
      ? { status: 403, data: { error: "repository_scope_required" } }
      : f.plane.send(url, method, headers, body);
  const result = await invoke(
    new Plane("https://plane.test", "test", f.vault, send),
    "bearer",
    "resolve_project_repository",
    { project_ref: "POS", role: "prototype" }
  );
  assert.equal(result.status, "plane_authorization_required");
  assert.equal(result.required_scope, "repositories:read");
  assert.equal(result.authorization_url, undefined);
  f.vault.close();
});
test("prepare persists encrypted, retries across restart and binds connection", async () => {
  const f = fixture();
  const result = await invoke(f.plane, "test-bearer", "save_discussion_result", prepare);
  assert.equal(result.decision_id, decision);
  assert.equal(f.calls.filter((c) => c.method === "POST" && !c.url.pathname.includes("exchange")).length, 1);
  assert(!readFileSync(f.path).includes(Buffer.from("Private discussion")));
  f.vault.close();
  const restored = new Vault(f.path, f.key);
  assert.equal(
    restored.prepared("alice", {
      path: `workspaces/test/projects/${id}/work-items/`,
      payload: { append: true, title: prepare.title, description_markdown: prepare.description_markdown },
      prepared_by: "plane",
    }),
    decision
  );
  assert.throws(() => restored.decision("bob", decision));
  restored.close();
});
test("commit always reauthorizes; revocation cannot use stored data", async () => {
  const f = fixture();
  await invoke(f.plane, "bearer", "save_discussion_result", prepare);
  await invoke(f.plane, "bearer", "save_discussion_result", { intent: "commit", decision_id: decision });
  const call = f.calls.find((c) => c.method === "POST" && c.url.pathname.endsWith("work-items/"));
  assert.equal(call?.headers.Authorization, "Bearer downstream-test");
  assert(!call?.body?.includes("bearer"));
  f.state.revoked = true;
  await assert.rejects(
    () => invoke(f.plane, "bearer", "save_discussion_result", { intent: "commit", decision_id: decision }),
    PlaneError
  );
  f.vault.close();
});
test("ambiguous projects do not prepare or write", async () => {
  const f = fixture();
  f.state.ambiguous = true;
  assert.equal((await invoke(f.plane, "x", "save_discussion_result", prepare)).status, "ambiguous");
  assert(!f.calls.some((c) => c.url.pathname.endsWith("prepare/")));
  f.vault.close();
});
test("forged identities, arbitrary IDs and missing update versions rejected", async () => {
  const f = fixture();
  for (const args of [
    { ...prepare, user_id: "other" },
    { intent: "commit", decision_id: decision },
    { intent: "prepare_update", project_ref: "POS", title: "x", existing_work_item_id: id },
  ])
    // Sequential cases share one vault and a request history.
    // eslint-disable-next-line no-await-in-loop
    await assert.rejects(() => invoke(f.plane, "x", "save_discussion_result", args));
  await invoke(f.plane, "x", "search_work_items", { project_ref: "http://169.254.169.254/secret" });
  assert(f.calls.every((c) => c.url.host === "plane.test"));
  f.vault.close();
});
for (const status of [401, 402, 403, 404, 409, 429, 500])
  test(`upstream ${status} is sanitized without fallback`, async () => {
    const f = fixture();
    f.state.status = status;
    await assert.rejects(
      () => invoke(f.plane, "x", "list_accessible_projects", {}),
      (error: unknown) => error instanceof PlaneError && error.status === status && !error.message.includes("secret")
    );
    f.vault.close();
  });
test("response loss instructs same-decision retry", async () => {
  const f = fixture();
  f.state.fail = true;
  await assert.rejects(
    () => f.plane.request("x", "POST", "workspaces/test/", {}),
    /outcome_unknown_retry_same_decision/
  );
  f.vault.close();
});
test("cipher authenticates tampering and preserves Python ASCII JSON", () => {
  const cipher = new Cipher(randomBytes(32).toString("base64url"));
  const value = { z: "😀", a: "中" };
  assert.equal(canonical(value), '{"a": "\\u4e2d", "z": "\\ud83d\\ude00"}');
  const encoded = cipher.encode(value);
  assert.deepEqual(cipher.decode(encoded), value);
  encoded[50] = encoded[50] === 65 ? 66 : 65;
  assert.throws(() => cipher.decode(encoded));
});
test("official SDK HTTP initializes, lists tools and rejects revoked/missing auth", async () => {
  const f = fixture(),
    server = createGateway(f.plane, "http://localhost", "http://localhost/mcp");
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert(address && typeof address !== "string");
  const base = `http://127.0.0.1:${address.port}`;
  const rpc = (method: string, params: unknown, auth = true) =>
    fetch(base + "/mcp", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json, text/event-stream",
        ...(auth ? { Authorization: "Bearer test" } : {}),
      },
      body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }),
    });
  try {
    assert.equal((await rpc("tools/list", {}, false)).status, 401);
    const init = await rpc("initialize", {
      protocolVersion: "2025-06-18",
      capabilities: {},
      clientInfo: { name: "test", version: "1" },
    });
    assert.equal(init.status, 200);
    const listed = await rpc("tools/list", {});
    assert.equal((await listed.json()).result.tools.length, 32);
    const call = await rpc("tools/call", { name: "list_accessible_projects", arguments: {} });
    assert.equal((await call.json()).result.structuredContent.results.length, 1);
    f.state.revoked = true;
    assert.equal((await rpc("tools/list", {})).status, 401);
    assert.equal(
      (await fetch(base + "/mcp", { method: "POST", headers: { Origin: "https://evil.test" } })).status,
      403
    );
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    f.vault.close();
  }
});

test("native mutations preserve fields and conditional headers with one business request", async () => {
  const f = fixture();
  const fields = {
    name: "Native",
    state: id,
    assignees: [id],
    labels: [decision],
    priority: "high",
    start_date: "2026-11-14",
    target_date: "2026-11-30",
    description_html: "<p>text</p>",
  };
  await invoke(f.plane, "original-secret", "create_work_item", {
    workspace: "test",
    project_id: id,
    fields,
    idempotency_key: "retry",
  });
  const create = f.calls.at(-1)!;
  assert.equal(create.url.pathname, `/api/v1/workspaces/test/projects/${id}/work-items/`);
  assert.equal(create.headers.Authorization, "Bearer downstream-test");
  assert.equal(create.headers["Idempotency-Key"], "retry");
  assert.deepEqual(JSON.parse(create.body!), fields);
  assert.equal(f.calls.filter((c) => !c.url.pathname.endsWith("exchange/")).length, 1);
  await invoke(f.plane, "original-secret", "update_work_item", {
    workspace: "test",
    project_id: id,
    item_id: decision,
    fields: { priority: "low" },
    expected_updated_at: "2026-11-14T01:00:00Z",
  });
  assert.equal(f.calls.at(-1)!.method, "PATCH");
  assert.equal(f.calls.at(-1)!.headers["If-Match"], "2026-11-14T01:00:00Z");
  assert.deepEqual(JSON.parse(f.calls.at(-1)!.body!), { priority: "low" });
  await invoke(f.plane, "original-secret", "delete_work_item", {
    workspace: "test",
    project_id: id,
    item_id: decision,
  });
  assert.equal(f.calls.at(-1)!.method, "DELETE");
  f.vault.close();
});

test("native reads forward pagination, filters and fields", async () => {
  const f = fixture();
  await invoke(f.plane, "bearer", "list_work_items", {
    workspace: "test",
    project_id: id,
    query: { cursor: "1:0:0", per_page: 2, state: id, fields: "id,name", order_by: "-created_at" },
  });
  assert.equal(f.calls.at(-1)!.url.searchParams.get("cursor"), "1:0:0");
  assert.equal(f.calls.at(-1)!.url.searchParams.get("fields"), "id,name");
  await invoke(f.plane, "bearer", "get_work_item", { workspace: "test", project_ref: id, item_id: decision });
  assert.equal(f.calls.filter((c) => !c.url.pathname.endsWith("exchange/")).length, 2);
  assert(f.calls.at(-1)!.url.pathname.startsWith("/api/v1/"));
  f.vault.close();
});

test("native uncertain writes describe the shared idempotency key", async () => {
  const f = fixture();
  f.state.fail = true;
  await assert.rejects(
    invoke(f.plane, "bearer", "create_work_item", {
      workspace: "test",
      project_id: id,
      fields: { name: "Retry" },
      idempotency_key: "stable",
    }),
    (error: unknown) =>
      error instanceof PlaneError && error.code === "outcome_unknown_check_result_or_retry_same_idempotency_key"
  );
  f.vault.close();
});

test("native field errors and list/empty responses are represented accurately", async () => {
  const f = fixture();
  let status = 400;
  const send: Transport = async (url, method, headers, body) =>
    url.pathname.startsWith("/api/v1/")
      ? { status, data: status === 400 ? { state: ["Invalid state"] } : status === 204 ? null : [{ id }] }
      : f.plane.send(url, method, headers, body);
  const plane = new Plane("https://plane.test", "test", f.vault, send);
  await assert.rejects(
    invoke(plane, "bearer", "create_work_item", { workspace: "test", project_id: id, fields: { state: decision } }),
    (error: unknown) =>
      error instanceof PlaneError &&
      error.status === 400 &&
      JSON.stringify(error.details) === JSON.stringify({ state: ["Invalid state"] })
  );
  status = 200;
  assert.deepEqual(
    await invoke(plane, "bearer", "get_project_metadata", { workspace: "test", project_id: id, kind: "states" }),
    { results: [{ id }] }
  );
  status = 204;
  assert.deepEqual(
    await invoke(plane, "bearer", "delete_work_item", { workspace: "test", project_id: id, item_id: decision }),
    { status: "deleted" }
  );
  f.vault.close();
});

test("WBS tools delegate commands and require explicit human approval", async () => {
  const f = fixture();
  const base = { workspace: "test", project_id: id, item_id: decision };
  await invoke(f.plane, "bearer", "start_wbs", {
    ...base,
    expected_updated_at: "2026-11-17T00:00:00Z",
    idempotency_key: "wbs-request-123",
    confirmed: true,
  });
  assert.match(f.calls.at(-1)!.url.pathname, /work-items\/.+\/wbs\/$/);
  assert.equal(JSON.parse(f.calls.at(-1)!.body!).confirmed, true);
  await invoke(f.plane, "bearer", "get_wbs", base);
  assert.equal(f.calls.at(-1)!.method, "GET");
  await assert.rejects(invoke(f.plane, "bearer", "review_wbs", { ...base, run_id: id, result_digest: "a".repeat(64) }));
  await invoke(f.plane, "bearer", "review_wbs", {
    ...base,
    run_id: id,
    result_digest: "a".repeat(64),
    decision: "approve",
  });
  assert.equal(JSON.parse(f.calls.at(-1)!.body!).decision, "approve");
  f.vault.close();
});

test("bound repository tools resolve roles without accepting arbitrary repository targets", async () => {
  const f = fixture();
  const base = { project_ref: "POS", workspace: "test", role: "documentation" };
  await invoke(f.plane, "bearer", "resolve_project_repository", base);
  assert.match(f.calls.at(-1)!.url.pathname, /ai-bound-repositories\/documentation\/$/);
  await invoke(f.plane, "bearer", "read_bound_project_repository", {
    ...base,
    operation: "file",
    path: "requirements/a.md",
    ref: "a".repeat(40),
  });
  assert.match(f.calls.at(-1)!.url.pathname, /ai-bound-repositories\/documentation\/file\/$/);
  assert.equal(f.calls.at(-1)!.url.searchParams.get("ref"), "a".repeat(40));
  await assert.rejects(
    invoke(f.plane, "bearer", "read_bound_project_repository", { ...base, operation: "file", repository_id: id })
  );
  await assert.rejects(invoke(f.plane, "bearer", "resolve_project_repository", { ...base, role: "other" }));
  f.vault.close();
});
