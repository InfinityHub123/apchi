import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import type { S } from "../api/client";
import { useCatalogs, useDeleteCatalog, usePutCatalog } from "../api/queries";
import { Dialog } from "../ui/Dialog";
import { Icon } from "../ui/Icon";
import { Pill } from "../ui/Pill";
import { asProperties, PropertiesEditor, PropertiesTable, useProperties } from "../ui/Properties";
import { ErrorNote, Loading, PageHead } from "../ui/States";

const NEW = "new";

/**
 * Catalogs: one `catalogs/<name>.properties` each. Applied by SQL on every cluster, so a
 * change never restarts Trino. A secret property's value goes to Vault, never to Git.
 */
export function CatalogsScreen() {
  const { name } = useParams();
  const catalogs = useCatalogs();
  const current = catalogs.data?.find((c) => c.name === name);

  return (
    <div className="page">
      <PageHead
        title="Catalogs"
        sub="Data sources Trino can query. Applied by SQL: a change never restarts Trino."
      >
        <Link className="btn pri" to={`/catalogs/${NEW}`}>
          <Icon name="plus" size={14} width={2} />
          Add a catalog
        </Link>
      </PageHead>
      <ErrorNote error={catalogs.error} />
      <section className="card">
        {catalogs.data === undefined ? (
          <div className="cp">
            <Loading what="the catalogs" />
          </div>
        ) : catalogs.data.length === 0 ? (
          <div className="cp muted">No catalogs yet.</div>
        ) : (
          <div className="tbl-wrap">
            <table>
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Connector</th>
                  <th>Properties</th>
                </tr>
              </thead>
              <tbody>
                {catalogs.data.map((c) => (
                  <tr key={c.name} className={c.name === name ? "sel" : undefined}>
                    <td>
                      <Link className="nm" to={`/catalogs/${c.name}`}>
                        {c.name}
                      </Link>
                    </td>
                    <td className="mono">{c.connector}</td>
                    <td className="muted">{Object.keys(c.properties ?? {}).length}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      {name === NEW && <CatalogEditor key={NEW} catalog={null} />}
      {current !== undefined && <CatalogEditor key={current.name} catalog={current} />}
    </div>
  );
}

function CatalogEditor({ catalog }: { catalog: S["Catalog"] | null }) {
  const navigate = useNavigate();
  const put = usePutCatalog();
  const remove = useDeleteCatalog();
  const [name, setName] = useState(catalog?.name ?? "");
  const [connector, setConnector] = useState(catalog?.connector ?? "");
  const [properties, setProperties] = useProperties(catalog?.properties ?? {});
  const [editing, setEditing] = useState(catalog === null);
  const [confirm, setConfirm] = useState(false);

  const save = () =>
    put.mutate(
      { name, body: { connector, properties: asProperties(properties) } },
      {
        onSuccess: () => {
          setEditing(false);
          navigate(`/catalogs/${name}`);
        },
      },
    );

  return (
    <section className="card" aria-label={catalog?.name ?? "New catalog"}>
      <div className="chd">
        <span className="ct">
          {catalog === null ? "New catalog" : <>Catalog · <span className="mono">{catalog.name}</span></>}
        </span>
        <span className="sp" />
        <Pill tone="g">No restart</Pill>
      </div>
      {editing ? (
        <div className="cp stack">
          {catalog === null && (
            <label className="fl">
              Name
              <input className="inp mono" value={name} onChange={(e) => setName(e.target.value)} placeholder="finance_pg" />
              <span className="hint">Lower case, digits and underscores. What queries call it.</span>
            </label>
          )}
          <label className="fl">
            Connector
            <input className="inp mono" value={connector} onChange={(e) => setConnector(e.target.value)} placeholder="postgresql" />
          </label>
          <div className="fl">
            Properties
            <PropertiesEditor value={properties} onChange={setProperties} />
            <span className="hint">
              A property whose name looks secret is kept in Vault. A client certificate is named by
              its path, such as <span className="mono">/etc/trino/certificates/finance.pem</span>.
            </span>
          </div>
          <ErrorNote error={put.error} />
        </div>
      ) : (
        <>
          <div className="cp kv">
            <span className="k">Connector</span>
            <span className="v mono">{catalog?.connector}</span>
          </div>
          <PropertiesTable properties={catalog?.properties ?? {}} />
        </>
      )}
      <div className="cft">
        {editing ? (
          <>
            <button type="button" className="btn pri" disabled={put.isPending || !name || !connector} onClick={save}>
              Stage
            </button>
            <button type="button" className="btn" onClick={() => (catalog === null ? navigate("/catalogs") : setEditing(false))}>
              Cancel
            </button>
          </>
        ) : (
          <>
            <button type="button" className="btn" onClick={() => setEditing(true)}>
              <Icon name="pencil" size={13} />
              Edit
            </button>
            <span className="sp" />
            <button type="button" className="btn dng" onClick={() => setConfirm(true)}>
              Remove
            </button>
          </>
        )}
      </div>
      <Dialog
        open={confirm}
        onClose={() => setConfirm(false)}
        title={`Remove ${catalog?.name}?`}
        actions={
          <>
            <button type="button" className="btn" onClick={() => setConfirm(false)}>
              Keep it
            </button>
            <button
              type="button"
              className="btn dng-solid"
              disabled={remove.isPending}
              onClick={() =>
                catalog && remove.mutate(catalog.name, { onSuccess: () => navigate("/catalogs") })
              }
            >
              Remove
            </button>
          </>
        }
      >
        <p style={{ margin: 0 }}>
          Staged in the Candidate. Once applied, the catalog is dropped on every cluster and queries
          that use it fail.
        </p>
        <ErrorNote error={remove.error} />
      </Dialog>
    </section>
  );
}
