import type { Page, Route } from "@playwright/test";

/**
 * A stubbed Apchi, shaped from the committed contract.
 *
 * The UI is tested against the built bundle with every `/api/v1` answer supplied here: these
 * tests are about what the UI does with an answer. One dispatcher, so a request nobody
 * stubbed answers a loud 404 naming itself instead of hanging until a timeout.
 */

export const MAIN = "3b29e112231c067aaa1e96183201147df8856fb1";
export const CHANGE = "9f1c2a7e4b3d4c8e8a6f0b1d2e3f4a5b";
export const NOW = "2026-12-13T09:41:00Z";

export const DELIVERY = {
  main: MAIN,
  change: CHANGE,
  merged_at: NOW,
  halted: null,
  clusters: [
    { cluster: "trino-a", change: CHANGE, phase: "succeeded", step: "done", summary: "catalogs: +warehouse; verified: 3 workers", updated: NOW, message: null, logs: null },
    { cluster: "trino-b", change: CHANGE, phase: "succeeded", step: "done", summary: "catalogs: +warehouse; verified: 3 workers", updated: NOW, message: null, logs: null },
  ],
};

export const REVIEW = {
  merge_request: "http://forgejo.e2e:3000/apchi/configuration/pulls/7",
  changes: [
    { path: "catalogs/warehouse.properties", action: "updated" },
    { path: "server/log.properties", action: "created" },
  ],
};

export const HISTORY = [
  { sha: MAIN, message: "+catalogs/warehouse.properties", author: "dana", date: NOW },
  { sha: "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2", message: "Revert 9f8e7d6c5b4a: trino-a: failed at verify", author: "apchi", date: NOW },
];

export const CATALOGS = [
  {
    name: "warehouse",
    connector: "postgresql",
    properties: {
      "connection-url": "jdbc:postgresql://warehouse:5432/warehouse",
      "connection-user": "reader",
      "connection-password": "hunter2",
    },
  },
];

export class Reply {
  constructor(
    readonly status: number,
    readonly body: unknown,
  ) {}
}

export type Handler = (route: Route, url: URL) => unknown | Promise<unknown>;
export type Stubs = Record<string, unknown | Handler>;

export const DEFAULTS: Stubs = {
  "GET /api/v1/auth/me": { subject: "dana", role: "admin", via: "sso" },
  "GET /api/v1/auth/sign-in": { mode: "password" },
  "POST /api/v1/auth/logout": null,
  "GET /api/v1/delivery": DELIVERY,
  "GET /api/v1/review": REVIEW,
  // Edits open no merge request: Apply does.
  "GET /api/v1/apply": { merge_request: null, head: null, state: "none", description: "", pipeline: null },
  "GET /api/v1/history": HISTORY,
  "POST /api/v1/candidate/reset": null,
  "GET /api/v1/catalogs": CATALOGS,
  "GET /api/v1/permissions": { grants: [], enforced: false },
  "GET /api/v1/resource-groups": new Reply(404, { code: "not_found", message: "Not configured.", details: [], request_id: "r" }),
  "GET /api/v1/certificate-mapping": new Reply(404, { code: "not_found", message: "Not configured.", details: [], request_id: "r" }),
  "GET /api/v1/client-certificates": [],
  "GET /api/v1/admin/files": [],
  "GET /api/v1/admin/server/*": { properties: {} },
};

export async function stubApi(page: Page, overrides: Stubs = {}) {
  const stubs: Stubs = { ...DEFAULTS, ...overrides };
  await page.route("**/api/v1/**", async (route) => {
    const url = new URL(route.request().url());
    const method = route.request().method();
    const exact = `${method} ${url.pathname}`;
    // A key may end in `/*` to stand for one path segment, e.g. "GET /api/v1/applies/*".
    const match =
      exact in stubs
        ? exact
        : Object.keys(stubs).find((k) => {
            if (!k.endsWith("/*")) return false;
            const prefix = k.slice(0, -1);
            return exact.startsWith(prefix) && !exact.slice(prefix.length).includes("/");
          });
    if (match === undefined) {
      return route.fulfill({
        status: 404,
        contentType: "application/json",
        body: JSON.stringify({ code: "not_stubbed", message: `not stubbed: ${exact}`, request_id: "x" }),
      });
    }
    const stub = stubs[match];
    let body = typeof stub === "function" ? await (stub as Handler)(route, url) : stub;
    // A handler that answered the route itself (a stream, say) returns nothing.
    if (body === undefined) return;
    let status = 200;
    if (body instanceof Reply) {
      status = body.status;
      body = body.body;
    }
    if (body === null) return route.fulfill({ status: status === 200 ? 204 : status, body: "" });
    return route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
  });
}
