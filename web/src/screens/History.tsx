import { useHistory } from "../api/queries";
import { ErrorNote, PageHead } from "../ui/States";
import { HistoryTable } from "./Overview";

/** Every change applied, newest first: the configuration repository's own history. */
export function HistoryScreen() {
  const history = useHistory(200);
  return (
    <div className="page">
      <PageHead
        title="History"
        sub="Every applied change, named after who made it. A revert says which commit it undid and why."
      />
      <section className="card">
        <ErrorNote error={history.error} flush={false} />
        <HistoryTable commits={history.data} />
      </section>
    </div>
  );
}
