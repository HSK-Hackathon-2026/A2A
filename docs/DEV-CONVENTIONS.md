# 개발 규약 (HSP2026 Projects)

이 저장소에는 HSP(HashKey Settlement Platform) 위에서 동작하는 AI 에이전트 결제 서비스(Agent Market)와 HSP Gateway 샌드박스가 들어 있습니다. 지출 정책 가드는 Agent Market의 대화형 에이전트에 내장되어 있습니다.

| 폴더 | 역할 | 백엔드 포트 | Vite 개발 서버 |
|---|---|---|---|
| `hsp-gateway-sandbox/` | HSP Gateway 샌드박스. HashKey Merchant API v2.3.0 호환 merchant API, 결제자 pay-mandate API, 체크아웃, 웹훅. 체인은 시뮬레이션(기본) 또는 HashKey Chain 테스트넷 실거래(`CHAIN_MODE=hashkey-testnet`, `hsp_gateway/onchain.py`). `HSP_UPSTREAM_URL` 이면 실제 HashKey HSP 앞단의 live 브리지(`hsp_gateway/upstream.py`, 고정 IP 프록시 `HSP_PROXY_URL`) | 4000 | – |
| `agent-market/` | Pay-per-call 에이전트 마켓, MandatePay MCP 서버(`/mcp`)·OpenAI 호환 API(`/v1`), gemma4 대화형 에이전트, **내장 지출 정책 가드**(`backend/agent_market/guard/`: 지갑 키 보관, 정책 평가, 서명 단계 차단, 승인, 환불·정산 서명, 결정 로그) | 4100 | 5100 |
| `shared/hspkit/` | 공통 Python 패키지 | – | – |

## 공통 Python 패키지 `hspkit`

| 모듈 | 내용 |
|---|---|
| `runtime.HspRuntime` | 서비스 초기화를 한 번에 처리합니다. 주입받은 가드 클라이언트(`guard=`, Agent Market은 내장 가드의 `EmbeddedGuard.client()`)로 가맹점마다 treasury 지갑을 만들고, HSP 가맹점을 등록(샌드박스)하고, Paywall과 웹훅 라우터(`/webhooks/hsp/{key}`)를 붙입니다. `agent_wallet()`, `paying_client()`, `refund()` 도 제공합니다. |
| `x402.Paywall` | 제공자 쪽 402 처리. `create()`로 HSP 주문(Cart Mandate)을 만들고, `requirement()`가 402 본문을 만들고, `verify(payment_id)`로 결제를 확인하고, `receipt()`로 영수증을 냅니다. `create(methods=[...])`로 결제 수단을 지정할 수 있습니다. |
| `x402.PayingClient` | 소비자 쪽 402 처리. 402를 받으면 가드에 `authorize`를 요청하고, `X-HSP-Payment` 헤더를 붙여 재시도합니다. 단계마다 `mandate → guard → sign → hsp → result` 이벤트를 냅니다. `request(..., simulate="fail")`을 쓰면 샌드박스에서 온체인 실패를 재현합니다(가드가 `X-Sandbox-Simulate`로 전달). |
| `guard_client.GuardClient` | 가드 프로토콜 클라이언트. 정책 위반이면 `PaymentBlocked`(403), 승인이 필요하면 `ApprovalPending`(202)을 던집니다. `transport=` 로 전송을 바꿀 수 있고, Agent Market은 프로세스 내 ASGI 전송으로 내장 가드를 부릅니다. |
| 환불 크레딧 | 가드가 검증한 환불(`purpose=refund`)이 끝나면 원결제 지갑의 일일 지출과 예산 범위(scope)를 환불액만큼 되돌립니다. |
| `policy` | `SpendPolicy`와 순수 평가 엔진. 위반 코드: PER_TX_LIMIT, DAILY_LIMIT, SCOPE_BUDGET, RECIPIENT_NOT_ALLOWED, CART_EXPIRED, CART_EXPIRING, CART_TTL_TOO_LONG, MERCHANT_SIGNATURE, VELOCITY, DUPLICATE_CART, WALLET_FROZEN, APPROVAL_THRESHOLD 등 |
| `llm.LlmClient` | 기본은 **OpenAI 호환 Chat Completions API**(`{LLM_BASE_URL}/v1/chat/completions`, 표준 `tools`/`tool_calls`)로 Ollama `gemma4:26b-a4b-it-q4_K_M` 을 호출합니다. Ollama면 `reasoning_effort: "none"` 으로 thinking을 끄고, keep-alive를 네이티브 API로 갱신합니다. `LLM_API=ollama` 면 네이티브 `/api/chat`. 이전 형식의 대화 기록(도구 호출 id 없음)은 `to_openai_messages()` 가 변환합니다. `tool_message(name, payload, call_id)` 에 도구 호출 id를 넘기는 것을 권장합니다. `LLM_DISABLED=1`이면 LLM을 쓰지 않는 결정적 폴백 경로를 탑니다. |
| `mandatepay` | MandatePay 표준 참조 구현([standards/MandatePay-v0.1.md](standards/MandatePay-v0.1.md)). `spec`(객체·상수), `server.MandatePayServer`(MCP 서버 확장), `client.MandatePayClient`·`GuardPayer`·`LocalKeyPayer`(MCP 클라이언트 확장과 결제자), `openai_binding`(OpenAI 오류·청크·`MandatePayTransport`), `settle`(서명된 Mandate 중계). |
| `db.Database` | SQLite 헬퍼(WAL, dict row) |
| `web.mount_spa` | 빌드된 React SPA 서빙. 모든 API 라우트를 등록한 뒤 마지막에 호출합니다. |
| `testing.UvicornThread` | 테스트용 in-process 서버 실행기 |

