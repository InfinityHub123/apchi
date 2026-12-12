import { useState } from "react";
import type { S } from "../api/client";
import { usePermissions, usePutEnforced, usePutGrants } from "../api/queries";
import { useIdentity } from "../auth/useAuth";
import { Icon } from "../ui/Icon";
import { Pill } from "../ui/Pill";
import { ErrorNote, Loading, PageHead } from "../ui/States";

type Grant = S["Grant"];
const PRIVILEGES: Grant["privileges"] = ["SELECT", "INSERT", "UPDATE", "DELETE", "OWNERSHIP", "GRANT_SELECT"];
const EMPTY: Grant = { identity: "", catalog: "", schema: null, table: null, privileges: ["SELECT"] };

/**
 * Grants by literal name, kept in Trino's `access-control/rules.json`. Apchi anchors every
 * name, so a grant on `finance` is not a grant on `finance_archive`. Trino re-reads the file,
 * so a change needs no restart.
 */
export function PermissionsScreen() {
  const permissions = usePermissions();
  const put = usePutGrants();
  const [draft, setDraft] = useState<Grant[] | null>(null);
  const grants = draft ?? permissions.data?.grants ?? [];
  const set = (i: number, patch: Partial<Grant>) =>
    setDraft(grants.map((g, j) => (j === i ? { ...g, ...patch } : g)));

  return (
    <div className="page" style={{ maxWidth: 1200 }}>
      <PageHead
        title="Permissions"
        sub="Who may do what, by literal name. First match wins. Trino re-reads the rules: no restart."
      >
        <Pill tone="g">No restart</Pill>
      </PageHead>
      <ErrorNote error={permissions.error} />
      {permissions.data !== undefined && <Enforcement enforced={permissions.data.enforced} />}
      <section className="card">
        <div className="chd">
          <span className="ct">Grants</span>
        </div>
        {permissions.data === undefined ? (
          <div className="cp">
            <Loading what="the grants" />
          </div>
        ) : (
          <div className="tbl-wrap">
            <table>
              <thead>
                <tr>
                  <th>Trino user</th>
                  <th>Catalog</th>
                  <th>Schema</th>
                  <th>Table</th>
                  <th>Privileges</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {grants.map((g, i) => (
                  <tr key={i}>
                    {(["identity", "catalog", "schema", "table"] as const).map((field) => (
                      <td key={field}>
                        <input
                          className="inp mono"
                          aria-label={field}
                          value={g[field] ?? ""}
                          placeholder={field === "schema" || field === "table" ? "every" : ""}
                          onChange={(e) =>
                            set(i, {
                              [field]: e.target.value === "" && field !== "identity" && field !== "catalog" ? null : e.target.value,
                            })
                          }
                        />
                      </td>
                    ))}
                    <td>
                      <span style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                        {PRIVILEGES.map((p) => (
                          <label key={p} className="check">
                            <input
                              type="checkbox"
                              checked={g.privileges.includes(p)}
                              onChange={(e) =>
                                set(i, {
                                  privileges: e.target.checked ? [...g.privileges, p] : g.privileges.filter((x) => x !== p),
                                })
                              }
                            />
                            {p}
                          </label>
                        ))}
                      </span>
                    </td>
                    <td>
                      <button type="button" className="ib" aria-label="Remove the grant" onClick={() => setDraft(grants.filter((_, j) => j !== i))}>
                        <Icon name="x" />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <ErrorNote error={put.error} flush={false} />
        <div className="cft">
          <button type="button" className="btn btn--sm" onClick={() => setDraft([...grants, { ...EMPTY }])}>
            <Icon name="plus" size={13} />
            Add a grant
          </button>
          <span className="sp" />
          {draft !== null && (
            <>
              <button type="button" className="btn" onClick={() => setDraft(null)}>
                Cancel
              </button>
              <button type="button" className="btn pri" disabled={put.isPending} onClick={() => put.mutate(draft, { onSuccess: () => setDraft(null) })}>
                Stage the grants
              </button>
            </>
          )}
        </div>
      </section>
    </div>
  );
}

function Enforcement({ enforced }: { enforced: boolean }) {
  const identity = useIdentity();
  const put = usePutEnforced();
  return (
    <div className={`note note--flush ${enforced ? "note--blue" : "note--amber"}`}>
      {enforced
        ? "Enforced: a Trino user reaches only what a grant gives it."
        : "Not enforced: everything no grant names stays allowed to everyone, as before any grant existed."}
      {identity.data?.role === "admin" && (
        <button
          type="button"
          className="btn btn--sm"
          style={{ marginLeft: 10 }}
          disabled={put.isPending}
          onClick={() => put.mutate(!enforced)}
        >
          {enforced ? "Stop enforcing" : "Enforce the grants"}
        </button>
      )}
      <ErrorNote error={put.error} />
    </div>
  );
}
