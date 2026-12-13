import { useState } from "react";
import { Link, NavLink, Outlet, useLocation } from "react-router-dom";
import type { S } from "../api/client";
import { useApplyStatus, useDelivery, useReset, useReview } from "../api/queries";
import { useIdentity, useLogout } from "../auth/useAuth";
import { Dialog } from "../ui/Dialog";
import { plural } from "../ui/format";
import { Icon, Logo, type IconName } from "../ui/Icon";
import { Pill, type Tone } from "../ui/Pill";
import { ErrorNote } from "../ui/States";

/**
 * The frame around every screen: where delivery stands, what the Candidate holds, and the
 * way to apply it. The Candidate bar is on every screen, because a staged change nobody can
 * see from where they are working is the failure this console exists to prevent.
 */
export function Shell() {
  const identity = useIdentity();
  const [menu, setMenu] = useState(false);
  const location = useLocation();
  const [path, setPath] = useState(location.pathname);
  if (path !== location.pathname) {
    // A screen was chosen: fold the phone menu away again.
    setPath(location.pathname);
    setMenu(false);
  }

  return (
    <div className="app">
      <TopBar identity={identity.data} menu={menu} onMenu={() => setMenu((m) => !m)} />
      <Halt />
      <CandidateBar />
      <div className="body">
        <Sidebar open={menu} admin={identity.data?.role === "admin"} />
        <main className="main" id="main">
          <Outlet />
        </main>
      </div>
    </div>
  );
}

/** Where every cluster stands against `main`, in one pill. */
export function deliveryPill(delivery: S["Delivery"] | undefined): { tone: Tone; text: string } {
  if (delivery === undefined) return { tone: "x", text: "Reading delivery…" };
  if (delivery.halted) return { tone: "r", text: "Delivery halted" };
  const clusters = delivery.clusters;
  if (clusters.some((c) => c.change === delivery.change && c.phase === "failed")) {
    return { tone: "r", text: "A sync failed" };
  }
  const current = clusters.filter((c) => c.change === delivery.change && c.phase === "succeeded");
  if (current.length === clusters.length) {
    return { tone: "g", text: `${plural(clusters.length, "cluster")} on ${delivery.main.slice(0, 8)}` };
  }
  return { tone: "b", text: `Delivering · ${current.length} of ${clusters.length} done` };
}

function TopBar({
  identity,
  menu,
  onMenu,
}: {
  identity: S["Identity"] | undefined;
  menu: boolean;
  onMenu: () => void;
}) {
  const logout = useLogout();
  const delivery = useDelivery();
  const pill = deliveryPill(delivery.data);

  return (
    <header className="top">
      <button type="button" className="btn btn--sm menu-btn" aria-expanded={menu} aria-controls="main-nav" onClick={onMenu}>
        Menu
      </button>
      <Link to="/" style={{ display: "flex", alignItems: "center", gap: 9, textDecoration: "none" }}>
        <Logo />
        <span className="wordmark">apchi</span>
      </Link>
      <span className="vr" aria-hidden="true" />
      <Link to="/" style={{ textDecoration: "none" }}>
        <Pill tone={delivery.isError ? "r" : pill.tone} dot>
          {delivery.isError ? "Apchi could not read delivery" : pill.text}
        </Pill>
      </Link>
      <span className="sp" />
      {identity !== undefined && (
        <span style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <span className="av" aria-hidden="true">
            {identity.subject.slice(0, 1).toUpperCase()}
          </span>
          <span style={{ fontSize: 12.5, fontWeight: 550 }}>{identity.subject}</span>
          <span className="sm muted">{identity.role === "admin" ? "Admin" : "Operator"}</span>
        </span>
      )}
      {/* `none` mode has no session to end. */}
      {identity !== undefined && identity.via !== "none" && (
        <button
          type="button"
          className="ib"
          aria-label="Sign out"
          title="Sign out"
          onClick={() => logout.mutate()}
          disabled={logout.isPending}
        >
          <Icon name="signOut" />
        </button>
      )}
    </header>
  );
}

/** A revert that failed to sync too stops every Apply; nobody should miss that. */
function Halt() {
  const delivery = useDelivery();
  const halted = delivery.data?.halted;
  if (!halted) return null;
  return (
    <div className="alarm" role="alert">
      <div>
        <div className="alarm__title">Delivery is halted</div>
        <div className="alarm__detail">
          {halted}. Nothing can be applied until the cause is fixed and an Admin clears the halt.
        </div>
      </div>
      <Link className="btn" to="/">
        See the clusters
      </Link>
    </div>
  );
}

