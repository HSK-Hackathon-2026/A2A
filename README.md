# HSP2026 — AI 에이전트 자율 결제·정산 (HashKey Settlement Platform)

AI 에이전트가 다른 에이전트의 기능을 호출 단위로 사고, 그 대금을 HSP로 정산하는 솔루션입니다. 한 번의 결제는 다음 순서로 진행됩니다.

1. 가맹점 에이전트가 HSP API로 결제 조건(Cart Mandate, HTTP 402 / MCP payment-required)을 보냅니다.
2. 사용자 에이전트가 **Payment Mandate** 를 만듭니다.
3. 에이전트에 내장된 **지출 정책 가드(Spend Guard)** 가 정책을 검사한 뒤에만 **지갑 서명(EIP-712)** 을 합니다.
4. **HSP Gateway** 가 온체인 결제를 검증하고 실행합니다.
   - 기본: 로컬 시뮬레이션 체인
   - `CHAIN_MODE=hashkey-testnet`: **HashKey Chain 테스트넷의 실제 USDC 컨트랙트**
5. 공급자 몫은 원장에 쌓입니다. 운영자가 정산하거나, 자동 정산 루프가 기준에 맞으면 온체인으로 지급합니다.

| 구성 | 내용 | 주소 |
|---|---|---|
| [Agent Market](agent-market/README.md) | Pay-per-call 에이전트 마켓. 검색·번역·이미지 에이전트가 가격표를 공개하고, Python 코드·API로 에이전트를 올릴 수 있습니다. **MandatePay MCP 서버(`/mcp`)·OpenAI 호환 API(`/v1`)** 를 제공합니다. | http://localhost:4100 |
| └ 대화형 에이전트 | **gemma4 26B-A4B MoE** 채팅 에이전트. OpenAI 호환 API로 생각하고, 직접 못 하는 일은 MCP로 유료 스킬을 삽니다. **Spend Guard 내장**: 키 보관, 서명 전 정책 검사, 사람 승인, 결정 로그, 킬 스위치. 화면은 `/chat`, 가드는 `/chat/guard` | http://localhost:4100/chat |
| [HSP Gateway Sandbox](hsp-gateway-sandbox/README.md) | HashKey Merchant API v2.3.0 호환 로컬 게이트웨이. 체크아웃, 웹훅, 탐색기. 체인은 시뮬레이션(기본) 또는 **HashKey Chain 테스트넷 실거래**(`CHAIN_MODE=hashkey-testnet`). `HSP_UPSTREAM_URL` 이면 실제 HashKey HSP로 잇는 **live 브리지**(고정 IP) | http://localhost:4000 |

## 요구 조건 점검

