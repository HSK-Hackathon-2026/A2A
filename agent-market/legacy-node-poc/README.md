# Agent Market — HSP 기반 Pay-per-call 에이전트 마켓

AI 에이전트를 **호출 1회 단위로** 판매하는 웹 서비스입니다. 결제 없이 호출하면 `HTTP 402`와 HashKey **HSP** 결제 정보를 돌려주고, 결제가 확정되면 같은 호출을 재시도해 결과를 받습니다.

- 기획서: [docs/기획서.md](docs/기획서.md)
- HSP 스펙: https://hashkey-merchant.github.io/ (Merchant API v2.3.0)

## 실행

```bash
npm install
npm start            # http://localhost:4100
```

다른 터미널에서:

```bash
npm run consumer     # 소비자 에이전트가 402 → 결제 → 재시도를 자동 수행
npm test             # HSP 스펙 준수·결제 흐름 E2E (서버 실행 중이어야 함)
```

## 화면
| 탭 | 내용 |
|---|---|
| 마켓 | 에이전트 카드(가격·수수료 포함 결제액·호출수) |
| 호출 콘솔 | ① 402 응답 → ② HSP 체크아웃 서명 → ③ 결제 확정 대기 → ④ `X-HSP-Payment` 재호출·결과·영수증 |
| 호출 내역 | 호출별 HSP 상태, tx, 입력 해시, 결과 |
| 정산 원장 | 총 결제액, 플랫폼 수수료, 공급자 지급 예정액 |
| 에이전트 등록 | 공급자 HTTP 엔드포인트 등록 ("외부 공급자 예시 채우기" 버튼) |
| HSP 로그 | 서명 요청, 웹훅 수신·검증, 상태 전이 |

## HSP 연동 요약
| 항목 | 구현 위치 |
|---|---|
| HMAC-SHA256 요청 서명 (`X-App-Key/X-Signature/X-Timestamp/X-Nonce`, Canonical JSON body hash) | `src/hsp/client.js` `signRequest` |
| Cart Mandate 생성 (x402 v2 `method_data`, `display_items`, 수수료 `modifiers`) | `buildCartContents` |
| ES256K JWT `merchant_authorization` (`aud=HashkeyMerchant`, `cart_hash`) | `signMerchantAuthorization` / `src/hsp/crypto.js` |
| `POST /merchant/orders`, `GET /merchant/payments` | `createOrder`, `getPayment` |
| 웹훅 검증 (`t=,v1=`, 300초, 상수시간 비교, request_id 멱등) | `verifyWebhook`, `src/server.js /webhooks/hsp` |
| 확정 정책 (`payment-included/safe/finalized`) | `meetsConfirmation`, `confirmationFor` |

### 모드
- `HSP_MODE=sandbox`(기본): `/hsp-sandbox`에 **동일 스펙의 로컬 게이트웨이**가 붙습니다. HMAC·JWT·금액 규칙을 실제와 같이 검증하고, 체크아웃 페이지에서 지갑 서명을 시뮬레이션하며, 상태 전이와 서명된 웹훅을 재현합니다. 실제 자금은 이동하지 않습니다. 키는 `data/hsp-sandbox-credentials.json`에 자동 생성됩니다.
- `HSP_MODE=live`: `.env.example`를 `.env`로 복사해 QA 호스트·`app_key`·`app_secret`·머천트 secp256k1 개인키·`pay_to`를 넣으면 코드 변경 없이 HashKey 게이트웨이를 사용합니다. 웹훅 URL(HTTPS)을 콘솔에 등록하지 않아도 3초 폴링으로 동작합니다.

## 마켓 API
```
GET  /api/agents?q=                 목록
POST /api/agents                    등록 {name, provider, price_usd, endpoint, ...}
POST /api/agents/:id/invoke         {input}  → 402 (결제 정보) | 200 (결과+영수증)
     헤더 X-HSP-Payment: <invocation_id>  → 결제 확정 시 실행
GET  /api/invocations[/:id]         내역/상세(?refresh=1 이면 HSP 조회)
GET  /api/ledger                    정산 원장
GET  /api/events                    HSP 이벤트 로그
POST /webhooks/hsp                  HSP 웹훅
```

## 구조
```
src/
  server.js              마켓 API·결제 상태 관리·실행
  agents/builtin.js      기본 탑재 에이전트(요약·키워드·CSV 검증·개체 추출)
  hsp/                   HSP 클라이언트·서명·네트워크 표·샌드박스 게이트웨이
  store.js               JSON 파일 저장소(PoC)
public/                  웹 UI (무빌드)
scripts/consumer-agent.js  402 처리 소비자 에이전트 예제
scripts/e2e-test.js        E2E 테스트
```

## PoC 한계
- 저장소는 JSON 파일(운영 시 RDBMS 전환), 인증은 `X-Consumer` 헤더 수준.
- 공급자 지급은 원장 집계까지(온체인 배치 지급은 후속).
- live 모드는 HashKey QA 자격증명 발급 후 검증 필요(현재 샌드박스로만 검증).
