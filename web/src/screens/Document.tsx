import { useState } from "react";
import type { UseMutationResult, UseQueryResult } from "@tanstack/react-query";
import { Pill } from "../ui/Pill";
import { ErrorNote, Loading, PageHead } from "../ui/States";

/**
 * A Section that is one file in Trino's own JSON, read and replaced whole: resource groups and
 * the certificate mapping. Edited as the JSON Trino reads, because that is what it is and
 * Trino's documentation describes it; Apchi refuses what Trino would refuse.
 */
export function DocumentScreen<T>({
  title,
  sub,
  path,
  example,
  read,
  put,
  remove,
}: {
  title: string;
  sub: string;
  path: string;
  example: T;
  read: UseQueryResult<T | null>;
  put: UseMutationResult<unknown, Error, T>;
  remove: UseMutationResult<unknown, Error, void>;
}) {
  const [text, setText] = useState<string | null>(null);
  const [parseError, setParseError] = useState<string | null>(null);
  const current = read.data;

  const stage = () => {
    try {
      const body = JSON.parse(text ?? "") as T;
      setParseError(null);
      put.mutate(body, { onSuccess: () => setText(null) });
    } catch (e) {
      setParseError(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div className="page" style={{ maxWidth: 1100 }}>
      <PageHead title={title} sub={sub}>
        <Pill tone="a">Restarts Trino</Pill>
      </PageHead>
      <ErrorNote error={read.error} />
      <section className="card">
        <div className="chd">
          <span className="ct mono">{path}</span>
          <span className="sp" />
          {text === null && current !== undefined && (
            <button
              type="button"
              className="btn btn--sm"
              onClick={() => setText(JSON.stringify(current ?? example, null, 2))}
            >
              {current === null ? "Create" : "Edit"}
            </button>
          )}
        </div>
        {current === undefined ? (
          <div className="cp">
            <Loading what={title.toLowerCase()} />
          </div>
        ) : text !== null ? (
          <div className="cp stack">
            <textarea
              className="inp mono"
              aria-label={path}
              value={text}
              onChange={(e) => setText(e.target.value)}
              style={{ minHeight: 360 }}
              spellCheck={false}
            />
            {parseError && <div className="note note--red note--flush">Not JSON: {parseError}</div>}
            <ErrorNote error={put.error} />
          </div>
        ) : current === null ? (
          <div className="cp muted">Not configured: Trino uses its defaults.</div>
        ) : (
          <pre className="code">{JSON.stringify(current, null, 2)}</pre>
        )}
        <div className="cft">
          {text !== null ? (
            <>
              <button type="button" className="btn pri" disabled={put.isPending} onClick={stage}>
                Stage
              </button>
              <button type="button" className="btn" onClick={() => setText(null)}>
                Cancel
              </button>
            </>
          ) : (
            current !== null &&
            current !== undefined && (
              <button type="button" className="btn dng" disabled={remove.isPending} onClick={() => remove.mutate()}>
                Remove the file
              </button>
            )
          )}
          <ErrorNote error={remove.error} />
        </div>
      </section>
    </div>
  );
}
