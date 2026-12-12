import { useState } from "react";
import { Icon } from "./Icon";

/**
 * The names Apchi treats as secret, which `app/logging.py` holds: a value under one of these
 * is written to Vault, never to Git. Shown masked so it is not read over a shoulder.
 */
const SECRET = [
  "password", "passwd", "secret", "token", "credential", "private_key", "privatekey", "ssl_key",
  "sslkey", "connection-password", "connection_password", "authorization", "api_key", "apikey",
  "keytab",
];

export const isSecret = (key: string) => SECRET.some((s) => key.toLowerCase().includes(s));

type Row = { key: string; value: string };

const rows = (properties: Record<string, string>): Row[] =>
  Object.entries(properties).map(([key, value]) => ({ key, value }));

export const asProperties = (list: Row[]): Record<string, string> =>
  Object.fromEntries(list.filter((r) => r.key.trim() !== "").map((r) => [r.key.trim(), r.value]));

/** Editable `key = value` rows, the shape of a Trino properties file. */
export function useProperties(initial: Record<string, string>) {
  return useState<Row[]>(() => rows(initial));
}

export function PropertiesEditor({
  value,
  onChange,
}: {
  value: Row[];
  onChange: (rows: Row[]) => void;
}) {
  const set = (i: number, patch: Partial<Row>) =>
    onChange(value.map((r, j) => (j === i ? { ...r, ...patch } : r)));

  return (
    <div className="stack" style={{ gap: 6 }}>
      {value.map((r, i) => (
        <div key={i} style={{ display: "flex", gap: 6 }}>
          <input
            className="inp mono"
            aria-label="Property"
            placeholder="property"
            value={r.key}
            onChange={(e) => set(i, { key: e.target.value })}
            style={{ flex: "1 1 40%" }}
          />
          <input
            className="inp mono"
            aria-label={`Value of ${r.key || "property"}`}
            placeholder="value"
            type={isSecret(r.key) ? "password" : "text"}
            value={r.value}
            onChange={(e) => set(i, { value: e.target.value })}
            style={{ flex: "1 1 60%" }}
          />
          <button
            type="button"
            className="ib"
            aria-label={`Remove ${r.key || "property"}`}
            onClick={() => onChange(value.filter((_, j) => j !== i))}
          >
            <Icon name="x" />
          </button>
        </div>
      ))}
      <div>
        <button type="button" className="btn btn--sm" onClick={() => onChange([...value, { key: "", value: "" }])}>
          <Icon name="plus" size={13} />
          Add property
        </button>
      </div>
    </div>
  );
}

/** Properties as read, secrets masked. */
export function PropertiesTable({ properties }: { properties: Record<string, string> }) {
  const entries = Object.entries(properties);
  if (entries.length === 0) return <div className="cp muted">No properties.</div>;
  return (
    <div className="tbl-wrap">
      <table>
        <tbody>
          {entries.map(([k, v]) => (
            <tr key={k}>
              <td className="mono">{k}</td>
              <td className="mono">
                {isSecret(k) ? (
                  <span className="muted" title="Kept in Vault">
                    ••••••••
                  </span>
                ) : (
                  v
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
