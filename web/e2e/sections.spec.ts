import { expect, test, type Route } from "@playwright/test";
import { stubApi } from "./fixtures";

/** The Sections: each writes the file Trino reads, in Trino's own terms. */

test("a catalog's password is masked, and editing stages connector and properties", async ({ page }) => {
  let sent: unknown = null;
  await stubApi(page, {
    "PUT /api/v1/catalogs/*": (route: Route) => {
      sent = route.request().postDataJSON();
      return { name: "warehouse", ...(sent as object) };
    },
  });
  await page.goto("/catalogs/warehouse");
  const detail = page.getByRole("region", { name: "warehouse" });
  await expect(detail).toContainText("connection-url");
  await expect(detail).not.toContainText("hunter2");
  await detail.getByRole("button", { name: "Edit" }).click();
  await detail.getByRole("button", { name: "Stage" }).click();
  await expect.poll(() => sent).toMatchObject({ connector: "postgresql", properties: { "connection-user": "reader" } });
});

test("grants are staged by literal name, and an Admin can enforce them", async ({ page }) => {
  let grants: unknown = null;
  let enforced: string | null = null;
  await stubApi(page, {
    "PUT /api/v1/permissions/grants": (route: Route) => {
      grants = route.request().postDataJSON();
      return { grants, enforced: false };
    },
    "PUT /api/v1/admin/permissions/enforced": (_route: Route, url: URL) => {
      enforced = url.searchParams.get("enforced");
      return { grants: [], enforced: true };
    },
  });
  await page.goto("/permissions");
  await page.getByRole("button", { name: "Add a grant" }).click();
  await page.getByLabel("identity").fill("analysts");
  await page.getByLabel("catalog").fill("warehouse");
  await page.getByRole("button", { name: "Stage the grants" }).click();
  await expect.poll(() => grants).toEqual([
    { identity: "analysts", catalog: "warehouse", schema: null, table: null, privileges: ["SELECT"] },
  ]);
  await page.getByRole("button", { name: "Enforce the grants" }).click();
  await expect.poll(() => enforced).toBe("true");
});

test("resource groups are created from an example in Trino's JSON", async ({ page }) => {
  let sent: unknown = null;
  await stubApi(page, {
    "PUT /api/v1/resource-groups": (route: Route) => {
      sent = route.request().postDataJSON();
      return sent;
    },
  });
  await page.goto("/resource-groups");
  await expect(page.getByText("Not configured")).toBeVisible();
  await page.getByRole("button", { name: "Create" }).click();
  await page.getByRole("button", { name: "Stage" }).click();
  await expect.poll(() => sent).toMatchObject({ rootGroups: [{ name: "global" }] });
});

test("JSON that does not parse is refused before it is sent", async ({ page }) => {
  await stubApi(page);
  await page.goto("/certificate-mapping");
  await page.getByRole("button", { name: "Create" }).click();
  await page.getByLabel("certificate-mapping/user-mapping.json").fill("{ not json");
  await page.getByRole("button", { name: "Stage" }).click();
  await expect(page.getByText("Not JSON:")).toBeVisible();
});

test("a server property is staged into its file", async ({ page }) => {
  let sent: unknown = null;
  await stubApi(page, {
    "PUT /api/v1/admin/server/*": (route: Route) => {
      sent = route.request().postDataJSON();
      return sent;
    },
  });
  await page.goto("/admin/server-configuration");
  await page.getByRole("tab", { name: "log.properties" }).click();
  await page.getByRole("button", { name: "Edit" }).click();
  await page.getByRole("button", { name: "Add property" }).click();
  await page.getByLabel("Property", { exact: true }).fill("io.trino");
  await page.getByLabel("Value of io.trino").fill("DEBUG");
  await page.getByRole("button", { name: "Stage" }).click();
  await expect.poll(() => sent).toEqual({ properties: { "io.trino": "DEBUG" } });
});
