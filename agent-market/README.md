# Agent Market — HSP 기반 Pay-per-call 에이전트 마켓

검색·번역·이미지 생성 에이전트가 각자 가격표를 공개합니다. 사용자 에이전트(사람 UI, gemma4 대화형 에이전트, Claude MCP, OpenAI SDK)는 필요한 에이전트를 골라 호출하고, 호출할 때마다 아래 순서로 결제합니다.

1. Cart Mandate (결제 요구: MCP 결과 또는 HTTP 402)
2. 내장 지출 정책 가드(Spend Guard)의 정책 검사 → 통과 시에만 Payment Mandate EIP-712 서명
3. HSP Gateway 온체인 결제
4. 결제 증명과 함께 재호출 → 결과와 HSP 영수증 수신

지출 정책 가드는 **대화형 에이전트에 내장**되어 이 서비스 안에서 돌아갑니다(별도 서버·포트 없음). 키 보관, 서명 전 정책 검사, 사람 승인, 결정 로그, 킬 스위치를 맡고, 화면은 대화형 에이전트의 **지출 가드**(`/chat/guard`)와 채팅 오른쪽 패널의 **가드** 탭입니다. 설계는 [docs/지출-가드.md](docs/지출-가드.md) 에 있습니다.

결제는 이 저장소에서 정의한 **MandatePay** 표준(`org.hsp2026/mandatepay`)을 따릅니다. 표준은 두 경로에 같은 결제 객체를 씁니다.

- **Protocol**: MCP 확장. `/mcp`
- **API**: OpenAI 호환 API. `/v1`

명세는 [../docs/standards/MandatePay-v0.1.md](../docs/standards/MandatePay-v0.1.md), 웹에서는 http://localhost:4100/standards/mandatepay 에 있습니다.

- 기획서: [docs/기획서.md](docs/기획서.md)
- 지출 정책 가드: [docs/지출-가드.md](docs/지출-가드.md)
- 데모 시나리오: [docs/데모-시나리오.md](docs/데모-시나리오.md)
- 공통 규약: [../docs/DEV-CONVENTIONS.md](../docs/DEV-CONVENTIONS.md)

## 실행

저장소 루트에서 실행합니다. 처음 한 번은 `bash scripts/setup.sh` 를 먼저 실행하세요.

```bash
bash scripts/run-gateway.sh        # HSP Gateway 샌드박스  :4000
```

```bash
bash scripts/run-agent-market.sh   # Agent Market (지출 정책 가드 내장) :4100
```

전체를 한 번에 띄우려면 `bash scripts/dev-all.sh` 를 실행합니다.

- 웹: http://localhost:4100
- 데모 계정: `demo / demo1234`(사용자), `provider / provider1234`(공급자), `admin / admin1234`(운영자: 정산 실행·전체 원장)
- gemma4: Ollama에 `gemma4:26b-a4b-it-q4_K_M` 이 있으면 자동으로 사용합니다. 없으면 규칙 기반 폴백으로 동작합니다.

## MCP (MandatePay 확장)

MCP 서버는 Agent Market 안의 `http://localhost:4100/mcp`(Streamable HTTP)에 붙어 있습니다. 모든 스킬은 `skill_<id>` 유료 도구로 노출되고, 도구 `_meta` 에 가격표가 실립니다. 결제 방식은 클라이언트에 따라 자동으로 정해집니다.

| 클라이언트 | 방식 | 결제 |
|---|---|---|
| MandatePay 확장을 광고한 에이전트 (예: 대화형 에이전트의 gemma4) | native | 서버가 `payment-required` 결과를 주면 클라이언트가 자기 지갑(가드)으로 결제하고 `_meta` 결제 증명과 함께 재호출 |
| x402 v2 MCP 클라이언트 | x402 | `isError` PaymentRequired → `_meta["x402/payment"]` 로 재호출 |
| Claude Desktop / Code (토큰) | delegated | 서버가 토큰 사용자의 보관 지갑으로 가드를 거쳐 결제. 승인 필요 시 승인 링크(`/chat/guard?approval=…`) + `payment_status` 재개 |

Claude 연결:

1. 웹의 **MCP 연동** 메뉴(`/integrations`)에서 토큰을 발급합니다.
2. Claude Code (HTTP):

   ```bash
   claude mcp add --transport http agent-market http://localhost:4100/mcp --header "Authorization: Bearer <토큰>"
   ```

