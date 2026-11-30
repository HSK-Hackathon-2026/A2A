# MandatePay v0.1 — MCP·OpenAI 호환 API 결제 확장 표준

| 항목 | 내용 |
|---|---|
| 상태 | 초안(Draft) v0.1 |
| 확장 식별자 | `org.hsp2026/mandatepay` |
| 바인딩 | **Protocol**: MCP(Model Context Protocol) 확장 · **API**: OpenAI 호환 Chat Completions |
| 기반 표준 | MCP 확장 프레임워크(SEP-2133), x402 v2(결제 요구·증명 메시지 형식), AP2 Cart/Payment Mandate, HSP Merchant API v2.3.0 |
| 정산 | HSP(HashKey Settlement Platform) Gateway, 스테이블코인(USDC EIP-3009 / USDT Permit2) |
| 참조 구현 | `shared/hspkit/hspkit/mandatepay`, Agent Market(`/mcp`, `/v1`, `/chat`) |

## 1. 개요

MandatePay는 AI 에이전트가 다른 에이전트나 도구를 호출할 때, 호출 메시지 자체에 **결제 요구 → 결제 증명 → 정산 영수증**을 싣는 표준입니다.

- MCP 서버의 도구, OpenAI 호환 API의 모델을 **호출 1회 단위로 유료화**합니다.
- 결제는 사용자 지갑의 **지출 정책 가드**가 한도·허용 수신자·만료를 검사한 뒤에만 서명됩니다. 위반 건은 서명 단계에서 막힙니다.
- 서명된 결제는 **HSP Gateway**가 온체인에서 검증·실행합니다. 결과에는 검증 가능한 영수증(tx 해시)이 붙습니다.
- 두 바인딩(MCP, OpenAI API)은 같은 데이터 객체를 씁니다. 그래서 한 결제 지갑과 한 가드 정책으로 두 경로를 모두 통제할 수 있습니다.

### 1.1 해결하려는 문제

| 문제 | MandatePay의 답 |
|---|---|
| MCP 자체에는 결제 개념이 없어 유료 도구를 연결할 방법이 제각각 | MCP 공식 확장 구조(`capabilities.extensions`)로 결제 능력을 협상하고, 결제 요구를 전용 결과 형식으로 전달 |
| LLM이 결제를 결정하면 프롬프트 인젝션·환각으로 무분별한 지출 위험 | LLM은 "무엇을 살지"만 결정. 서명 권한은 정책 가드(또는 로컬 정책을 가진 결제자)에만 있음 |
| 결제 후 결과를 못 받거나, 같은 결제로 다른 작업을 시키는 문제 | Cart Mandate를 호출 인자 해시에 결합, 결제 ID 1회성, 미수령 결제 자동 환불 |
| 기존 OpenAI SDK·프레임워크로는 결제를 다룰 수 없음 | OpenAI 호환 API에 x402 HTTP 헤더와 `mandatepay` 확장 필드를 추가. 표준 SDK에 전송 계층만 끼워 결제 |

### 1.2 범위

- 포함: 가격 공개, 결제 요구 신호, 결제 증명 전달, 정산 확인, 영수증·환불, 사람 승인, 오류 코드, 두 바인딩.
- 제외: 지갑 키 관리 방식(가드 구현에 위임), 가맹점 정산 주기, 법정화폐 결제.

## 2. 용어

| 용어 | 뜻 |
|---|---|
| 결제자(Payer) | 도구를 호출하고 돈을 내는 쪽. MCP 클라이언트 또는 OpenAI API 클라이언트(사용자 에이전트) |
| 가맹점(Merchant) | 유료 도구·모델을 제공하는 쪽. MCP 서버 또는 OpenAI 호환 API 서버 |
| 지출 정책 가드(Guard) | 결제자 지갑 키를 보관하고, 정책을 통과한 결제만 서명하는 서비스 |
| HSP Gateway | Cart Mandate 발급(가맹점 API)과 Payment Mandate 검증·온체인 실행을 맡는 정산 게이트웨이 |
| Cart Mandate | 가맹점이 ES256K JWT로 서명한 주문서. 금액·수신 주소·만료가 들어 있음 |
| Payment Mandate | 결제자가 EIP-712로 서명한 결제 승인. nonce가 Cart Mandate 해시에 묶임 |
| 영수증(Receipt) | 정산된 결제의 증명. 결제 ID, 금액, 수신자, 결제자, HSP 상태, tx 해시 |

