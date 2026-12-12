import { useState } from "react";
import { type ServerFile, usePutServerFile, useServerFile } from "../api/queries";
import { Pill } from "../ui/Pill";
import { asProperties, PropertiesEditor, PropertiesTable, useProperties } from "../ui/Properties";
import { ErrorNote, Loading, PageHead } from "../ui/States";

const FILES: ReadonlyArray<{ name: ServerFile; label: string; what: string }> = [
  { name: "config", label: "config.properties", what: "On every node." },
  { name: "coordinator", label: "coordinator.properties", what: "The coordinator's config.properties only." },
  { name: "worker", label: "worker.properties", what: "The workers' config.properties only." },
  { name: "node", label: "node.properties", what: "On every node." },
  { name: "log", label: "log.properties", what: "Log levels, by logger name." },
  { name: "event-listener", label: "event-listener.properties", what: "The event listener: event-listener.name and its properties." },
];

/**
 * Trino's own properties files. Trino reads them only at startup, so a change restarts the
 * clusters, one at a time. Properties the platform sets are refused.
 */
export function ServerConfigurationScreen() {
  const [file, setFile] = useState<ServerFile>("config");
  return (
    <div className="page" style={{ maxWidth: 1100 }}>
      <PageHead
        crumb="Admin"
        title="Server configuration"
        sub="Trino's own properties files. A property the platform sets is refused. Read at startup."
      >
        <Pill tone="a">Restarts Trino</Pill>
      </PageHead>
      <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }} role="tablist">
        {FILES.map((f) => (
          <button
            key={f.name}
            type="button"
            role="tab"
            aria-selected={f.name === file}
            className={`btn btn--sm${f.name === file ? " pri" : ""}`}
            onClick={() => setFile(f.name)}
          >
            <span className="mono">{f.label}</span>
          </button>
        ))}
      </div>
      {FILES.filter((f) => f.name === file).map((f) => (
        <ServerFileCard key={f.name} file={f} />
      ))}
    </div>
  );
}

function ServerFileCard({ file }: { file: (typeof FILES)[number] }) {
  const read = useServerFile(file.name);
  const put = usePutServerFile();
  const [editing, setEditing] = useState(false);

  return (
    <section className="card">
      <div className="chd">
        <span className="ct mono">server/{file.label}</span>
        <span className="sm muted">{file.what}</span>
        <span className="sp" />
        {!editing && read.data !== undefined && (
          <button type="button" className="btn btn--sm" onClick={() => setEditing(true)}>
            Edit
          </button>
        )}
      </div>
      <ErrorNote error={read.error} flush={false} />
      {read.data === undefined ? (
        <div className="cp">
          <Loading what={file.label} />
        </div>
      ) : editing ? (
        <Editor initial={read.data.properties} onDone={() => setEditing(false)} save={(properties) => put.mutate({ name: file.name, properties }, { onSuccess: () => setEditing(false) })} pending={put.isPending} error={put.error} />
      ) : (
        <PropertiesTable properties={read.data.properties} />
      )}
    </section>
  );
}

function Editor({
  initial,
  save,
  onDone,
  pending,
  error,
}: {
  initial: Record<string, string>;
  save: (properties: Record<string, string>) => void;
  onDone: () => void;
  pending: boolean;
  error: unknown;
}) {
  const [rows, setRows] = useProperties(initial);
  return (
    <>
      <div className="cp stack">
        <PropertiesEditor value={rows} onChange={setRows} />
        <span className="hint">No properties removes the file. A property whose name looks secret is kept in Vault.</span>
        <ErrorNote error={error} />
      </div>
      <div className="cft">
        <button type="button" className="btn pri" disabled={pending} onClick={() => save(asProperties(rows))}>
          Stage
        </button>
        <button type="button" className="btn" onClick={onDone}>
          Cancel
        </button>
      </div>
    </>
  );
}
