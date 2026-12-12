import { useApply, useApplyStatus, useReview } from "../api/queries";
import { plural } from "../ui/format";
import { Icon } from "../ui/Icon";
import { Pill } from "../ui/Pill";
import { ErrorNote, Loading, PageHead } from "../ui/States";

const ACTION = {
  created: { tone: "b", label: "Added" },
  updated: { tone: "b", label: "Changed" },
  removed: { tone: "r", label: "Removed" },
} as const;

/**
 * What applying would change, file by file, and applying it: Apchi runs the files on a
 * throwaway Trino and, if Trino accepts them, merges.
 */
export function ReviewScreen() {
  const review = useReview();
  const status = useApplyStatus();
  const apply = useApply();
  const changes = review.data?.changes ?? [];
  const pending = status.data?.state === "pending" || apply.isPending;

  return (
    <div className="page" style={{ maxWidth: 1100 }}>
      <PageHead
        title="Review and apply"
        sub="Applying runs these files on a throwaway Trino, then merges them for delivery."
      >
        {review.data?.merge_request && (
          <a className="btn" href={review.data.merge_request} target="_blank" rel="noreferrer">
            Open the merge request
          </a>
        )}
        <button
          type="button"
          className="btn pri"
          disabled={changes.length === 0 || pending}
          onClick={() => apply.mutate()}
        >
          <Icon name="check" size={14} width={2} />
          {pending ? "Applying…" : `Apply ${plural(changes.length, "change")}`}
        </button>
      </PageHead>
      <ErrorNote error={review.error ?? apply.error} />
      <Verdict status={status.data} />

      <section className="card">
        <div className="chd">
          <span className="ct">Changes</span>
        </div>
        {review.data === undefined ? (
          <div className="cp">
            <Loading what="the Candidate" />
          </div>
        ) : changes.length === 0 ? (
          <div className="cp muted">Nothing staged: the Candidate is what the clusters run.</div>
        ) : (
          <div className="tbl-wrap">
            <table>
              <tbody>
                {changes.map((c) => (
                  <tr key={c.path}>
                    <td style={{ width: 110 }}>
                      <Pill tone={ACTION[c.action].tone}>{ACTION[c.action].label}</Pill>
                    </td>
                    <td className="mono">{c.path}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

function Verdict({ status }: { status: ReturnType<typeof useApplyStatus>["data"] }) {
  if (status === undefined || status.state === "none") return null;
  if (status.state === "pending") {
    return (
      <div className="note note--blue note--flush" role="status">
        Validating on a throwaway Trino, then merging. This takes a minute or two.
      </div>
    );
  }
  return (
    <section className="card" aria-label="The last Apply">
      <div className="chd">
        {status.state === "success" ? (
          <Pill tone="g" dot>
            Applied
          </Pill>
        ) : (
          <Pill tone="r" dot>
            Refused
          </Pill>
        )}
        <span className="ct mono">{status.head?.slice(0, 12)}</span>
        <span className="sm muted">{status.description}</span>
      </div>
      {status.state === "success" && (
        <div className="note">Merged. Each cluster syncs it in turn: the Overview follows them.</div>
      )}
      {[...status.failures.map((f) => ["r", f] as const), ...status.warnings.map((f) => ["a", f] as const)].map(
        ([tone, f], i) => (
          <div key={i} className={`note ${tone === "r" ? "note--red" : "note--amber"}`}>
            {f.file && <div className="mono">{f.file}</div>}
            {f.reason}
          </div>
        ),
      )}
    </section>
  );
}