## 3. 설계 원칙

1. **기존 표준 재사용** — 결제 요구·증명은 x402 v2 메시지 형식(`x402Version`, `accepts[]`, `accepted`, `payload`)을 따릅니다. MCP 쪽은 공식 확장 구조를 씁니다.
2. **서명 전 차단** — 결제 서명은 정책 검사(건당·일일 한도, 예산, 허용 가맹점·수신 주소, Cart 만료·유효기간, 가맹점 서명, 지갑 동결)를 통과한 뒤에만 만들어집니다.
3. **입력 결합** — Cart Mandate는 `(도구, 인자)` 해시에 묶입니다. 같은 결제로 다른 인자를 실행할 수 없습니다.
4. **1회성** — 결제 ID는 한 번의 실행에만 쓰입니다. 같은 결제로 다시 요청하면 같은 결과를 돌려줍니다(멱등).
5. **실패하면 환불** — 결제 후 실행이 실패하면 자동 환불합니다. 결제는 됐지만 결과를 받아가지 않으면 일정 시간(참조 구현 15분) 뒤 자동 환불합니다.
6. **검증 가능한 영수증** — 모든 성공 결과에 tx 해시와 검증 URL이 붙습니다.

## 4. 공통 데이터 모델

### 4.1 PricingInfo — 호출 전 가격 공개

MCP에서는 `Tool._meta["org.hsp2026/mandatepay/pricing"]`, OpenAI API에서는 `/v1/models` 항목의 `mandatepay.pricing`에 실립니다.

```json
{
  "version": "0.1", "currency": "USD", "model": "per_call", "merchant": "Agent Market",
  "settlement": {"rail": "HSP", "scheme": "hsp-mandate", "asset": "USDC", "network": "hashkey-testnet"},
  "fromUsd": "0.0044", "toUsd": "0.0044",
  "priceList": [{"label": "1회 호출", "price": "0.004", "fee": "0.0004", "total": "0.0044"}],
  "quoteTool": "market_quote", "description": "$0.004/회"
}
```

`model`은 `per_call`(고정), `tiered`(옵션별), `per_unit`(입력량 비례), `dynamic`(호출 시 견적)입니다. 정확한 금액은 결제 요구의 `accepts[].amount`가 기준입니다.

### 4.2 PaymentRequired — 결제 요구

x402 v2 `PaymentRequired`와 같은 모양입니다. `accepts[]` 각 항목의 `scheme`은 `hsp-mandate`이고, `extra.hsp`에 HSP Cart Mandate 참조가 들어갑니다.

```json
{
  "x402Version": 2,
  "error": "payment_required",
  "resource": {"url": "mcp://agent-market/tools/skill_translator_lite", "description": "라이트 번역 1회 호출",
               "mimeType": "application/json"},
  "accepts": [{
    "scheme": "hsp-mandate",
    "network": "eip155:133",
    "amount": "4400",
    "asset": "0x8FE3cB719Ee4410E236Cd6b72ab1fCDC06eF53c6",
    "payTo": "0xa29FA9d1B2cAC0949BF42faC556f3539635A2949",
    "maxTimeoutSeconds": 1799,
    "extra": {
      "name": "USD Coin", "version": "2", "symbol": "USDC", "decimals": 6, "currency": "USD",
      "amountUsd": "0.0044", "networkName": "hashkey-testnet", "protocol": "eip3009",
      "hsp": {
        "gateway": "http://localhost:4000", "merchant": "Agent Market",
        "paymentId": "am_1a2214a01cc72e06d59b4", "flowId": "13b14703-027e-4c19-8bf7-805c1d78bccf",
        "paymentRequestId": "AM-1A2214A01CC72E06D59B4-PR", "cartMandateId": "AM-1A2214A01CC72E06D59B4",
        "cartExpiry": "2026-11-28T09:03:47Z", "confirmation": "payment-included",
        "paymentUrl": "http://localhost:4000/flow/13b14703-027e-4c19-8bf7-805c1d78bccf",
        "items": [{"label": "라이트 번역 1회 호출", "amount": "0.004"}],
        "fees": [{"label": "플랫폼 수수료 10%", "amount": "0.0004"}]
      }
    }
  }],
  "extensions": {
    "org.hsp2026/mandatepay": {
      "version": "0.1",
      "call": {"name": "skill_translator_lite", "arguments": {"text": "안녕하세요", "target_lang": "en"}},
      "quote": {"base": "0.004", "fee": "0.0004", "total": "0.0044", "currency": "USD"}
    }
  }
}
```

