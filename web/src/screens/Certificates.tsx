import { useState } from "react";
import { useCertificates, useDeleteCertificate, useUploadCertificate } from "../api/queries";
import { date, daysUntil } from "../ui/format";
import { Icon } from "../ui/Icon";
import { Pill } from "../ui/Pill";
import { ErrorNote, Loading, PageHead } from "../ui/States";

/**
 * What Trino presents when it connects out, to a database behind mutual TLS. Uploaded as a ZIP
 * in any common format; the key goes to Vault. A catalog names a certificate by its path.
 * Uploading under the same name is how a renewal keeps every catalog that names it.
 */
export function CertificatesScreen() {
  const certificates = useCertificates();
  const upload = useUploadCertificate();
  const remove = useDeleteCertificate();
  const [name, setName] = useState("");
  const [archive, setArchive] = useState<File | null>(null);

  return (
    <div className="page" style={{ maxWidth: 1200 }}>
      <PageHead
        title="Client certificates"
        sub="What Trino presents to a database behind mutual TLS. Drivers read them per connection: no restart."
      />
      <ErrorNote error={certificates.error ?? remove.error} />
      <section className="card">
        {certificates.data === undefined ? (
          <div className="cp">
            <Loading what="the certificates" />
          </div>
        ) : certificates.data.length === 0 ? (
          <div className="cp muted">No client certificates.</div>
        ) : (
          <div className="tbl-wrap">
            <table>
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Subject</th>
                  <th>Expires</th>
                  <th>A catalog names it as</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {certificates.data.map((c) => (
                  <tr key={c.name}>
                    <td className="nm">{c.name}</td>
                    <td className="mono">{c.subject}</td>
                    <td>
                      <span style={{ display: "inline-flex", gap: 6, alignItems: "center" }}>
                        {date(c.not_after)}
                        {c.status === "expiring" && <Pill tone="a" dot>{daysUntil(c.not_after)} days</Pill>}
                        {c.status === "expired" && <Pill tone="r" dot>Expired</Pill>}
                      </span>
                    </td>
                    <td className="mono sm">
                      {c.certificate_path}
                      <br />
                      {c.key_path}
                    </td>
                    <td>
                      <button
                        type="button"
                        className="ib"
                        aria-label={`Remove ${c.name}`}
                        disabled={remove.isPending}
                        onClick={() => remove.mutate(c.name)}
                      >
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
          <span className="ct">Upload, or renew under the same name</span>
        </div>
        <div className="cp row">
          <label className="fl" style={{ flex: "1 1 220px" }}>
            Name
            <input className="inp mono" value={name} onChange={(e) => setName(e.target.value)} placeholder="finance-client" />
          </label>
          <label className="fl" style={{ flex: "2 1 320px" }}>
            A ZIP holding the certificate and its private key
            <input className="inp" type="file" accept=".zip" onChange={(e) => setArchive(e.target.files?.[0] ?? null)} />
          </label>
        </div>
        <ErrorNote error={upload.error} flush={false} />
        <div className="cft">
          <button
            type="button"
            className="btn pri"
            disabled={!name || archive === null || upload.isPending}
            onClick={() =>
              archive &&
              upload.mutate({ name, archive }, { onSuccess: () => { setName(""); setArchive(null); } })
            }
          >
            <Icon name="upload" size={14} />
            Stage
          </button>
        </div>
      </section>
    </div>
  );
}
