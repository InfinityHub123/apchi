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
 * What applying would change, file by file, and applying it: Apply opens the merge request,
 * whose pipeline runs the configuration on a throwaway Trino, and it merges once that passes.
 */
export function ReviewScreen() {
  const review = useReview();
  const status = useApplyStatus();
  const apply = useApply();
  const changes = review.data?.changes ?? [];
  const pending = status.data?.state === "pending" || apply.isPending;
  const failed = status.data?.state === "failure";

  return (
    <div className="page" style={{ maxWidth: 1100 }}>
      <PageHead
        title="Review and apply"
        sub="Applying opens the merge request: its pipeline runs these changes on a throwaway Trino, and they merge for delivery once it passes."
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
          {pending ? "Applying…" : failed ? "Apply again" : `Apply ${plural(changes.length, "change")}`}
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
  const log = status.pipeline && (
    <a href={status.pipeline} target="_blank" rel="noreferrer">
      The pipeline
    </a>
  );
  if (status.state === "pending") {
    return (
      <div className="note note--blue note--flush" role="status">
        Validating on a throwaway Trino in the merge request's pipeline; it merges once that
        passes. This takes a minute or two. {log}
      </div>
    );
  }
  return (
    <section className="card" aria-label="The last Apply">
      <div className="chd">
        {status.state === "success" ? (
          <Pill tone="g" dot>
            Passed
          </Pill>
        ) : (
          <Pill tone="r" dot>
            Refused
          </Pill>
        )}
        <span className="ct mono">{status.head?.slice(0, 12)}</span>
        <span className="sm muted">{status.description}</span>
      </div>
      {status.state === "success" ? (
        <div className="note">Merging. Each cluster syncs it in turn: the Overview follows them.</div>
      ) : (
        <div className="note note--red">
          The pipeline refused it, and nothing merged. Its log says which file and why. Fix it and
          apply again — or, if the cause has passed, such as a database that was down, apply
          again as it is: that runs the pipeline again. {log}
        </div>
      )}
    </section>
  );
}