| 필드 | 규칙 |
|---|---|
| `amount` | 토큰 최소 단위 정수 문자열(USDC 6자리 → $0.0044 = `4400`) |
| `network` | CAIP-2 체인 ID(`eip155:<chainId>`) |
| `extra.hsp.flowId` | HSP 결제 흐름 ID. 결제자는 이 흐름의 Cart Mandate(가맹점 JWT 포함)를 Gateway에서 조회·검증할 수 있음 |
| `extra.hsp.paymentId` | 가맹점이 발급한 결제 ID. 재호출 시 증명으로 사용 |
| `extensions[...].call` | 결제 대상 호출(도구 이름·인자). Cart Mandate는 이 인자의 해시에 묶임 |

### 4.3 PaymentPayload — 결제 증명

x402 v2 `PaymentPayload` 모양입니다. `payload.type`은 두 가지입니다.

| type | 의미 | 정산 주체 |
|---|---|---|
| `hsp-payment` | 결제자 쪽(가드)이 이미 HSP Gateway에 결제를 제출해 정산된 상태. 서버는 Gateway 상태만 확인 | 결제자 |
| `signed-mandate` | 결제자가 서명만 한 AP2 Payment Mandate. 서버가 Gateway에 대신 제출(x402 `exact`와 같은 방식) | 서버(중계) |

```json
{
  "x402Version": 2,
  "resource": {"url": "mcp://agent-market/tools/skill_translator_lite", "...": "..."},
  "accepted": {"scheme": "hsp-mandate", "network": "eip155:133", "amount": "4400", "...": "..."},
  "payload": {
    "type": "hsp-payment",
    "paymentId": "am_1a2214a01cc72e06d59b4",
    "flowId": "13b14703-027e-4c19-8bf7-805c1d78bccf",
    "txHash": "0x8c2ea66a68fd09366e705cdc737d8e12139525b45bf4875836f5818c7a5d9dcd",
    "payer": "0x9eeEa2161d2dD8413E0770F443901EE45447b7E3",
    "status": "payment-included"
  },
  "extensions": {"org.hsp2026/mandatepay": {"version": "0.1", "guardDecisionId": "dec_1a2214a01da069e79d14c"}}
}
```

`signed-mandate`의 `payload`는 `{"type": "signed-mandate", "paymentId", "flowId", "payer", "paymentMandate": {"payment_mandate_contents": {...}, "user_authorization": "0x<EIP-712 서명>"}}`입니다.

### 4.4 SettlementResponse와 Receipt — 영수증

성공 결과에는 x402 호환 요약(`SettlementResponse`)과 HSP 전체 영수증(`Receipt`)이 함께 붙습니다.

```json
{
  "x402/payment-response": {"success": true, "transaction": "0x8c2e…9dcd", "network": "eip155:133",
                            "payer": "0x9eeE…b7E3"},
  "org.hsp2026/mandatepay/receipt": {
    "paymentId": "am_1a2214a01cc72e06d59b4", "flowId": "13b14703-…", "merchant": "Agent Market",
    "amountUsd": "0.0044", "currency": "USD", "asset": "USDC", "network": "hashkey-testnet",
    "payTo": "0xa29F…2949", "payer": "0x9eeE…b7E3", "cartMandateId": "AM-1A22…", "paymentRequestId": "AM-1A22…-PR",
    "status": "payment-included", "txHash": "0x8c2e…9dcd", "paidAt": "2026-11-28T08:33:48Z",
    "verifyUrl": "http://localhost:4000/flow/13b14703-…"
  }
}
```

### 4.5 PolicyDecision — 가드 판단

차단·승인 대기 결과에는 가드 판단이 붙습니다. `signed: false`는 서명 자체가 만들어지지 않았다는 뜻입니다.

