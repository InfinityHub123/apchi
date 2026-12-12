import type { S } from "../api/client";
import { useDeleteResourceGroups, usePutResourceGroups, useResourceGroups } from "../api/queries";
import { DocumentScreen } from "./Document";

const EXAMPLE: S["ResourceGroups-Input"] = {
  rootGroups: [
    {
      name: "global",
      hardConcurrencyLimit: 100,
      maxQueued: 1000,
      subGroups: [{ name: "etl", hardConcurrencyLimit: 10, maxQueued: 100 }],
    },
  ],
  selectors: [{ user: "etl_.*", group: "global.etl" }, { group: "global" }],
};

/** Trino's file-based resource groups: concurrency, memory and CPU limits, and what lands where. */
export function ResourceGroupsScreen() {
  return (
    <DocumentScreen
      title="Resource groups"
      sub="Concurrency, memory and CPU limits, and which queries land where. Trino's own format; first matching selector wins."
      path="resource-groups/resource-groups.json"
      example={EXAMPLE}
      read={useResourceGroups()}
      put={usePutResourceGroups()}
      remove={useDeleteResourceGroups()}
    />
  );
}