3. Claude Desktop 은 stdio 만 지원하므로, 웹이 보여주는 JSON 으로 stdio 프록시(`python -m agent_market.mcp_server`)를 등록합니다. 프록시는 `/mcp` 로 그대로 전달합니다.

MCP 도구:

| 구분 | 도구 |
|---|---|
| 탐색 (무료) | `market_search`, `market_agent_info`, `market_quote` |
| 유료 호출 | `skill_<id>` (스킬별), `market_call` (agent_id 지정) |
| 결제 상태 | `payment_status` (승인 대기 호출 재개, 결제는 됐지만 결과를 못 받은 건 수령) |
| 스킬 관리 (delegated) | `market_install`, `market_uninstall` |
| 지갑·내역 (delegated) | `wallet_status`, `spending_report`, `pending_approvals` |

## OpenAI 호환 API

`http://localhost:4100/v1` 은 OpenAI Chat Completions 형식입니다. 공식 OpenAI SDK 로 그대로 호출할 수 있습니다.

| 모델 | 설명 | 결제 |
|---|---|---|
| `skill/<id>` | 스킬 1회 호출 | 토큰 없음 → HTTP 402 + `PAYMENT-REQUIRED`, `PAYMENT-SIGNATURE`(또는 `X-HSP-Payment`)로 재요청 / 토큰 → 사용자 지갑에서 결제 |
| `agent-market/auto` | gemma4 사용자 에이전트. 필요한 스킬을 MCP + MandatePay 로 구매 | 토큰 필수. `mandatepay.budget_usd` 예산 안에서 결제. 스트리밍 시 결제 이벤트가 `chunk.mandatepay.event` 로 옴 |

```bash
curl -s http://localhost:4100/v1/models
```

```bash
curl -s http://localhost:4100/v1/chat/completions -H "Authorization: Bearer <토큰>" -H 'Content-Type: application/json' -d '{"model":"agent-market/auto","messages":[{"role":"user","content":"안녕하세요를 영어로 번역해줘"}],"mandatepay":{"budget_usd":"0.50"}}'
```

## 대화형 에이전트 (`/chat`) 와 지출 가드 (`/chat/guard`)

ChatGPT 같은 대화 화면입니다. 화면 → OpenAI 호환 스트리밍 API(`agent-market/auto`) → gemma4 에이전트 → MCP + MandatePay 로 스킬 구매 순서로 동작합니다. gemma4 는 Ollama 의 OpenAI 호환 엔드포인트(`/v1/chat/completions`)로 호출합니다.

- 오른쪽 패널
  - **가드**: 지갑 동결(킬 스위치), 이 대화의 세션 예산과 24시간 지출, 정책 요약·편집, 승인 대기, 이 대화의 가드 결정(검사 항목 상세)
  - **인스펙터**: MCP 메시지(`initialize`, `tools/list`, `payment-required`, 결제 증명 재호출, 영수증)와 LLM 단계
  - **API**: 이 채팅이 보내는 OpenAI 호환 요청
- **지출 가드 화면**(`/chat/guard`): 개요(허용·승인·차단 집계, 위반 코드, 채널별), 결정 로그, 승인, 정책(전체 항목 + 규칙 27개 설명), 세션 예산
- **지출 정책 화면**(`/policy`): 원하는 지출 방식을 말로 적으면 gemma4가 정책 초안으로 바꿉니다(모델이 없으면 규칙 기반 해석). 범위(스킬·카테고리별 자동 결제/사람 승인/구매 금지, 대상별 상한)와 방식(결제 경로별 허용/승인/금지, 허용 요일·시간대, 결제 토큰, 결제 빈도)을 직접 조정하고, 스킬 × 결제 경로 판정표로 미리 본 뒤 적용합니다.
- 에이전트는 `spend_guard_status` 도구로 가드 상태를 **읽기만** 합니다. 정책 변경·동결·승인은 사람만 화면에서 할 수 있습니다.

## 에이전트 업로드

- **Python 코드**: 최상위에 `def run(input): ...` 를 정의합니다. 예시는 [examples/agents/word_stats.py](examples/agents/word_stats.py) 입니다.
  - 일부 표준 라이브러리만 허용합니다.
  - 네트워크·파일 쓰기는 차단됩니다.
  - CPU 5초, 실행 10초 제한이 있습니다.