```json
{"decisionId": "dec_…", "result": "deny", "executionStatus": "blocked", "signed": false, "amountUsd": "1.32",
 "summary": "차단: 건당 한도 — $1.32 > $1.00",
 "violations": [{"code": "PER_TX_LIMIT", "name": "건당 한도", "detail": "$1.32 > $1.00"}]}
```

### 4.6 오류 코드

| 코드 | HTTP | 의미 |
|---|---|---|
| `payment_required` | 402 | 결제 필요(결제 요구 포함) |
| `payment_invalid` | 402 | 결제 증명이 잘못됨(알 수 없는 결제, Gateway 거부 등) |
| `payment_pending` | 402 | 결제가 아직 확정 전 |
| `payment_expired` | 402 | Cart Mandate 만료 |
| `price_exceeded` | 402 | 클라이언트 가격 상한 초과(결제하지 않음) |
| `approval_required` | 402 | 지출 정책상 사람 승인 필요(재개 정보 포함) |
| `approval_timeout` | 402 | 승인 대기 시간 초과. 결제자는 대기 중인 승인 요청을 취소했고 서명하지 않음 |
| `spend_policy_blocked` | 403 | 가드가 서명 단계에서 차단 |
| `approval_rejected` | 403 | 사람이 승인 거절 |
| `input_mismatch` | 409 | 결제에 묶인 인자와 다른 인자로 실행 요청 |
| `execution_failed` | 502 | 결제 후 실행 실패 → 자동 환불(환불 영수증 포함) |
| `settlement_failed` | 502 | 정산 실패 |
| `unauthorized` | 401 | 위임 결제·에이전트 모델에 인증 필요 |

## 5. MCP 바인딩 (Protocol)

### 5.1 능력 협상

서버는 `initialize` 결과의 `capabilities.extensions`에 확장을 광고합니다.

```json
"extensions": {
  "org.hsp2026/mandatepay": {
    "version": "0.1", "schemes": ["hsp-mandate"], "payloads": ["hsp-payment", "signed-mandate"],
    "modes": ["native", "x402", "delegated"],
    "settlement": {"rail": "HSP", "gateway": "http://localhost:4000", "network": "hashkey-testnet", "assets": ["USDC", "USDT"]},
    "x402": {"version": 2, "metaKeys": ["x402/payment", "x402/payment-response"]},
    "merchant": "Agent Market"
  }
}
```

결제할 수 있는 클라이언트는 `initialize` 요청의 `capabilities.extensions`에 같은 식별자를 광고합니다.

```json
"extensions": {"org.hsp2026/mandatepay": {"version": "0.1", "schemes": ["hsp-mandate"],
                                          "payloads": ["hsp-payment", "signed-mandate"]}}
```

### 5.2 가격 공개

유료 도구는 `tools/list`의 `_meta`에 PricingInfo(4.1)를 싣습니다. 도구 설명에도 사람이 읽는 가격을 적는 것을 권장합니다(LLM이 비교해 고를 수 있도록).

### 5.3 결제 방식 결정

서버는 유료 도구 호출마다 아래 순서로 방식을 정합니다.

| 조건 | 방식 | 결제 요구 표현 |
|---|---|---|
| 클라이언트가 확장을 광고함 | **native** | 확장 전용 결과 `resultType: "org.hsp2026/mandatepay/payment-required"` |
| 광고하지 않음 + 결제 증명 없음 + 인증된 사용자(Bearer) | **delegated** | 없음. 서버가 사용자 보관 지갑으로 가드를 거쳐 결제 |
| 그 밖의 경우 | **x402** | x402 v2 MCP 전송 규약: `isError: true` 결과, `structuredContent`와 `content[0].text`에 PaymentRequired |

확장 전용 결과는 확장을 광고한 클라이언트에게만 보내야 합니다(MUST). 광고하지 않은 클라이언트는 이 형식을 해석하지 못합니다.

### 5.4 native 흐름