## 결제 흐름

온체인 실행 위치는 게이트웨이의 `CHAIN_MODE` 로 정합니다.
- `simulated`: SQLite 체인
- `hashkey-testnet`: relayer가 USDC `transferWithAuthorization` 을 HashKey Chain 테스트넷에 방송합니다.
- 결제자 쪽 서명 형식(EIP-3009 EIP-712)은 두 모드에서 같습니다.
- 실제 HSP와 연동할 때는 Agent Market을 `HSP_MODE=live` 로, 게이트웨이를 `HSP_UPSTREAM_URL` 브리지로 실행합니다. HSP API는 브리지가 고정 IP로 HashKey에 전달하고, 환불·정산은 브리지 relayer가 실행합니다. Agent Market은 시작할 때 게이트웨이 `/healthz` 의 `upstream` 으로 브리지인지 확인합니다. 브리지일 때만 가드의 treasury 이체를 켭니다.

```
제공자 API ─(HTTP 402 + Cart Mandate)→ 사용자 에이전트(PayingClient / MandatePay GuardPayer)
   → 내장 Spend Guard: Cart Mandate 조회·가맹점 JWT 검증·정책 평가
       ├ 위반 → 403, 서명하지 않음 (서명 단계 차단)
       ├ 승인 필요 → 202, 사람 승인 후 실행
       └ 허용 → 보관 키로 Payment Mandate 를 EIP-712 서명 → HSP Gateway /api/v1/payment/pay-mandate
   → Gateway 검증 → 온체인 실행(included → safe → finalized) → 가맹점에 웹훅
   → 사용자 에이전트가 X-HSP-Payment 헤더로 재시도 → 결과 + 영수증(tx hash)
```

UI에서는 결제 단계를 `Cart Mandate(402) → 정책 검사 → 지갑 서명(EIP-712) → HSP Gateway(온체인) → 결과` 순서로 보여줍니다. tx는 `http://localhost:4000/flow/{flow_id}` 링크로 연결합니다.

MCP와 OpenAI 호환 API에서는 같은 흐름을 MandatePay 표준 메시지로 주고받습니다.
- 결제 요구: MCP 확장 전용 결과(또는 x402 `isError`) / HTTP 402 + `PAYMENT-REQUIRED`
- 결제 증명: `tools/call` `_meta` / `PAYMENT-SIGNATURE`
- 영수증: 결과 `_meta` / `PAYMENT-RESPONSE`

새 서비스에 유료 MCP 도구를 붙일 때는 `MandatePayServer(backend)` 확장을 쓰고, `PaidToolBackend`(`is_paid`, `call`)만 구현합니다.

## 코딩 규칙

- **Python 버전과 패키지 구조**
  - Python 3.14. 개발용 가상환경은 저장소 루트의 `.venv` 입니다.
  - 각 백엔드는 `<project>/backend/pyproject.toml` 과 패키지(`agent_market`, `hsp_gateway`)로 구성합니다.
  - 설치: `.venv/bin/pip install -e <project>/backend --no-deps`