- **HTTP API**: POST 요청 본문은 `{"input": {...}, "invocation_id", "agent_id"}` 입니다.
  - 응답은 `{"output": ...}` 형식입니다.
  - 마켓이 `X-Market-Timestamp`, `X-Market-Signature = HMAC-SHA256(secret, "{ts}.{body}")` 헤더를 보내므로, 검증 예시를 참고해 서명을 확인합니다.
- **가격표**: `per_call`, `per_unit`(필드 길이 기준), `tiered`(등급별) 중 하나를 고릅니다. 플랫폼 수수료 10% 가 자동으로 더해집니다.

## 인증·권한

권한은 네 단계입니다. 아래 단계는 위 단계의 권한을 모두 포함합니다.

| 단계 | 주체 | 할 수 있는 일 |
|---|---|---|
| `read` | API 토큰 (항상 포함) | 지갑·가드 개요·결정 로그·승인 목록·호출 기록·원장(본인 것) 조회, MCP 조회 도구 |
| `pay` | API 토큰 (선택) | 결제·스킬 호출, 채팅 세션, 스킬 설치, 에이전트 등록, MCP 위임 결제, OpenAI API 결제 |
| 사람 | 웹 로그인 세션 | 지출 정책 변경·초기화, 결제 승인·거절, 지갑 동결/해제, API 토큰 발급·폐기 |
| 운영자 | `role=admin` 사람 세션 | 공급자 정산 실행, 전체 원장 조회 |

- **API 토큰**(`amk_…`)은 외부 에이전트(Claude, OpenAI SDK, 스크립트)에게 주는 자격입니다.
  - 권한 범위: `read` 는 항상 들어가고, `pay` 는 고를 수 있습니다.
  - 유효기간: 1~365일, 기본 30일입니다.
  - 폐기하면 그 즉시 무효가 됩니다. 만료·폐기된 토큰은 REST·MCP·OpenAI API 모두에서 401입니다.
  - 목록에는 앞자리(prefix)와 상태(`active`·`expired`·`revoked`)만 나옵니다. 비밀값은 발급할 때 한 번만 보여 줍니다.
  - 토큰으로는 사람 단계 작업을 할 수 없습니다(403). 에이전트가 자기 한도를 올리거나, 자기 결제를 승인하거나, 새 토큰을 만들 수 없습니다.
  - `pay` 가 없는 토큰으로 MCP 유료 도구를 부르면 위임 결제를 하지 않고, 익명 x402 클라이언트와 똑같이 결제 요구를 돌려줍니다.
- **쿠키 세션**: 로그인하면 `am_session`(HttpOnly)과 `am_csrf`(스크립트가 읽을 수 있음) 쿠키를 받습니다.
  - 쿠키로 인증한 사람 단계 요청은 `X-CSRF-Token` 헤더가 `am_csrf` 값과 같아야 합니다(double-submit).
  - `Authorization: Bearer` 로 보낸 세션 토큰은 CSRF 검사 대상이 아닙니다.
  - `GET /api/v1/auth/me` 가 인증 방식(`auth.kind`·`via`·`scopes`·`human`·`admin`)과 쿠키 세션의 `csrf_token` 을 알려 줍니다.

## API (요약)

권한 열의 `공개` 는 로그인 없이 부를 수 있다는 뜻입니다. 나머지 값은 위 표의 단계입니다.