```
클라이언트(결제자)                     MCP 서버(가맹점)                     HSP Gateway       지출 정책 가드
  │ tools/call skill_x {args}            │                                     │                  │
  │─────────────────────────────────────▶│ Cart Mandate 생성(인자 해시 결합) ──▶│                  │
  │◀─ resultType=…/payment-required ─────│                                     │                  │
  │   {paymentRequired, call, quote}     │                                     │                  │
  │ 정책 검사·서명 요청 ─────────────────────────────────────────────────────────────────────────▶│
  │                                      │              Payment Mandate 제출 ◀──────────────────│ (통과 시에만 서명)
  │                                      │                                     │ 검증·온체인 실행 │
  │ tools/call skill_x {args}            │                                     │                  │
  │   _meta["…/payment"]=PaymentPayload ▶│ 결제 상태 확인(1회성·인자 일치) ────▶│                  │
  │◀─ result + _meta receipt ────────────│ 도구 실행                            │                  │
```

1. 클라이언트가 결제 정보 없이 `tools/call`을 보냅니다.
2. 서버는 Cart Mandate를 만들고 확장 전용 결과를 돌려줍니다.

```json
{"resultType": "org.hsp2026/mandatepay/payment-required",
 "paymentRequired": {"x402Version": 2, "accepts": [{"scheme": "hsp-mandate", "...": "..."}], "...": "..."},
 "call": {"name": "skill_translator_lite", "arguments": {"text": "안녕하세요", "target_lang": "en"}},
 "quote": {"total": "0.0044", "currency": "USD"}}
```

3. 클라이언트의 결제자가 결제합니다. 가드 결제자는 `flowId`로 가드에 승인을 요청합니다. 가드는 정책을 통과한 경우에만 EIP-712로 서명해 Gateway에 제출하고, 온체인 포함까지 기다립니다.
4. 클라이언트는 **같은 도구·같은 인자**로 다시 호출하면서 `_meta["org.hsp2026/mandatepay/payment"]`에 PaymentPayload를 넣습니다.
5. 서버는 결제 상태·인자 일치·1회성을 확인하고 도구를 실행합니다. 결과 `_meta`에 영수증을 붙입니다.

차단·승인 거절·시간 초과처럼 결제자가 결제하지 않은 경우, 클라이언트 확장은 `isError: true` 결과(`_meta["…/decision"]` 포함)를 호스트에 돌려주고 재호출하지 않습니다.

### 5.5 x402 호환 흐름

확장을 광고하지 않은 x402 v2 MCP 클라이언트는 `isError: true` 결과의 `structuredContent`에서 PaymentRequired를 읽습니다. 지원하는 scheme(`hsp-mandate`)으로 결제한 뒤 `_meta["x402/payment"]`에 PaymentPayload를 넣어 재호출합니다. 서버는 `_meta["x402/payment"]`와 `_meta["org.hsp2026/mandatepay/payment"]`를 모두 받아야 합니다(MUST). 응답 `_meta`에는 `x402/payment-response`가 붙습니다.

### 5.6 delegated 흐름 (결제 확장이 없는 호스트)

Claude Desktop·Claude Code처럼 결제 기능이 없는 호스트는 사용자 토큰(`Authorization: Bearer …`)으로 연결합니다. 서버는 토큰 사용자의 보관 지갑으로 결제를 요청하고, **가드가 같은 정책으로 검사**합니다.

- 도구 목록은 사용자가 설치한 스킬(`market_install`)과 지갑 도구로 한정할 수 있습니다(SHOULD).
- 사람 승인이 필요하면,
  - 클라이언트가 URL 모드 elicitation을 지원하면 승인 페이지 URL을 elicitation으로 보내고 승인을 기다립니다.
  - 지원하지 않으면 즉시 `approval_required` 오류를 돌려줍니다. `_meta["…/status"]`에 `{callId, approvalId, approvalUrl, resume: "payment_status"}`가 들어갑니다. 승인 뒤 `payment_status(call_id)`로 결과를 받습니다.
- 결제는 됐지만 결과를 받아가지 않은 건은 일정 시간 뒤 자동 환불합니다(MUST).
- 승인을 기다리던 결제자가 대기를 끝내면, 남아 있는 승인 요청을 취소해야 합니다(MUST). 그래야 뒤늦은 승인이 아무도 받지 않는 결제를 실행하지 않습니다.

### 5.7 결과 `_meta` 키

