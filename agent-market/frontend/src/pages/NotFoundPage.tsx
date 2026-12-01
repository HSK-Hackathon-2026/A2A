import { useLocation } from "react-router-dom";
import { EmptyState, LinkButton } from "../components/ui";
import { useDocumentTitle } from "../lib/hooks";
import { SERVICE, serviceOf } from "../lib/service";

export default function NotFoundPage() {
  useDocumentTitle("Page not found");
  const service = serviceOf(useLocation().pathname);
  const meta = SERVICE[service];
  return (
    <div className="container page">
      <EmptyState
        icon="🧭"
        title="Page not found"
        description={`Check the address or go back to ${meta.name} home.`}
        action={<LinkButton to={meta.home}>{meta.name} home</LinkButton>}
      />
    </div>
  );
}
