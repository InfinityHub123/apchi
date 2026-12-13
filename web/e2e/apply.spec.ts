import { expect, test } from "@playwright/test";
import { REVIEW, stubApi } from "./fixtures";

const PIPELINE = "http://forgejo.e2e:3000/apchi/configuration/actions/runs/1/jobs/0";

/** Review and apply: what would change, and the merge request's pipeline. */

test("the review lists each changed file and applies them", async ({ page }) => {
  let applied = false;
  await stubApi(page, {
    "POST /api/v1/apply": () => {
      applied = true;
      return { merge_request: REVIEW.merge_request, head: "c0ffee", state: "pending", description: "", pipeline: PIPELINE };
    },
  });
  await page.goto("/review");
  await expect(page.getByRole("row", { name: /catalogs\/warehouse.properties/ })).toContainText("Changed");
  await expect(page.getByRole("row", { name: /resource-groups\/resource-groups.json/ })).toContainText("Added");
  await page.getByRole("button", { name: "Apply 2 changes" }).click();
  await expect.poll(() => applied).toBe(true);
});

test("a refused pipeline links to its log, and Apply runs it again", async ({ page }) => {
  let applied = false;
  await stubApi(page, {
    "GET /api/v1/apply": {
      merge_request: REVIEW.merge_request,
      head: "c0ffee",
      state: "failure",
      description: "validate / validate (pull_request): Failing after 12s",
      pipeline: PIPELINE,
    },
    "POST /api/v1/apply": () => {
      applied = true;
      return { merge_request: REVIEW.merge_request, head: "c0ffee", state: "pending", description: "", pipeline: null };
    },
  });
  await page.goto("/review");
  const verdict = page.getByRole("region", { name: "The last Apply" });
  await expect(verdict).toContainText("Refused");
  await expect(verdict).toContainText("Failing after 12s");
  await expect(verdict.getByRole("link", { name: "The pipeline" })).toHaveAttribute("href", PIPELINE);
  await page.getByRole("button", { name: "Apply again" }).click();
  await expect.poll(() => applied).toBe(true);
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
