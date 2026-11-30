import { EmptyState, LinkButton } from "../components/ui";
import { useDocumentTitle } from "../lib/hooks";

export default function NotFoundPage() {
  useDocumentTitle("페이지 없음");
  return (
    <div className="container page">
      <EmptyState
        icon="🧭"
        title="페이지를 찾을 수 없습니다"
        description="주소를 확인하거나 마켓 홈으로 돌아가세요."
        action={<LinkButton to="/">마켓 홈</LinkButton>}
      />
    </div>
  );
}