| 키 | 위치 | 내용 |
|---|---|---|
| `org.hsp2026/mandatepay/pricing` | Tool | PricingInfo |
| `org.hsp2026/mandatepay/payment` | tools/call 요청 | PaymentPayload |
| `org.hsp2026/mandatepay/max-price` | tools/call 요청 | 클라이언트 가격 상한(USD 문자열) |
| `org.hsp2026/mandatepay/receipt` | 결과 | Receipt |
| `org.hsp2026/mandatepay/decision` | 결과 | PolicyDecision |
| `org.hsp2026/mandatepay/refund` | 결과 | 환불 영수증 |
| `org.hsp2026/mandatepay/status` | 결과 | `{mode, code, callId, approvalId, approvalUrl, invocationId}` |
| `x402/payment`, `x402/payment-response` | 요청 / 결과 | x402 v2 호환 키 |

### 5.8 실패와 환불

- 실행 실패: `isError: true`, `structuredContent.error = "execution_failed"`, `_meta`에 원 결제 영수증과 환불 영수증. 환불은 가드가 원거래의 결제자·금액과 대조한 뒤 실행합니다.
- 결제 증명 오류: `payment_invalid` / `payment_pending` / `payment_expired`.
- 인자 불일치: `input_mismatch`. 결제는 그대로 남고, 올바른 인자로 다시 호출하면 실행됩니다.

## 6. OpenAI 호환 API 바인딩 (API)

### 6.1 엔드포인트와 모델 ID

| 엔드포인트 | 설명 |
|---|---|
| `GET /v1/models` | 모델 목록. 각 항목에 `mandatepay` 확장(가격, 대응 MCP 도구) |
| `POST /v1/chat/completions` | OpenAI Chat Completions. `stream: true` 지원 |

| 모델 ID | 의미 | 결제 |
|---|---|---|
| `skill/<agent_id>` | 스킬 1회 호출 | 인증 없음 → x402 HTTP / Bearer → delegated |
| `agent-market/auto` | gemma4 사용자 에이전트. 필요한 스킬을 MCP + MandatePay로 스스로 구매 | Bearer 필수. 예산(`budget_usd` 또는 대화 세션 예산) 안에서 결제 |

### 6.2 요청 확장

```json
{
  "model": "agent-market/auto",
  "messages": [{"role": "user", "content": "'안녕하세요'를 영어로 번역해줘"}],
  "stream": true,
  "mandatepay": {"budget_usd": "0.50", "max_price_usd": "0.10", "session_id": null, "approval_wait_sec": 180}
}
```

| 필드 | 대상 | 설명 |
|---|---|---|
| `input` | skill | 스킬 입력 JSON. 없으면 마지막 user 메시지(JSON이면 그대로, 텍스트면 주 입력 필드)를 사용 |
| `max_price_usd` | 공통 | 호출 1회 가격 상한 |
| `budget_usd` | agent | 요청 단위 예산(가드 예산 범위로 생성) |
| `session_id` | agent | 대화 세션의 예산·기록을 사용 |
| `approval_wait_sec` | 공통 | 사람 승인을 기다릴 시간 |

### 6.3 x402 HTTP 흐름 (`skill/*`, 인증 없음)

1. 결제 증명 없이 요청하면 `402`를 받습니다.
   - 헤더 `PAYMENT-REQUIRED: base64(PaymentRequired)`
   - 본문은 OpenAI 오류 객체입니다. `{"error": {"code": "payment_required", "type": "payment_error", …}, "mandatepay": {"paymentRequired": {…}}}`
2. 결제자가 결제합니다.
3. 같은 요청을 다시 보내면서 `PAYMENT-SIGNATURE: base64(PaymentPayload)`를 붙입니다. 결제 ID만 보내는 축약형 `X-HSP-Payment: <paymentId>`도 됩니다.
4. `200` `chat.completion`을 받습니다. 헤더 `PAYMENT-RESPONSE: base64(SettlementResponse)`와 본문 `mandatepay.receipts[]`가 붙습니다.

```json
{"id": "chatcmpl-…", "object": "chat.completion", "model": "skill/translator-lite",
 "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello"}, "finish_reason": "stop"}],
 "mandatepay": {"mode": "x402", "receipts": [{"amountUsd": "0.0044", "txHash": "0x…", "verifyUrl": "…"}],
                "totalUsd": "0.0044", "settlement": {"success": true, "transaction": "0x…"}}}
```

