import { useState } from "react";
import { useDeleteRawFile, usePutRawFile, useRawFiles } from "../api/queries";
import { bytes } from "../ui/format";
import { Icon } from "../ui/Icon";
import { ErrorNote, Loading, PageHead } from "../ui/States";

/**
 * Any file an Admin's properties refer to, at `/etc/trino/raw/<name>`. Apchi cannot tell which
 * part of a file is a credential, so the whole file is kept in Vault and its content is never
 * shown again.
 */
export function RawFilesScreen() {
  const files = useRawFiles();
  const put = usePutRawFile();
  const remove = useDeleteRawFile();
  const [name, setName] = useState("");
  const [content, setContent] = useState("");

  return (
    <div className="page" style={{ maxWidth: 1100 }}>
      <PageHead
        crumb="Admin"
        title="Raw files"
        sub="Any file a property refers to, delivered exactly as written. Kept in Vault; never shown again."
      />
      <ErrorNote error={files.error ?? remove.error} />
      <section className="card">
        {files.data === undefined ? (
          <div className="cp">
            <Loading what="the raw files" />
          </div>
        ) : files.data.length === 0 ? (
          <div className="cp muted">No raw files.</div>
        ) : (
          <div className="tbl-wrap">
            <table>
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Trino reads it at</th>
                  <th>Size</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {files.data.map((f) => (
                  <tr key={f.name}>
                    <td className="nm">{f.name}</td>
                    <td className="mono">{f.path}</td>
                    <td>{bytes(f.bytes)}</td>
                    <td>
                      <button type="button" className="ib" aria-label={`Remove ${f.name}`} disabled={remove.isPending} onClick={() => remove.mutate(f.name)}>
                        <Icon name="x" />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="card">
        <div className="chd">
          <span className="ct">Write a file, or replace one</span>
        </div>
        <div className="cp stack">
          <label className="fl">
            Name
            <input className="inp mono" value={name} onChange={(e) => setName(e.target.value)} placeholder="rules.json" />
            {name && <span className="hint mono">/etc/trino/raw/{name}</span>}
          </label>
          <label className="fl">
            Content
            <textarea className="inp mono" value={content} onChange={(e) => setContent(e.target.value)} spellCheck={false} />
          </label>
          <ErrorNote error={put.error} />
        </div>
        <div className="cft">
          <button
            type="button"
            className="btn pri"
            disabled={!name || put.isPending}
            onClick={() => put.mutate({ name, content }, { onSuccess: () => { setName(""); setContent(""); } })}
          >
            Stage
          </button>
        </div>
      </section>
    </div>
  );
}