- **FastAPI 주의사항**
  - `from __future__ import annotations` 를 쓰는 파일에서는 pydantic 요청 모델을 반드시 **모듈 최상위**에 정의합니다. 함수 안에 정의하면 FastAPI가 body를 query로 오인합니다.
  - 앱 팩토리는 `create_app(data_dir=None, public_url=None, gateway_url=None)` 형태로 만들어 테스트에서 주입할 수 있게 합니다. 가드 데이터는 `DATA_DIR/guard/` 에 둡니다.
  - `__main__.py` 는 `PORT`, `DATA_DIR`, `HOST`(기본 127.0.0.1) 환경변수를 읽습니다.
- **인증·권한 (Agent Market `auth.py`)**
  - 새 API에는 단계에 맞는 의존성을 붙입니다.
    - 조회: `Depends(current)` (`read`)
    - 결제·상태 변경: `Depends(actor)` (`pay`)
    - 정책·승인·동결·토큰처럼 사람만 해야 하는 작업: `Depends(human)`
    - 운영 작업: `Depends(admin)`
  - `human` 은 API 토큰을 거부합니다. 쿠키 세션이면 `X-CSRF-Token` 헤더가 `am_csrf` 쿠키와 같은지 확인합니다. 프론트엔드에서 `api.ts` 의 `request()` 를 쓰면 이 헤더가 자동으로 붙습니다.
  - MCP 도구는 사용자를 `principal(ctx, "read")` 또는 `principal(ctx)`(`pay`)로 구합니다. `pay` 가 없으면 위임 결제를 하지 않습니다.
- **정적 검사와 테스트 실행** (모두 저장소 루트에서)
  - 린트: `.venv/bin/ruff check <path>` (루트 `ruff.toml`)
  - 테스트: `.venv/bin/python -m pytest -q <project>/backend/tests`
  - 테스트는 자체 Gateway를 빈 포트에 띄우고(가드는 앱에 내장) 서로 간섭하지 않게 합니다. `UvicornThread` 와 `tmp_path` 를 사용합니다. 테스트 코드에서 가드 프로토콜이 필요하면 `app.state.guard.client("agent-market")` 를 씁니다.
  - 실제 gemma4를 호출하는 테스트에는 `@pytest.mark.llm` 을 붙이고, Ollama가 없으면 skip 합니다.
  - 실제 HashKey Chain 테스트넷을 부르는 테스트에는 `@pytest.mark.network` 를 붙입니다.
    - `eth_call` 같은 읽기 전용 호출만 씁니다.
    - RPC에 닿지 않으면 skip 합니다.
  - 온체인 모드 흐름은 `hsp_gateway.testing.FakeHskChain`(`httpx.MockTransport`)으로 검증합니다. 게이트웨이를 `create_app(..., chain_mode="hashkey-testnet", rpc_transport=...)` 로 띄웁니다.
    - `FakeHskChain` 은 게이트웨이가 head를 조회할 때(`eth_blockNumber`)만 블록을 만듭니다. `/sandbox/chain/transfer` 는 브로드캐스트 직후 응답하므로, 잔액을 검사하기 전에 `/sandbox/chain/txs/{hash}` 가 `included` 가 될 때까지 기다립니다(`_wait_tx`). 기다리지 않으면 가끔 실패합니다.
  - live 브리지는 HSP 역할의 게이트웨이를 하나 더 띄우고 `create_app(..., upstream_url=hsp.url, upstream_proxy=RecordingProxy().url, upstream_credentials=(app_key, app_secret))` 로 검증합니다. `RecordingProxy`(`hsp_gateway.testing`)가 고정 IP 프록시를 대신하며, 지나간 요청을 `seen(path)` 로 확인합니다.
  - 실제 HSP(QA)에는 인증 없는 읽기 요청만 보내고(`network` 표시), 자격증명을 테스트 코드에 넣지 않습니다.
- **프론트엔드**
  - 스택: React 19, React Router 7, TypeScript 5.9, Vite 7. `marked` 와 `dompurify` 를 쓸 수 있습니다.
  - 루트 npm workspaces로 한 번에 설치되어 있으며, 새 의존성은 추가하지 않습니다.
  - 빌드: `npm run build -w <project>/frontend`. 백엔드가 `frontend/dist` 를 서빙합니다.
- **UI 문구와 브랜딩**
  - UI는 한국어로 씁니다.
  - 특정 회사 브랜딩은 쓰지 않습니다.
  - 실존 기관의 이름이나 로고를 복제하지 않습니다.
- **실행 스크립트**: `scripts/run-*.sh`, 미리보기 설정은 `.claude/launch.json`