### 6.4 에이전트 모델 스트리밍

`stream: true`이면 표준 `chat.completion.chunk` SSE를 보냅니다.

- 답변 텍스트는 `choices[0].delta.content`로 옵니다.
- 에이전트 활동은 같은 청크의 확장 필드 `mandatepay.event`로 옵니다.
- 마지막 청크(`finish_reason: "stop"`)에는 `mandatepay.summary`(영수증·합계·예산)가 붙습니다.
- 표준 OpenAI SDK는 확장 필드를 무시하므로 그대로 동작합니다.

| event.type | 내용 |
|---|---|
| `run` | 실행 ID, 세션 ID, 프로토콜(`MCP + MandatePay`), LLM API |
| `mcp` | MCP 메시지 요약(방향, 메서드, 페이로드) — 프로토콜 인스펙터용 |
| `llm` | LLM 단계(OpenAI Chat Completions 호출, 도구 호출 결정) |
| `tool_call` | 스킬 구매 시작(도구, 인자, 가격) |
| `payment` | 결제 단계: `mandate` → `guard` → `sign` → `hsp` → `result` |
| `approval_required` | 사람 승인 필요(승인 ID, 금액) |
| `tool_result` | 스킬 결과(상태, 결과, 영수증, 가드 판단, 환불) |
| `spend`, `budget` | 이번 답변의 지출 합계, 세션 예산 |

### 6.5 오류

오류는 OpenAI 오류 형식 `{"error": {"message", "type", "param", "code"}}`을 따르고, `code`는 4.6의 코드입니다. 상세는 `mandatepay`(가드 판단, 환불, 재개 정보)에 실립니다.

### 6.6 OpenAI SDK에서 쓰기

```python
import httpx
from openai import AsyncOpenAI
from hspkit.mandatepay.client import GuardPayer          # 또는 LocalKeyPayer
from hspkit.mandatepay.openai_binding import MandatePayTransport

payer = GuardPayer(guard_client, wallet_id, approval_wait_sec=60)
http = httpx.AsyncClient(transport=MandatePayTransport(payer))      # 402 → 결제 → 재요청을 전송 계층에서 처리
client = AsyncOpenAI(base_url="http://localhost:4100/v1", api_key="-", http_client=http)
r = await client.chat.completions.create(model="skill/translator-lite",
                                         messages=[{"role": "user", "content": '{"text": "안녕하세요", "target_lang": "en"}'}])
print(r.choices[0].message.content, r.model_extra["mandatepay"]["receipts"][0]["txHash"])
```

## 7. 보안 고려사항

- **키 분리**: MCP 서버, LLM, MCP 클라이언트는 지갑 키를 보지 않습니다. 서명은 가드(보관 지갑) 또는 로컬 결제자만 합니다.
- **가맹점 인증**: 결제자는 Cart Mandate의 ES256K JWT를 고정된 가맹점 공개키로 검증하고, `cart_hash`가 주문 내용과 같은지 확인합니다. 수신 주소는 가맹점 디렉터리의 주소와 같아야 합니다.
- **만료·유효기간**: Cart TTL 상한, 서명 유효기간 상한(기본 300초)을 둡니다.
- **재사용 방지**: Payment Mandate의 nonce는 mandate 해시입니다. 결제 ID는 1회성이며 인자 해시에 묶입니다.
- **LLM 통제**: LLM은 결제 여부를 결정할 수 없습니다. 답변의 결제 금액·이미지 URL은 실제 영수증과 결과로만 만듭니다.
- **사람 승인**: 승인은 대화창 밖(승인 페이지, URL elicitation)에서 이뤄집니다.
- **위임 토큰**: 위임 결제는 토큰 사용자 지갑의 정책·예산 안에서만 일어납니다. 토큰을 폐기하면 즉시 멈춥니다.
- **환불 검증**: 환불·정산 이체도 가드가 원거래(흐름 ID, 결제자, 금액)와 대조한 뒤 서명합니다.

## 8. 적합성 체크리스트

**서버(가맹점)**