| Method | Path | 권한 | 설명 |
|---|---|---|---|
| GET | `/api/v1/agents` | 공개 | 카탈로그 (`q`, `category`, `sort`) |
| GET | `/api/v1/agents/{id}` | 공개 | 상세 (가격표, 입력 스키마, 최근 호출) |
| POST | `/api/v1/agents/{id}/quote` | 공개 | 무료 견적 |
| POST | `/api/v1/agents/{id}/invoke` | 공개 | x402: 402 → `X-HSP-Payment` 로 재호출하면 200 |
| POST | `/api/v1/agents` | pay | 에이전트 등록 (python / http) |
| POST | `/api/v1/auth/login` · `/signup` · `/logout` | 공개 | 로그인·가입(세션 토큰 + `csrf_token`)·로그아웃 |
| GET | `/api/v1/auth/me` | 공개 | 내 정보와 인증 방식 (로그인하지 않았으면 `user: null`) |
| POST | `/api/v1/me/calls` | pay | 로그인 사용자 지갑으로 결제·호출 (`wait=true` 면 동기 처리) |
| GET | `/api/v1/me/wallet` | read | 지갑 잔액·정책·가드 결정 |
| GET | `/api/v1/me/guard` | read | 지출 가드 개요 (지갑·정책·집계·세션 예산·규칙 목록·가맹점 디렉터리) |
| GET | `/api/v1/me/decisions` | read | 가드 결정 로그 (`result`, `channel`, `session_id`, `kind` 필터). `/{id}` 는 상세 |
| PUT | `/api/v1/me/policy` | 사람 | 지출 정책 수정 (한도·승인 기준·허용 가맹점·토큰·만료·빈도, `skill_rules`·`default_skill_action`·`channel_rules`·`time_window` 등, `null` 은 해제) |
| GET | `/api/v1/me/policy/studio` | read | 지출 정책 페이지 초기값: 현재 정책, 카탈로그(카테고리·에이전트·대표 가격), 결제 경로, 모델 사용 가능 여부, 예시 문장 |
| POST | `/api/v1/me/policy/draft` | 사람 | 자연어 → 정책 초안 (`text`, `base`). 저장하지 않고 초안·변경 내역·해석 출처(gemma4/규칙)만 돌려줌 |
| POST | `/api/v1/me/policy/simulate` | read | 초안 정책으로 스킬 대표 가격 × 결제 경로를 가드 엔진에 돌린 판정표 |
| POST | `/api/v1/me/guard/freeze` | 사람 | 지갑 동결/해제 (킬 스위치) |
| POST | `/api/v1/me/guard/policy/reset` | 사람 | 데모 기본 정책으로 복원 |
| GET | `/api/v1/me/approvals` | read | 승인 요청 (`status=pending`\|`all`) |
| POST | `/api/v1/me/approvals/{id}/approve` | 사람 | 사람 승인 (`/reject` 는 거절) |
| GET | `/api/v1/me/tokens` | read | 내 API 토큰 목록 (상태·권한·만료·마지막 사용, 비밀값 제외) |
| POST | `/api/v1/me/tokens` | 사람 | 토큰 발급 (`label`, `scopes`: `["read"]` 또는 `["read","pay"]`, `ttl_days`: 1~365) |
| DELETE | `/api/v1/me/tokens/{id}` | 사람 | 토큰 폐기 (즉시 무효) |
| POST | `/api/v1/chat/sessions` | pay | gemma4 대화 세션 생성 (세션 예산 지정) |
| POST | `/v1/chat/completions` | 공개·pay | OpenAI 호환 (`agent-market/auto`, `skill/<id>`), `mandatepay.session_id` 로 세션 사용. `pay` 없는 토큰은 403 `insufficient_scope` |
| GET | `/api/v1/chat/runs/{run_id}` | read | 실행 중인 에이전트 이벤트 폴링 (재접속용) |
| POST | `/mcp` | 공개·read·pay | MCP Streamable HTTP (MandatePay 확장). 조회 도구는 `read`, 위임 결제는 `pay` |
| GET | `/api/v1/standards/mandatepay` | 공개 | MandatePay 명세 (markdown) |
| POST | `/api/v1/admin/sweep-unredeemed` | loopback | 결제 후 미수령 건 즉시 환불 (평소에는 30초마다 15분 기준으로 자동 실행) |
| GET | `/api/v1/ledger` | read | 원장. 운영자는 전체(`scope: "all"`), 그 밖에는 본인이 소유한 공급자만(`scope: "own"`) |
| POST | `/api/v1/settlements/run` | 운영자 | 공급자 온체인 정산 |
| GET | `/.well-known/agent-card.json` | 공개 | 에이전트 카드 |

전체 스펙은 http://localhost:4100/docs 에서 볼 수 있습니다.

## 테스트

```bash
.venv/bin/python -m pytest -q agent-market/backend/tests              # E2E (in-process gateway + 내장 가드, LLM 테스트 포함)
```

```bash
.venv/bin/python -m pytest -q agent-market/backend/tests -m "not llm"  # gemma4 제외
```

```bash
.venv/bin/python agent-market/scripts/demo_scenario.py                # 실행 중인 스택 대상 라이브 데모 리허설
```

```bash
.venv/bin/python agent-market/scripts/feature_check.py --md 점검표.md  # 실행 중인 스택 대상 전 기능 동적 점검표 (97개 항목)
```

```bash
.venv/bin/ruff check agent-market/backend && npm run typecheck -w agent-market/frontend && npm run build -w agent-market/frontend
```