| 조건 | 구현 | 상태 |
|---|---|---|
| AI 에이전트 간 자율 결제 시스템 | gemma4 대화형 에이전트가 MCP로 유료 스킬을 고르고 MandatePay로 스스로 결제합니다. 외부 에이전트(Claude MCP 위임, OpenAI 호환 API)도 같은 경로를 씁니다. 사람은 정책과 승인으로만 개입합니다. | 충족 |
| HSP API 기반 Payment Mandate 생성 | 가맹점이 HSP Merchant API(`POST /api/v1/merchant/orders`, HMAC + ES256K JWT)로 Cart Mandate를 만듭니다. 사용자 에이전트의 가드가 그 flow로 AP2 Payment Mandate를 만들고(mandate_core: cart_hash·금액·수신자·request_id 결합), `/api/v1/payment/pay-mandate` 로 제출합니다. | 충족 (Merchant API는 v2.3.0 스펙 구현. 실제 HSP 연동은 live 브리지로 준비됨. HSP QA 인증은 IP 허용·자격증명 후 확인 필요. 결제자 API 페이로드는 비공개라 자체 정의) |
| 지갑 서명을 통한 결제 승인 | 가드가 정책 통과 시에만 보관 키로 EIP-712 서명합니다. USDC는 EIP-3009 `TransferWithAuthorization`, USDT는 Permit2 형식입니다. 승인 기준을 넘으면 사람 승인 뒤에 서명합니다. 이 서명은 **실제 HSK 테스트넷 USDC 컨트랙트가 그대로 받아들이는 서명**입니다(`scripts/hsk-chain-check.py` 로 확인). | 충족 |
| HSP Gateway를 활용한 온체인 결제 검증 및 실행 | 게이트웨이가 mandate·서명·만료·nonce·잔액을 검증한 뒤 실행합니다. `CHAIN_MODE=hashkey-testnet` 이면 relayer가 `transferWithAuthorization` 을 HashKey Chain 테스트넷에 방송합니다. 그 뒤 영수증과 노드의 safe·finalized 블록으로 included → safe → finalized 를 확정합니다. | 충족 (실거래에는 relayer 가스(HSK)와 테스트 USDC 입금이 필요. 실제 HSP Gateway 경유는 live 브리지 + IP 허용 필요) |
| 에이전트 간 자동화된 결제 및 정산 프로세스 | 호출마다 자동 결제를 합니다. 실행 실패와 결과 미수령은 자동 온체인 환불합니다. 공급자 정산은 운영자 실행에 더해 **자동 정산 루프**가 돌립니다(`SETTLEMENT_INTERVAL_SEC` 마다 `SETTLEMENT_MIN_USD` 이상 또는 `SETTLEMENT_MAX_AGE_SEC` 이 지난 미정산을 지급). | 충족 |

## HashKey Chain 테스트넷 실거래 (`CHAIN_MODE=hashkey-testnet`)

기본 실행은 로컬 시뮬레이션 체인입니다. 잔액은 SQLite에 두고, tx 해시는 가짜입니다. 실제 HSK Chain으로 거래하려면 다음 순서를 따릅니다.

1. 점검 스크립트를 실행합니다(읽기 전용, 자금을 쓰지 않음).

   ```bash
   .venv/bin/python scripts/hsk-chain-check.py
   ```

   - chain id 133 연결을 확인합니다.
   - USDC 컨트랙트의 `DOMAIN_SEPARATOR` 가 우리 서명 도메인과 같은지 확인합니다.
   - 우리 EIP-712 서명이 컨트랙트의 서명 검사를 통과하는지(잔액 검사에서 멈춤), 변조 서명이 거부되는지 확인합니다.
   - relayer 주소와 잔액을 보여 줍니다.
2. relayer 주소로 테스트넷 HSK(가스)를 받습니다: https://faucet.hsk.xyz
3. 결제용 테스트 USDC를 받습니다.
   - 컨트랙트 `0x8FE3cB719Ee4410E236Cd6b72ab1fCDC06eF53c6` 는 공개 faucet이 없습니다. HSP/HashKey에서 받아야 합니다.
   - 사용자 지갑이나 relayer로 보냅니다. relayer에 넣으면 새 지갑마다 `CHAIN_FAUCET_AMOUNT`(기본 1 USDC)씩 나눠 줍니다.
4. `CHAIN_MODE=hashkey-testnet bash scripts/dev-all.sh` 로 실행합니다. `.env` 에 `CHAIN_MODE=hashkey-testnet` 을 넣어도 됩니다.

