// The switch between the two services: one toggle, at the top right of both AgentPort (in its header) and Delego
// (in its top bar), so it is always found in the same place.
import { Link } from "react-router-dom";
import { SERVICE, type ServiceId } from "../lib/service";
import { ServiceMark } from "./Brand";
import { cx } from "./ui";

const ORDER: ServiceId[] = ["agentport", "delego"];

export function ServiceToggle({ current }: { current: ServiceId }) {
  return (
    <nav className={cx("svc-toggle", `on-${current}`)} aria-label="Switch service">
      <span className="svc-toggle-thumb" aria-hidden="true" />
      {ORDER.map((s) => (
        <Link
          key={s}
          to={SERVICE[s].home}
          className={cx("svc-toggle-opt", s === current && "active")}
          aria-current={s === current ? "page" : undefined}
          title={s === current ? `${SERVICE[s].name} (current)` : `Switch to ${SERVICE[s].name}`}
        >
          <ServiceMark service={s} size={18} />
          <span className="svc-toggle-label">{SERVICE[s].name}</span>
        </Link>
      ))}
    </nav>
  );
}
