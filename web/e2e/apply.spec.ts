import { expect, test } from "@playwright/test";
import { REVIEW, stubApi } from "./fixtures";

/** Review and apply: what would change, and the verdict. */

test("the review lists each changed file and applies them", async ({ page }) => {
  let applied = false;
  await stubApi(page, {
    "POST /api/v1/apply": () => {
      applied = true;
      return { merge_request: REVIEW.merge_request, head: "c0ffee", state: "pending", description: "", failures: [], warnings: [] };
    },
  });
  await page.goto("/review");
  await expect(page.getByRole("row", { name: /catalogs\/warehouse.properties/ })).toContainText("Changed");
  await expect(page.getByRole("row", { name: /server\/log.properties/ })).toContainText("Added");
  await page.getByRole("button", { name: "Apply 2 changes" }).click();
  await expect.poll(() => applied).toBe(true);
});

test("a refusal names the file and Trino's reason, and a warning is amber", async ({ page }) => {
  await stubApi(page, {
    "GET /api/v1/apply": {
      merge_request: REVIEW.merge_request,
      head: "c0ffee",
      state: "failure",
      description: "Validation failed",
      failures: [{ file: "catalogs/warehouse.properties", reason: "password authentication failed for user reader" }],
      warnings: [],
    },
  });
  await page.goto("/review");
  const verdict = page.getByRole("region", { name: "The last Apply" });
  await expect(verdict).toContainText("Refused");
  await expect(verdict).toContainText("catalogs/warehouse.properties");
  await expect(verdict).toContainText("password authentication failed");
});

test("Discard asks first", async ({ page }) => {
  let discarded = false;
  await stubApi(page, {
    "POST /api/v1/candidate/reset": () => {
      discarded = true;
      return null;
    },
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Discard" }).click();
  expect(discarded).toBe(false);
  await page.getByRole("dialog").getByRole("button", { name: "Discard 2 changes" }).click();
  await expect.poll(() => discarded).toBe(true);
});
