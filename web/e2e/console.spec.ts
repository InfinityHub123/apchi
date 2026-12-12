import { expect, test } from "@playwright/test";
import { DELIVERY, MAIN, Reply, stubApi } from "./fixtures";

/** The frame and the Overview: where delivery stands, and what is staged. */

test("the top bar says every cluster is on main, and the Candidate bar what is staged", async ({ page }) => {
  await stubApi(page);
  await page.goto("/");
  await expect(page.getByRole("banner")).toContainText(`2 clusters on ${MAIN.slice(0, 8)}`);
  await expect(page.getByText("Staged in the Candidate")).toBeVisible();
  await expect(page.getByText("2 files changed")).toBeVisible();
  await expect(page.getByRole("region", { name: "trino-a" })).toContainText("Synced");
});

test("a failed sync shows its reason and the failing pods' log lines, redacted by Apchi", async ({ page }) => {
  await stubApi(page, {
    "GET /api/v1/delivery": {
      ...DELIVERY,
      clusters: [
        { ...DELIVERY.clusters[0], phase: "failed", step: "verify", message: "failed at verify: 1 of 3 workers joined", logs: "== trino-a-worker-0\nOOMKilled" },
        { ...DELIVERY.clusters[1], phase: "abandoned", step: "lock" },
      ],
    },
  });
  await page.goto("/");
  await expect(page.getByRole("banner")).toContainText("A sync failed");
  const a = page.getByRole("region", { name: "trino-a" });
  await expect(a).toContainText("1 of 3 workers joined");
  await a.getByText("last log lines").click();
  await expect(a).toContainText("OOMKilled");
  await expect(page.getByRole("region", { name: "trino-b" })).toContainText("Skipped: reverted");
});

test("a halt is on every screen, and an Admin can clear it", async ({ page }) => {
  let cleared = false;
  await stubApi(page, {
    "GET /api/v1/delivery": { ...DELIVERY, halted: "the revert 1a2b3c failed to sync too" },
    "DELETE /api/v1/admin/halt": () => {
      cleared = true;
      return null;
    },
  });
  await page.goto("/catalogs");
  await expect(page.getByRole("alert")).toContainText("Delivery is halted");
  await page.goto("/");
  await page.getByRole("button", { name: "Clear the halt" }).click();
  await expect.poll(() => cleared).toBe(true);
});

test("an Operator sees no Admin screens and cannot clear a halt", async ({ page }) => {
  await stubApi(page, {
    "GET /api/v1/auth/me": { subject: "jo", role: "operator", via: "sso" },
    "GET /api/v1/delivery": { ...DELIVERY, halted: "the revert failed to sync too" },
  });
  await page.goto("/");
  await expect(page.getByRole("link", { name: "Server configuration" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Clear the halt" })).toHaveCount(0);
});

test("with no credential, the sign-in screen offers the configured mode", async ({ page }) => {
  await stubApi(page, {
    "GET /api/v1/auth/me": new Reply(401, { code: "unauthenticated", message: "Sign in.", details: [], request_id: "r" }),
  });
  await page.goto("/");
  await expect(page.getByLabel("Password")).toBeVisible();
});