결제·환불·정산은 모두 USDC `transferWithAuthorization` 으로 실행합니다. 가스는 relayer가 냅니다. 자세한 내용은 [hsp-gateway-sandbox/README.md](hsp-gateway-sandbox/README.md#hashkey-chain-테스트넷-모드-chain_modehashkey-testnet) 에 있습니다.

## 지출 정책 가드 — 대화형 에이전트에 내장

에이전트에게 지갑 키를 직접 주지 않습니다. 키는 Agent Market 프로세스 안의 가드가 암호화해 보관하고, 모든 결제를 **서명 직전에** 검사합니다.

- 검사 규칙 27개: 건당·일일·월 한도, 대화별 세션 예산, 허용 가맹점의 등록 수신 주소, 카트 만료·유효기간, 가맹점 JWT·cart_hash, 결제 빈도, 중복 카트, 동결, 그리고 사용자가 정하는 **범위**(스킬·카테고리별 자동/승인/금지)와 **방식**(결제 경로·허용 시간대)
- **지출 정책 페이지(`/policy`)**: 원하는 지출 방식을 말로 적으면 gemma4가 정책 초안으로 바꾸고, 파라미터를 직접 조정한 뒤 스킬 × 결제 경로 판정표로 미리 보고 적용합니다.
- 위반하면 서명을 만들지 않고 차단합니다. 승인 기준을 넘으면 사람 승인을 기다립니다.
- 에이전트(gemma4)는 가드 상태를 **읽기만** 합니다(`spend_guard_status` 도구). 정책 변경·지갑 동결·결제 승인은 사람만 `/chat/guard` 화면에서 할 수 있습니다.
- 이 경계는 서버가 강제합니다. 외부 에이전트에게 주는 API 토큰은 조회(`read`)·결제(`pay`) 권한만 가질 수 있습니다. 정책 변경·승인·동결·토큰 발급은 사람의 로그인 세션(쿠키면 CSRF 토큰 포함)으로만 됩니다. 토큰에는 유효기간(기본 30일)이 있고, 폐기하면 그 즉시 무효가 됩니다.
- 같은 가드가 MCP 위임 결제(Claude 등), OpenAI 호환 API, 웹 직접 호출, treasury 환불·공급자 정산까지 모두 검사합니다. 결정 로그에는 채널이 함께 남습니다.
- 자세한 설계: [agent-market/docs/지출-가드.md](agent-market/docs/지출-가드.md)

## MandatePay — MCP·OpenAI 호환 API 결제 확장 표준

에이전트가 도구·에이전트를 호출할 때, 호출 메시지 자체에 **결제 요구 → 결제 증명 → 영수증**을 싣는 표준을 새로 정의했습니다. 명세는 [docs/standards/MandatePay-v0.1.md](docs/standards/MandatePay-v0.1.md) 입니다.

| 바인딩 | 결제 요구 | 결제 증명 | 영수증 |
|---|---|---|---|
| **Protocol (MCP)** | 확장 전용 결과 `org.hsp2026/mandatepay/payment-required` (x402 클라이언트에는 `isError` PaymentRequired) | `tools/call` 의 `_meta["org.hsp2026/mandatepay/payment"]` (또는 `x402/payment`) | 결과 `_meta` 의 HSP Receipt + `x402/payment-response` |
| **API (OpenAI 호환)** | HTTP 402 + `PAYMENT-REQUIRED` 헤더, OpenAI 오류 객체 | `PAYMENT-SIGNATURE` 또는 `X-HSP-Payment` 헤더 | `PAYMENT-RESPONSE` 헤더 + 응답의 `mandatepay.receipts` |

- MCP 공식 확장 구조로 능력을 협상하고, 결제 메시지는 x402 v2 형식과 호환됩니다.
- 결제 대상은 HSP Cart Mandate(가맹점 서명, 호출 인자 해시 결합)입니다.
- 결제 서명은 지출 정책 가드가 정책을 통과한 경우에만 만듭니다.
- 결제 방식은 세 가지입니다.
  - native: 클라이언트가 직접 결제
  - x402: 확장이 없는 x402 클라이언트
  - delegated: Claude 같은 호스트에서 토큰으로 위임 결제(사용자 지갑, 같은 가드가 검사)
- 사람 승인, 실행 실패 환불, 결제 후 미수령 자동 환불까지 정의합니다.
- 참조 구현은 `shared/hspkit/hspkit/mandatepay` 입니다(서버·클라이언트 확장, 가드·로컬 키 결제자, OpenAI SDK용 전송 계층).

## 결제 안전망 — 서명 전 대조 · 리뷰와 신용 · 체인 기록

에이전트가 돈을 내는 순간과 그 뒤를 지킨다. 자세한 내용과 위협 대응표는 [docs/SAFETY-NET.md](docs/SAFETY-NET.md).

- **서명 전 대조** — HSP MCP 서버가 준 주문·견적·서명 내용을 합의한 값과 24개 항목으로 대조하고, 지갑은 로컬에서 다시 만든 표준형만 서명한다. 살아 있는 서명이 있으면 다시 서명하지 않고, 서명이 나간 뒤 응답이 없으면 "실패"가 아니라 "알 수 없음"으로 본다. (`scripts/hsp-mcp-pay.py`)
- **리뷰 → 신용 등급** — 결제가 확인된 지불자만, 결제당 한 번 리뷰한다. 등급(NEW·BRONZE·SILVER·GOLD·RESTRICTED)이 호출당 가격 상한과 출금 보류 시간을 정하고, 나쁜 리뷰가 달린 결제는 지급을 보류한다. 보류된 결제는 운영자가 환불 또는 지급으로 정한다.
- **체인 기록** — 리뷰를 HashKey Chain 의 EAS 에 남긴다. `contracts/src/ReviewResolver.sol` 이 "구매자의 서명 + 마켓의 결제 보증, 결제당 한 번, 결제 거래를 가리킬 것"을 강제한다. 리뷰는 결제한 지갑이 서명해야 올라가고(체인에는 그 지갑이 쓴 것으로 남는다), 마켓은 결제 거래를 체인에서 확인한 리뷰만 보증하고 대신 제출한다. 마켓은 구매자가 쓰지 않은 리뷰를 그 지갑 이름으로 올리거나 점수를 바꿀 수 없고, 구매자는 결제 보증 없이 올릴 수 없다(보증 키 운영자를 믿어야 하는 범위는 `docs/SAFETY-NET.md` 3절). (`scripts/a2a-buy.py review`, `scripts/review-attest.py`, `REVIEW_ATTEST_NETWORK`)
- **모델이 있는 구매 에이전트** — `scripts/a2a-agent.py` 는 로컬 LLM(기본 Ollama gemma4)이 판매자를 고르고 결과를 평가해 리뷰를 쓰게 한다. 결제와 서명은 지갑 주인의 정책 스크립트가 맡아서, 모델이 판매자의 글에 속아도 한도와 대조는 그대로 걸린다. 자기 모델을 가진 에이전트는 같은 도구를 `tool` 명령으로 쓴다.
- **마켓 호출을 HSP MCP 로 결제** — `HSP_MCP_MERCHANT`·`HSP_MCP_PAY_TO` 를 주면 마켓이 호출마다 HSP 주문을 만들고, HSP 가 그 주문의 결제를 확인해 준 뒤에만 판매 에이전트를 실행한다. 리뷰는 그 결제 거래를 가리킨다.
- **마켓 보안 점검** — 업로드 에이전트의 샌드박스 탈출(파일 읽기·셸 실행), 판매자 엔드포인트의 내부 주소 호출, 로그인 없이 열리던 호출 기록을 막았다. gitleaks·osv-scanner·semgrep 결과와 남은 항목은 문서 5절.
- **시연** — `DEMO_SELLERS=1` 로 판매자 에이전트 6곳(서명 해설·주소 점검·변환·계산기·HSK 시세·주소 요약, 일부러 잘못 동작하는 3곳)을 올리고, `scripts/demo-attacks.py` 로 공격 18건이 막히는 것을 본다.

## 아키텍처

```
 사람(UI) · gemma4 대화형 에이전트 · Claude(MCP) · OpenAI SDK · 외부 에이전트
            │  HTTP 402 / MCP payment-required + Cart Mandate (x402 v2 / AP2)
            ▼
 ┌─────────────────────────────── Agent Market (:4100) ───────────────────────────────┐
 │ 대화형 에이전트 (gemma4)  ──authorize(flow_id)──▶  Spend Guard (내장)               │
 │ MCP 위임·OpenAI API·웹    ◀─ 차단 / 승인 대기 ──   키 보관 · 정책 평가 · 승인 · 감사 │
 │                                                    허용 시에만 EIP-712 서명          │
 │ 가맹점(Paywall·treasury) ◀── 결과 + HSP 영수증 ──          │ pay-mandate            │
 └──────────────┬─────────────────────────────────────────────┼────────────────────────┘
                │ HMAC merchant API · ES256K JWT · 웹훅        ▼
                └──────────────────────────────────▶ HSP Gateway (:4000)
                                                     검증 → 온체인 실행 (included→safe→finalized)
                                                     시뮬레이션 체인 | HashKey Chain 테스트넷 (relayer)
```

- **공통 모듈 `shared/hspkit`**
  - 가맹점 쪽: HMAC, ES256K, Cart Mandate 생성, Paywall(402)
  - 사용자 쪽: PayingClient, AP2 Payment Mandate와 EIP-3009/Permit2 서명, MandatePay
  - 정책 엔진(`policy.py`), 가드 프로토콜 클라이언트, 런타임 부트스트랩, gemma4 LLM 클라이언트
- **가드 엔진**: `agent-market/backend/agent_market/guard/` (키 보관·정책 평가·서명·승인·감사 로그). 마켓 코드는 엔진을 직접 호출하고, 결제 코드는 같은 엔진을 프로세스 내 전송(ASGI)으로 호출합니다. 별도 포트가 없습니다.
- **기술 스택**
  - 백엔드: Python 3.14 + FastAPI + SQLite
  - 프론트엔드: React 19 + TypeScript + Vite
  - LLM: Ollama `gemma4:26b-a4b-it-q4_K_M` 을 **OpenAI 호환 Chat Completions API**(`/v1/chat/completions`, 표준 tool calling)로 호출합니다. `LLM_BASE_URL`·`LLM_API_KEY` 만 바꾸면 다른 OpenAI 호환 서버도 쓸 수 있습니다(`LLM_API=ollama` 면 기존 네이티브 API). 모델이 없으면 규칙 기반 폴백으로 동작합니다.

## 빠른 시작

```bash
bash scripts/setup.sh        # .venv + 패키지 설치, npm install, 프론트엔드 빌드
```

```bash
bash scripts/dev-all.sh      # 게이트웨이(:4000)·Agent Market(:4100) 백그라운드 실행 (logs/)
```

```bash
bash scripts/stop-all.sh     # 모두 종료
```

- 데모 계정: `demo/demo1234`(사용자), `provider/provider1234`(공급자), `admin/admin1234`(운영자: 공급자 정산 실행·전체 원장)
- gemma4 사용 준비: `ollama pull gemma4:26b-a4b-it-q4_K_M` (약 18GB)

## 데모 시나리오

- 시나리오 문서: [agent-market/docs/데모-시나리오.md](agent-market/docs/데모-시나리오.md)
- 자동 리허설: `.venv/bin/python agent-market/scripts/demo_scenario.py` (가드 정책·킬 스위치, MandatePay MCP·OpenAI API 단계 포함. `--no-llm` 이면 gemma4 채팅 단계 생략)
- 전 기능 동적 점검표: `.venv/bin/python agent-market/scripts/feature_check.py` (기반·인증·권한·카탈로그·x402 결제·가드·환불·정산·에이전트 등록·MCP·OpenAI API·대화형 에이전트 103개 항목을 실제로 호출해 통과/실패와 근거를 출력. `--no-llm`, `--json 파일`, `--md 파일`)
- 데모를 처음 상태에서 다시 시작하려면 `bash scripts/stop-all.sh && bash scripts/reset-data.sh && bash scripts/dev-all.sh` 를 실행합니다.
- 표준: [MandatePay v0.1](docs/standards/MandatePay-v0.1.md) (웹: http://localhost:4100/standards/mandatepay)
- 기획서: [Agent Market](agent-market/docs/기획서.md), [지출 정책 가드](agent-market/docs/지출-가드.md)

## 테스트 (정적 + 동적)

```bash
bash scripts/test-all.sh               # ruff, tsc, vite build, pytest (실제 gemma4 테스트 포함)
```

```bash
SKIP_LLM=1 bash scripts/test-all.sh    # gemma4 테스트 제외
```

- 게이트웨이 테스트에는 온체인 모드 테스트가 들어 있습니다.
  - 메모리 HashKey Chain 위에서 결제·환불·정산·faucet을 실행합니다.
  - 실제 HSK 테스트넷 USDC 컨트랙트에 `eth_call` 만 보내 서명을 확인하는 테스트도 있습니다(`network` 표시, 오프라인이면 건너뜀).
- live 브리지 테스트(`test_upstream.py`, `test_live_bridge.py`)는 HSP 역할 게이트웨이와 고정 IP 프록시 역할의 기록 프록시를 세워, Agent Market live 모드의 결제·환불·정산 전체를 검증합니다.

## 실제 HSP 연동 (live 브리지 · 고정 IP)

HashKey의 HSP(QA·운영)는 Cloudflare 앞단에서 **허용목록에 등록된 출발지 IP만** 받습니다. 그래서 HSP 호출을 게이트웨이 한 곳으로 모아 고정 IP 하나로 내보냅니다. 게이트웨이를 `HSP_UPSTREAM_URL` 과 함께 실행하면 이 **live 브리지**가 됩니다.

```
Agent Market (HSP_MODE=live) ─ HMAC · Payment Mandate ─▶ 브리지(:4000) ─(HSP_PROXY_URL, 고정 IP)─▶ HSP QA
        └ 환불·정산 (treasury EIP-3009 서명) ──────────▶ 브리지 relayer ─▶ HashKey Chain 테스트넷
```

- HSP API 요청은 경로·쿼리·본문·HMAC 헤더를 그대로 전달하므로, 가맹점 서명이 그대로 유효합니다.
- 결제자용 flow 문서는 HSP의 비공개 응답 형식에 기대지 않습니다. 브리지가 보관한 Cart Mandate와 공식 결제 조회 API로 만듭니다.
- HSP에는 환불·지급 API가 없어서, 환불·정산은 브리지의 relayer가 HashKey Chain에 직접 보냅니다.
- 사용자 지갑 잔액은 브리지가 실체인에서 읽어 보여 줍니다.
- 지출 가드는 브리지의 가맹점 목록(`/sandbox/merchants`)을 쓰지 않고, HashKey에 온보딩한 가맹점 키와 treasury만 신뢰합니다. 게이트웨이 데이터에 샌드박스 시절 "Agent Market" 항목이 남아 있어도 서명 검증이 바뀌지 않습니다. 충전(faucet) 버튼은 live 모드에서 꺼집니다.
- Cloudflare 차단은 JSON 오류(code 10006)로 바꿔 무엇을 등록해야 하는지 알려 줍니다.

**고정 IP 준비** — 가정·사무실 회선 IP는 대부분 유동이라 바뀔 수 있습니다. 셋 중 하나를 씁니다.
1. 고정 공인 IP가 있는 서버(클라우드 VM 등)에서 게이트웨이(브리지)를 실행합니다.
2. 고정 IP 서버에 HTTP 프록시(tinyproxy, squid 등)를 두고 `HSP_PROXY_URL=http://사용자:비밀번호@고정IP:3128` 로 지정합니다. HSP 호출만 프록시로 나갑니다.
3. 고정 IP 서버로 SSH SOCKS5 터널(`ssh -D 127.0.0.1:1080`)을 열고 `HSP_PROXY_URL=socks5h://127.0.0.1:1080` 로 지정합니다. 서버에 프록시를 따로 설치하지 않아도 되고, 여러 사람이 각자의 SSH 키로 같은 IP를 씁니다. 현재 QA용 구성(Oracle Always Free VM, 예약 IP)과 실행·정리 절차는 [docs/HSP-QA-고정IP.md](docs/HSP-QA-고정IP.md)에 있습니다.

그 IP를 HashKey에 허용 요청합니다.

**실행 순서**
1. 접근 점검(읽기 전용):

   ```bash
   .venv/bin/python scripts/hsp-live-check.py
   ```

   HSP가 보게 될 출구 IP, Cloudflare 차단 여부, (자격증명이 있으면) HMAC 인증 통과 여부, HSK 테스트넷 연결과 relayer 가스를 보여 줍니다. 프록시를 쓰면 `--proxy`, 실행 중인 브리지 기준이면 `--gateway http://브리지:4000` 을 붙입니다.
2. HashKey 가맹점 온보딩: ES256K 키쌍 생성 → 조직 정보·공개키·지원 체인/토큰 제출 → 초대 메일로 가입 → 콘솔에서 앱 생성 → `app_key` / `app_secret`.
3. 저장소 루트 `.env`:

   ```
   HSP_MODE=live
   HSP_APP_KEY=…
   HSP_APP_SECRET=…
   HSP_MERCHANT_PRIVATE_KEY_PATH=/절대경로/merchant_private_key.pem
   HSP_UPSTREAM_URL=qa
   CHAIN_MODE=hashkey-testnet
   # HSP_PROXY_URL=http://user:pass@203.0.113.10:3128   # HTTP 프록시
   # HSP_PROXY_URL=socks5h://127.0.0.1:1080            # SSH SOCKS5 터널
   ```

   - `HSP_GATEWAY_URL` 은 기본값(브리지 `http://localhost:4000`)을 둡니다.
   - 결제 수령 주소는 가드가 키를 가진 treasury가 기본입니다. `HSP_PAY_TO` 로 바꾸면 환불·정산을 할 수 없습니다.
4. `hsp-live-check.py --create-order` 로 실제 주문을 만들고 결제자용 flow 형식까지 확인합니다(결제는 하지 않음).
5. relayer 가스(HSK)를 받고 `bash scripts/dev-all.sh` 로 실행합니다. live 모드는 새 지갑을 자동 충전하지 않으므로, 사용자 에이전트 지갑에 테스트 USDC를 넣습니다.

**검증 상태 (2026-11-30)**

| 항목 | 결과 |
|---|---|
| 이 PC의 출구 IP `218.50.109.101` → HSP QA | Cloudflare 403 차단 (허용목록에 없음) |
| 고정 IP `168.110.28.95` (Oracle VM, SSH SOCKS5 `127.0.0.1:1080`) | 프록시 경유 출발지 일치. 평소 연결은 그대로. `hsp-live-check.py --proxy socks5h://…` 도 같은 IP로 나감 |
| 고정 IP → HSP QA | Cloudflare 403 차단: HashKey에 허용 요청 전 |
| HSK 테스트넷 RPC (`testnet.hsk.xyz`) | 정상, chain id 133 |
| 브리지 실서버 (upstream=qa, 실체인 RPC, 임시 포트) | 실체인 블록 조회 정상. HSP 요청은 차단을 감지해 code 10006 안내 반환 |
| 전체 live 구성 (HSP 역할 게이트웨이 + 고정 IP 역할 프록시 + 브리지 + Agent Market live) | 결제는 HSP relayer, 환불·정산은 브리지 relayer가 실행. 모든 HSP 호출이 프록시를 거침 (`test_live_bridge.py`) |
| 실제 HSP QA 인증·주문·결제 | 아직 검증 못 함: IP 허용과 자격증명 필요 |

남은 위험: HSP 결제자 API(`pay-mandate`)의 요청 형식은 공식 문서에 없어 샌드박스 정의를 보냅니다. IP 허용 뒤 `--create-order` 와 첫 결제로 확인해야 합니다. USDT(Permit2)는 HSP가 spender 주소를 주지 않으면 브리지로 결제할 수 없습니다.

이전 Node.js PoC는 `agent-market/legacy-node-poc/` 에 보존되어 있습니다.
