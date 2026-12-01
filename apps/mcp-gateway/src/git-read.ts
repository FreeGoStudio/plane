// Read-only smart HTTP. Each discovery and pack request receives a fresh Plane delegation.
import https from "node:https";
import type { IncomingMessage, ServerResponse } from "node:http";
import { pipeline } from "node:stream/promises";
import { z } from "zod";
import { Plane, PlaneError } from "./core.js";

export async function forwardGitRead(req: IncomingMessage, res: ServerResponse, plane: Plane, ca?: string) {
  const url = new URL(req.url ?? "/", plane.base);
  const match =
    /^\/mcp\/git\/([a-zA-Z0-9_-]+)\/([a-f\d-]+)\/(documentation|prototype)\/([a-f\d-]+)\.git\/(info\/refs|git-upload-pack)$/.exec(
      url.pathname
    );
  if (!match || !z.uuid().safeParse(match[2]).success || !z.uuid().safeParse(match[4]).success) {
    res.writeHead(404).end();
    return;
  }
  const [, workspace, project, role, repository, operation] = match;
  const discovery = operation === "info/refs";
  if (
    discovery
      ? req.method !== "GET" || url.search !== "?service=git-upload-pack"
      : req.method !== "POST" || url.search || req.headers["content-type"] !== "application/x-git-upload-pack-request"
  ) {
    res.writeHead(405).end();
    return;
  }
  const bearer = req.headers.authorization?.match(/^Bearer ([^\s]+)$/i)?.[1];
  if (!bearer) {
    res.writeHead(401).end();
    return;
  }
  try {
    const delegated = z.object({ access_token: z.string().min(1) }).parse(await plane.exchange(bearer));
    const path = `/api/singularity/v1/workspaces/${workspace}/projects/${project}/git/${role}/${repository}.git/${operation}${url.search}`;
    const upstream = https.request(new URL(path, plane.base), {
      method: req.method,
      ca,
      headers: {
        Authorization: "Bearer " + delegated.access_token,
        ...(req.headers["git-protocol"] === "version=2" ? { "Git-Protocol": "version=2" } : {}),
        ...(discovery ? {} : { "Content-Type": "application/x-git-upload-pack-request" }),
        ...(req.headers["content-length"] ? { "Content-Length": req.headers["content-length"] } : {}),
        ...(req.headers["content-encoding"] === "gzip" ? { "Content-Encoding": "gzip" } : {}),
      },
    });
    res.on("close", () => upstream.destroy());
    upstream.setTimeout(120000, () => upstream.destroy(new Error("upstream timeout")));
    const reply = new Promise<IncomingMessage>((resolve, reject) => {
      upstream.once("response", resolve);
      upstream.once("error", reject);
    });
    req.pipe(upstream);
    const response = await reply;
    if (response.statusCode !== 200) {
      response.resume();
      res.writeHead(response.statusCode ?? 502).end();
      return;
    }
    res.writeHead(200, { "Content-Type": response.headers["content-type"] ?? "application/octet-stream" });
    await pipeline(response, res);
  } catch (error) {
    if (!res.headersSent) res.writeHead(error instanceof PlaneError ? error.status : 502).end();
    else res.destroy();
  }
}