function CandidateBar() {
  const review = useReview();
  const status = useApplyStatus();
  const reset = useReset();
  const [confirm, setConfirm] = useState(false);

  if (review.error != null) {
    return (
      <div className="bar bar--quiet">
        <ErrorNote error={review.error} />
      </div>
    );
  }
  if (review.data === undefined) {
    return (
      <div className="bar bar--quiet">
        <span className="sm">Reading the Candidate…</span>
      </div>
    );
  }
  const changes = review.data.changes.length;
  if (status.data?.state === "pending") {
    return (
      <div className="bar bar--locked">
        <Pill tone="b" dot>
          Applying
        </Pill>
        <span className="sm">
          Validating {plural(changes, "change")} on a throwaway Trino in the merge request's
          pipeline; it merges once that passes.
        </span>
        <Link className="btn" to="/review" style={{ marginLeft: "auto" }}>
          Follow it
        </Link>
      </div>
    );
  }
  if (changes === 0) {
    return (
      <div className="bar bar--quiet">
        <Pill tone="x">Nothing staged</Pill>
        <span className="sm">The Candidate is what the clusters run.</span>
      </div>
    );
  }

  return (
    <div className="bar">
      <span className="bic" aria-hidden="true">
        <Icon name="pencil" size={14} />
      </span>
      <div>
        <div style={{ fontSize: 13, fontWeight: 600, color: "var(--accent-ink)" }}>
          Staged in the Candidate — not on the clusters yet
        </div>
        <div className="mono" style={{ fontSize: 11.5, color: "var(--gray)" }}>
          {plural(changes, "file")} changed
          {review.data.merge_request !== null && (
            <>
              {" · "}
              <a href={review.data.merge_request} target="_blank" rel="noreferrer">
                merge request
              </a>
            </>
          )}
        </div>
      </div>
      <span style={{ display: "flex", flexWrap: "wrap", gap: 8, marginLeft: "auto" }}>
        <button type="button" className="btn" onClick={() => setConfirm(true)}>
          Discard
        </button>
        <Link className="btn pri" to="/review">
          <Icon name="check" size={14} width={2} />
          Review and apply
        </Link>
      </span>

      <Dialog
        open={confirm}
        onClose={() => setConfirm(false)}
        title="Discard everything staged?"
        actions={
          <>
            <button type="button" className="btn" onClick={() => setConfirm(false)}>
              Keep the changes
            </button>
            <button
              type="button"
              className="btn dng-solid"
              disabled={reset.isPending}
              onClick={() => reset.mutate(undefined, { onSuccess: () => setConfirm(false) })}
            >
              Discard {plural(changes, "change")}
            </button>
          </>
        }
      >
        <p style={{ margin: 0 }}>
          The merge request is closed and its branch deleted. Nothing that runs is touched.
        </p>
        <ErrorNote error={reset.error} />
      </Dialog>
    </div>
  );
}

function Item({
  to,
  icon,
  label,
  end,
  children,
}: {
  to: string;
  icon: IconName;
  label: string;
  end?: boolean;
  children?: React.ReactNode;
}) {
  return (
    <NavLink to={to} end={end} className={({ isActive }) => `ni${isActive ? " on" : ""}`}>
      <Icon name={icon} />
      <span className="lb">{label}</span>
      {children}
    </NavLink>
  );
}

/** Where each Section's files live, for the change counts beside each. */
const SECTIONS: ReadonlyArray<{ path: string; label: string; icon: IconName; files: string[] }> = [
  { path: "/catalogs", label: "Catalogs", icon: "catalogs", files: ["catalogs/"] },
  { path: "/permissions", label: "Permissions", icon: "shield", files: ["access-control/"] },
  { path: "/resource-groups", label: "Resource groups", icon: "groups", files: ["resource-groups/"] },
  { path: "/certificate-mapping", label: "Certificate mapping", icon: "mapping", files: ["certificate-mapping/"] },
  { path: "/certificates", label: "Client certificates", icon: "key", files: ["certificates/"] },
];

function Sidebar({ open, admin }: { open: boolean; admin: boolean }) {
  const review = useReview();
  const changed = (prefixes: string[]) =>
    (review.data?.changes ?? []).filter((c) => prefixes.some((p) => c.path.startsWith(p))).length;
  const total = review.data?.changes.length ?? 0;

  return (
    <nav className={`side${open ? " open" : ""}`} id="main-nav" aria-label="Main">
      <div style={{ paddingTop: 6 }}>
        <Item to="/" end icon="overview" label="Overview" />
        <Item to="/review" icon="candidate" label="Review and apply">
          {total > 0 && <span className="bdg">{total}</span>}
        </Item>
      </div>
      <div className="gl">Configuration</div>
      {SECTIONS.map((s) => {
        const n = changed(s.files);
        return (
          <Item key={s.path} to={s.path} icon={s.icon} label={s.label}>
            {n > 0 && <span className="bdg">{n}</span>}
          </Item>
        );
      })}
      <div className="gl">Operations</div>
      <Item to="/history" icon="clock" label="History" />
      {admin && (
        <>
          <div className="gl">Admin</div>
          <Item to="/admin/server-configuration" icon="sliders" label="Server configuration">
            {changed(["server/"]) > 0 && <span className="bdg">{changed(["server/"])}</span>}
          </Item>
          <Item to="/admin/raw-files" icon="file" label="Raw files">
            {changed(["raw/"]) > 0 && <span className="bdg">{changed(["raw/"])}</span>}
          </Item>
        </>
      )}
    </nav>
  );
}