- [ ] `capabilities.extensions["org.hsp2026/mandatepay"]`를 광고한다 (MUST)
- [ ] 유료 도구에 `_meta` PricingInfo를 싣는다 (SHOULD)
- [ ] 확장을 광고한 클라이언트에만 확장 전용 결과를 보낸다 (MUST)
- [ ] 그 밖의 클라이언트에는 x402 v2 `isError` 형식을 쓴다 (MUST)
- [ ] `_meta["…/payment"]`와 `_meta["x402/payment"]`를 모두 받는다 (MUST)
- [ ] 결제 상태, 인자 해시 일치, 결제 1회성을 확인한 뒤 실행한다 (MUST)
- [ ] 성공 결과에 Receipt와 `x402/payment-response`를 붙인다 (MUST)
- [ ] 실행 실패 시 자동 환불하고 환불 영수증을 붙인다 (MUST)
- [ ] 결제 후 결과 미수령 건을 자동 환불한다 (MUST)

**클라이언트(결제자)**

- [ ] 결제할 수 있을 때만 확장을 광고한다 (MUST)
- [ ] 결제 서명 전에 정책 검사를 한다(가드 또는 로컬 정책) (MUST)
- [ ] 가맹점 서명과 수신 주소를 검증한다 (MUST)
- [ ] 결제 후 같은 도구·같은 인자로 재호출한다 (MUST)
- [ ] 차단 시 재시도하지 않고 사유를 호스트에 돌려준다 (SHOULD)
- [ ] 승인 대기를 포기하면 대기 중인 승인 요청을 취소한다 (MUST)

## 9. x402 v2 MCP 전송과의 관계

| 항목 | x402 v2 MCP 전송 | MandatePay |
|---|---|---|
| 결제 요구 | `isError` 결과 + PaymentRequired | 같음(x402 모드) + 확장 전용 결과(native 모드) |
| 결제 증명 | `_meta["x402/payment"]` | 같은 키 + `_meta["org.hsp2026/mandatepay/payment"]` |
| 정산 응답 | `_meta["x402/payment-response"]` | 같음 + HSP Receipt |
| 능력 협상 | 없음 | MCP 공식 확장(`capabilities.extensions`) |
| 호출 전 가격 공개 | 정의 없음 | Tool `_meta` PricingInfo |
| 가맹점 서명 주문서 | 없음 | HSP Cart Mandate(ES256K JWT, 인자 해시 결합) |
| 정책·사람 승인 | 정의 없음 | 가드 판단(`decision`), URL elicitation / `payment_status` 재개 |
| 환불 | 정의 없음 | 실행 실패·미수령 자동 환불 |
| OpenAI API | 해당 없음 | `/v1/models` 가격, 402 헤더, `mandatepay` 확장 필드, 스트리밍 결제 이벤트 |

## 10. 참조 구현

| 위치 | 내용 |
|---|---|
| `hspkit/mandatepay/spec.py` | 상수, 객체 생성·검증, 오류 코드 |
| `hspkit/mandatepay/server.py` | `MandatePayServer` — MCP 서버 확장(도구 호출 가로채기, 방식 결정, 결과 표현) |
| `hspkit/mandatepay/client.py` | `MandatePayClient` — MCP 클라이언트 확장(결제 요구 결과 처리) · `GuardPayer` · `LocalKeyPayer` |
| `hspkit/mandatepay/openai_binding.py` | OpenAI 오류·completion·chunk·SSE, `MandatePayTransport`(OpenAI SDK용) |
| `hspkit/mandatepay/settle.py` | `signed-mandate` 중계 |
| Agent Market `/mcp` | MandatePay MCP 서버(Streamable HTTP). Claude Desktop용 stdio 프록시 `python -m agent_market.mcp_server` |
| Agent Market `/v1` | OpenAI 호환 API(`skill/*`, `agent-market/auto`) |
| Agent Market `/chat` | 데모 채팅. OpenAI 스트리밍 API로 에이전트를 부르고, 에이전트는 MCP + MandatePay로 스킬을 구매 |
| `agent-market/backend/tests/test_mandatepay.py` | native·로컬 서명 중계·x402 호환·위임·승인 재개·OpenAI 402·스트리밍·미수령 환불 테스트 |
