import { Link } from "react-router-dom";
import type { S } from "../api/client";
import { useClearHalt, useDelivery, useHistory } from "../api/queries";
import { useIdentity } from "../auth/useAuth";
import { deliveryPill } from "../shell/Shell";
import { dayTime } from "../ui/format";
import { Pill, type Tone } from "../ui/Pill";
import { ErrorNote, Loading, PageHead } from "../ui/States";

const PHASE: Record<string, { tone: Tone; label: string }> = {
  waiting: { tone: "b", label: "Waiting for the lock" },
  syncing: { tone: "b", label: "Syncing" },
  succeeded: { tone: "g", label: "Synced" },
  failed: { tone: "r", label: "Failed" },
  abandoned: { tone: "x", label: "Skipped: reverted" },
};

/**
 * Where each cluster stands: the commit it last took, how its sync went, and why it failed.
 * Delivery writes this; Apchi reads it and reverts a commit a cluster failed.
 */
export function OverviewScreen() {
  const delivery = useDelivery();
  const history = useHistory(5);
  const pill = deliveryPill(delivery.data);

  return (
    <div className="page">
      <PageHead
        title="Overview"
        sub="Each cluster syncs every merged change in turn. A change a cluster fails is reverted."
      >
        <Pill tone={pill.tone} dot>
          {pill.text}
        </Pill>
      </PageHead>
      <ErrorNote error={delivery.error} />
      {delivery.data === undefined ? (
        !delivery.error && <Loading what="delivery" />
      ) : (
        <>
          {delivery.data.halted && <HaltCard reason={delivery.data.halted} />}
          <div className="row">
            {delivery.data.clusters.map((c) => (
              <ClusterCard key={c.cluster} cluster={c} change={delivery.data.change} />
            ))}
          </div>
          <p className="sm muted" style={{ margin: 0 }}>
            <span className="mono">main</span> is at <span className="mono">{delivery.data.main.slice(0, 12)}</span>,
            merged {dayTime(delivery.data.merged_at)}. A cluster still on an older commit long after that was
            not picked up by Argo CD, whose own view has the reason.
          </p>
        </>
      )}

      <section className="card">
        <div className="chd">
          <span className="ct">Recent changes</span>
          <span className="sp" />
          <Link className="btn btn--sm" to="/history">
            All history
          </Link>
        </div>
        <ErrorNote error={history.error} flush={false} />
        <HistoryTable commits={history.data} />
      </section>
    </div>
  );
}

function ClusterCard({ cluster, change }: { cluster: S["ClusterStatus"]; change: string | null }) {
  const phase = PHASE[cluster.phase ?? ""] ?? { tone: "x" as Tone, label: "No sync reported yet" };
  const behind = cluster.change != null && cluster.change !== change;
  return (
    <section className="card" style={{ flex: "1 1 340px", minWidth: 0 }} aria-label={cluster.cluster}>
      <div className="chd">
        <span className="ct mono">{cluster.cluster}</span>
        <span className="sp" />
        <Pill tone={phase.tone} dot>
          {phase.label}
        </Pill>
      </div>
      <div className="cp kv">
        <span className="k">Change</span>
        <span className="v mono">
          {cluster.change?.slice(0, 12) ?? "—"}
          {behind && cluster.phase !== "abandoned" && " (not main yet)"}
        </span>
        <span className="k">Step</span>
        <span className="v">{cluster.step ?? "—"}</span>
        <span className="k">Updated</span>
        <span className="v">{cluster.updated ? dayTime(cluster.updated) : "—"}</span>
      </div>
      {cluster.summary && <div className="note">{cluster.summary}</div>}
      {cluster.message && <div className="note note--red">{cluster.message}</div>}
      {cluster.logs && (
        <details style={{ margin: "0 15px 15px" }}>
          <summary className="sm">The failing pods' last log lines</summary>
          <pre className="code" style={{ marginTop: 8, maxHeight: 360, overflow: "auto" }}>
            {cluster.logs}
          </pre>
        </details>
      )}
    </section>
  );
}

function HaltCard({ reason }: { reason: string }) {
  const identity = useIdentity();
  const clear = useClearHalt();
  return (
    <section className="card">
      <div className="chd">
        <Pill tone="r" dot>
          Halted
        </Pill>
        <span className="ct">A revert failed to sync too</span>
      </div>
      <div className="cp stack" style={{ gap: 10 }}>
        <p style={{ margin: 0 }}>{reason}</p>
        <p className="sm muted" style={{ margin: 0 }}>
          Two failures in a row mean the cause is not the configuration. Once the platform has
          fixed it and the clusters sync again, an Admin clears the halt and Applies resume.
        </p>
        {identity.data?.role === "admin" && (
          <div>
            <button type="button" className="btn dng-solid" disabled={clear.isPending} onClick={() => clear.mutate()}>
              Clear the halt
            </button>
          </div>
        )}
        <ErrorNote error={clear.error} />
      </div>
    </section>
  );
}

export function HistoryTable({ commits }: { commits: S["HistoryEntry"][] | undefined }) {
  if (commits === undefined) return <div className="cp"><Loading what="the history" /></div>;
  if (commits.length === 0) return <div className="cp muted">Nothing has been applied yet.</div>;
  return (
    <div className="tbl-wrap">
      <table>
        <thead>
          <tr>
            <th>When</th>
            <th>Commit</th>
            <th>By</th>
            <th>What</th>
          </tr>
        </thead>
        <tbody>
          {commits.map((c) => (
            <tr key={c.sha}>
              <td style={{ whiteSpace: "nowrap" }}>{dayTime(c.date)}</td>
              <td className="mono">{c.sha.slice(0, 12)}</td>
              <td>{c.author}</td>
              <td className="mono" style={{ whiteSpace: "pre-wrap" }}>
                {c.message.startsWith("Revert ") ? <Pill tone="a">Revert</Pill> : null} {c.message}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
