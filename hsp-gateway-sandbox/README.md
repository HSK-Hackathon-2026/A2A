# HSP Gateway Sandbox

HashKey Merchant API v2.3.0(HSP)을 로컬에서 그대로 재현하는 게이트웨이입니다. live 자격증명(app_key, IP 허용목록) 없이도 전체 결제 흐름을 시연하고 테스트할 수 있습니다. `HSP_UPSTREAM_URL` 을 주면 실제 HashKey HSP 앞단의 **live 브리지**가 됩니다. HSP API를 고정 IP 하나로 HashKey에 전달하고, 환불·정산은 자체 relayer로 HashKey Chain에 보냅니다([아래](#live-브리지--실제-hsp-연동-hsp_upstream_url)).

체인은 두 가지 모드가 있습니다.

| `CHAIN_MODE` | 잔액·전송 | 용도 |
|---|---|---|
| `simulated` (기본) | SQLite 시뮬레이션 체인(1초 블록, 가짜 tx 해시, faucet 발행) | 오프라인 데모·자동 테스트 |
| `hashkey-testnet` | **HashKey Chain 테스트넷(chain id 133)의 실제 USDC 컨트랙트**로 결제·환불·정산 실행 | 실거래 검증 |

## 스펙과 같은 부분

- **Merchant API**
  - `POST /api/v1/merchant/orders`, `POST /api/v1/merchant/orders/reusable`
  - `GET /api/v1/merchant/payments`: 조회 조건은 `cart_mandate_id`, `payment_request_id`, `flow_id` 중 정확히 하나만 받습니다.
  - `GET /api/v1/merchant/payments/reusable`
- **HMAC 인증**
  - 헤더: `X-App-Key`, `X-Signature`, `X-Timestamp`, `X-Nonce`
  - 서명 메시지: `METHOD\nPATH\nQUERY\nbodyHash\nts\nnonce`
  - 허용 시간 오차 ±300초, nonce 재사용 불가
- **Cart Mandate 검증**
  - x402 v2 `method_data`: 네트워크·토큰·컨트랙트·chain_id 확인. `pay_to` 는 가맹점에 등록된 주소여야 합니다.
  - 금액: 표시 항목 합계가 total과 같아야 하고, `modifiers`(additional_display_items와 total, method_data_indexes 매칭)도 검사합니다.
  - `cart_expiry` 는 RFC 3339 형식이어야 합니다.
  - 가맹점 서명: ES256K `merchant_authorization` JWT의 서명, aud, cart_hash, 필수 클레임을 검증합니다.
- **오류 코드**: 10001 / 10002 / 10003 / 10004 / 40001 / 40002 / 50001 / 50002 (HTTP 상태도 스펙과 같음)
- **결제 레코드**: `PaymentItemResponse` 필드(금액·USD·가스·체인·상태·tx 등)
- **상태 머신**: payment-required → submitted → verified → processing → included → safe → finalized, 또는 failed
- **웹훅**
  - 헤더 `X-Signature: t=<ts>,v1=hex(HMAC(app_secret, "{t}.{raw}"))`
  - 전송 시점: included, safe, finalized, failed
  - 실패 시 최대 6회 지수 백오프로 재시도

## 공식 문서에 페이로드가 없는 결제자 API — 이 샌드박스의 정의

공식 문서는 결제자 쪽 API의 경로(`/api/v1/payment/pay-mandate`, `flow/:id`)만 소개하고 페이로드는 공개하지 않습니다. 이 샌드박스는 AP2와 x402 표준에 맞춰 다음처럼 정의했습니다.

| 경로 | 설명 |
|---|---|
| `GET /api/v1/payment/flow/{flow_id}` | Cart Mandate, 결제 옵션(옵션별 금액), facilitator 주소, 결제 내역 |
| `GET /api/v1/payment/flow/{flow_id}/typed-data?payer=&method_index=` | 브라우저 지갑(MetaMask)이 서명할 EIP-712 typed data |
| `POST /api/v1/payment/pay-mandate` | 본문 `{flow_id, payment_mandate: {payment_mandate_contents, user_authorization}}` |

토큰별 서명 방식:

- USDC: EIP-3009 `TransferWithAuthorization`
- USDT: Permit2 `PermitWitnessTransferFrom` (witness = 수신자 + mandateHash)

`pay-mandate` 를 받으면 게이트웨이는 다음을 차례로 검증합니다.

1. mandate_core 재계산: cart_hash, 금액, 수신자, 지불자, request_id, flow를 다시 계산해 일치하는지 봅니다.
2. EIP-712 서명자가 지불자와 같은지 확인합니다.
3. validBefore 가 지나지 않았는지 확인합니다.
4. nonce 를 재사용하지 않았는지 확인합니다.
5. 잔액이 충분한지 확인합니다.

모두 통과하면 시뮬레이션 체인에서 전송합니다. `CHAIN_MODE=hashkey-testnet` 이면 아래처럼 실제 체인에서 실행합니다.

## HashKey Chain 테스트넷 모드 (`CHAIN_MODE=hashkey-testnet`)

결제자가 서명한 Payment Mandate의 EIP-712 서명은 그 자체로 USDC 컨트랙트가 받는 **EIP-3009 `TransferWithAuthorization`** 입니다.
- 도메인: `USD Coin` v2, chain id 133, 컨트랙트 `0x8FE3cB719Ee4410E236Cd6b72ab1fCDC06eF53c6`
- 실제 컨트랙트의 `DOMAIN_SEPARATOR()` 와 같습니다.

게이트웨이는 결제를 이렇게 실행합니다.

1. 위 검증(mandate_core·서명·만료·nonce·잔액)을 통과한 결제만 진행합니다.
   - 잔액은 컨트랙트의 `balanceOf` 로 확인합니다.
2. 검증된 mandate_core로 authorization을 다시 만들어 `transferWithAuthorization(from,to,value,validAfter,validBefore,nonce,v,r,s)` calldata를 만듭니다.
3. `eth_call` 로 먼저 실행해 봅니다. revert 이유가 있으면 방송하지 않고 `payment-failed` 로 끝냅니다.
4. 게이트웨이의 facilitator(=relayer) 키가 EIP-1559 트랜잭션에 서명해 방송합니다. 가스(HSK)는 relayer가 냅니다.
   - 결제자 지갑에는 USDC만 있으면 됩니다.
5. 영수증을 따라가며 상태를 올립니다.
   - 영수증이 나오면 `payment-included` 입니다.
   - 노드의 `safe`·`finalized` 블록이 그 블록을 지나면 `payment-safe`·`payment-finalized` 입니다.
   - 영수증 status 0 이면 `payment-failed` 입니다.
6. 웹훅·조회 결과의 `tx_signature` 는 실제 tx 해시입니다. 탐색기 링크(`tx_explorer_url`, `explorer_url`)도 함께 줍니다.

treasury 환불·공급자 정산(`POST /sandbox/chain/transfer`)도 같은 방식으로 실제 체인에서 실행합니다.
- 서명: treasury 지갑의 EIP-3009 서명
- 가스: relayer가 냅니다.

| 항목 | 시뮬레이션 | `hashkey-testnet` |
|---|---|---|
| 결제(pay-mandate) | 가짜 블록에 포함 | USDC `transferWithAuthorization` 실제 실행 |
| 환불·정산(`/sandbox/chain/transfer`) | 가짜 블록에 포함 | 실제 실행 |
| 잔액(`/sandbox/balances/{addr}`) | SQLite | 컨트랙트 `balanceOf` |
| faucet(`/sandbox/faucet`) | 발행(mint) | relayer가 가진 USDC에서 `transfer`. 1회 `CHAIN_FAUCET_AMOUNT`(기본 1) 상한. 부족하면 `skipped` 와 이유를 돌려주고 호출자를 실패시키지 않습니다 |
| USDT(Permit2) | 지원 | 결제를 받지 않습니다(400, USDC 옵션을 쓰라는 안내). Permit2 사전 승인 트랜잭션이 필요하기 때문입니다 |
| `X-Sandbox-Simulate: fail` | 실패 시뮬레이션 | 방송하지 않고 실패로 기록 |
| DB 파일 | `data/gateway.db` | `data/gateway-hashkey-testnet.db` (실제 거래와 섞이지 않게 분리) |

환경변수:

| 변수 | 기본값 | 설명 |
|---|---|---|
| `CHAIN_MODE` | `simulated` | `hashkey-testnet` 이면 실제 체인 |
| `HSK_RPC_URL` | `https://testnet.hsk.xyz` | JSON-RPC |
| `HSK_EXPLORER_URL` | `https://testnet-explorer.hskchain.net` | tx·주소 링크 |
| `HSK_RELAYER_KEY_FILE` | `hsp-gateway-sandbox/.secrets/hsk-relayer.json` | relayer 키 파일(권한 0600, 처음 실행할 때 생성). `data/` 밖에 있어 `reset-data.sh` 로 지워지지 않습니다 |
| `HSK_RELAYER_KEY` | – | 키 파일 대신 쓸 키(이미 자금이 있는 테스트넷 키를 쓸 때) |
| `CHAIN_FAUCET_AMOUNT` | `1` | 온체인 faucet 1회 상한(토큰 단위). `0` 이면 끔 |
| `CHAIN_CONFIRMATIONS` | `tags` | `tags`: 노드의 safe/finalized 블록, `depth`: `SANDBOX_SAFE_DEPTH`/`SANDBOX_FINAL_DEPTH` 확인 수 |
| `CHAIN_POLL_INTERVAL` | `1.5` | 영수증 확인 주기(초) |

준비 순서:

1. 점검 스크립트를 실행합니다. relayer 주소를 알려 주고, 우리 서명이 실제 USDC 컨트랙트에서 통과하는지 `eth_call` 로 확인합니다. 읽기 전용이라 자금을 쓰지 않습니다.

   ```bash
   .venv/bin/python scripts/hsk-chain-check.py
   ```

2. relayer 주소로 테스트넷 HSK(가스)를 받습니다: https://faucet.hsk.xyz
   - 이체 1건에 약 0.0001 HSK가 듭니다(1 gwei 기준).
3. 결제에 쓸 테스트 USDC는 공개 faucet이 없습니다. HSP/HashKey에서 받아 다음 중 한 곳으로 보냅니다.
   - 사용자 지갑
   - relayer: 새 지갑에 `CHAIN_FAUCET_AMOUNT` 씩 나눠 줍니다.
   - 이 컨트랙트는 발행 권한이 제한되어 있습니다(`FiatToken: caller is not a minter`).
4. `CHAIN_MODE=hashkey-testnet` 으로 실행합니다. 저장소 루트의 `.env` 에 넣거나 환경변수로 줍니다.

   ```bash
   CHAIN_MODE=hashkey-testnet bash scripts/dev-all.sh
   ```

5. 탐색기(`/`) 상단과 `GET /sandbox/info` 의 `chain` 에서 다음을 확인합니다.
   - 모드
   - relayer 주소와 잔액
   - safe·finalized 블록

참고:

- 테스트넷 전용입니다. 메인넷(chain id 177)은 일부러 지원하지 않습니다.
- 운영 HSP에서는 HashKey 게이트웨이가 이 relayer(facilitator) 역할을 맡습니다. 결제자 쪽 서명 형식은 바뀌지 않습니다.
- Agent Market의 보관 지갑(사용자·treasury) 키는 `agent-market/data` 에 있습니다. `reset-data.sh` 를 실행하면 그 지갑에 남은 테스트 USDC는 회수할 수 없습니다. 지갑에는 소액만 두세요.

## live 브리지 — 실제 HSP 연동 (`HSP_UPSTREAM_URL`)

HashKey의 HSP(QA·스테이징·운영)는 Cloudflare 앞단에서 **허용목록에 등록된 출발지 IP만** 받습니다. 다른 IP의 요청은 HSP 앱에 닿기 전에 Cloudflare 403 차단 페이지로 막힙니다. 그래서 마켓의 모든 HSP 호출을 이 게이트웨이로 모아 **고정 IP 하나로** 내보냅니다.

```
Agent Market (HSP_MODE=live) ─ HMAC · Payment Mandate ─▶ 브리지 ─(HSP_PROXY_URL)─▶ HSP  /api/v1/merchant/*
                                                                                        /api/v1/payment/*
가드의 환불·정산 (EIP-3009 서명) ──────────────────────▶ 브리지 /sandbox/chain/transfer ─▶ HashKey Chain (relayer)
```

브리지는 다음처럼 동작합니다(`hsp_gateway/upstream.py`).

- **그대로 전달**: `/api/v1/merchant/*`, `/api/v1/payment/*` 요청의 경로·원본 쿼리·본문·HMAC 헤더(`X-App-Key`, `X-Signature`, `X-Timestamp`, `X-Nonce`)를 바꾸지 않고 HSP에 보냅니다. 가맹점의 HMAC 서명이 그대로 유효합니다. 샌드박스 전용 헤더(`X-Sandbox-Simulate`)는 내보내지 않습니다.
- **결제자용 flow 문서**: HSP의 `flow/:id` 응답 형식은 공식 문서에 없습니다. 그래서 브리지는 거기에 기대지 않습니다.
  - Cart Mandate: HSP 응답에 있으면 그것을, 없으면 브리지가 전달한 주문 요청에서 보관한 것을 씁니다.
  - 결제 옵션: Cart Mandate에서 직접 계산합니다.
  - 결제 내역: 공식 결제 조회 API(`GET /api/v1/merchant/payments?flow_id=`)를 `HSP_APP_KEY`/`HSP_APP_SECRET` 으로 서명해 읽습니다.
  - 결과는 샌드박스와 같은 형식이라 가드 코드가 그대로 동작합니다.
- **환불·정산**: HSP에는 환불·지급 API가 없습니다. treasury의 EIP-3009 서명 이체는 이 게이트웨이의 relayer가 HashKey Chain에 직접 보냅니다. 그래서 브리지는 `CHAIN_MODE=hashkey-testnet` 과 함께 실행합니다.
- **차단 안내**: Cloudflare 차단 페이지(HTML)는 JSON 오류(`code 10006`, HTTP 403)로 바꿔 돌려줍니다. 메시지에 출구 IP를 등록하거나 `HSP_PROXY_URL` 을 지정하라는 안내가 들어 있습니다.
- `GET /sandbox/upstream/check`: 브리지 서버의 출구 기준으로 다음을 점검합니다.
  - HSP가 보게 될 출구 IP
  - 인증 없는 요청의 결과(Cloudflare 차단 / HSP 앱 계층 도달)
  - 자격증명이 있으면 HMAC 인증 통과 여부

| 변수 | 기본값 | 설명 |
|---|---|---|
| `HSP_UPSTREAM_URL` | – | `qa`(https://merchant-qa.hashkeymerchant.com, 테스트넷 토큰), `stg`, `prod` 또는 URL. 설정하면 브리지 모드 |
| `HSP_PROXY_URL` | – | 고정 IP로 나가는 프록시. HTTP 프록시(`http://사용자:비밀번호@IP:포트`) 또는 SSH SOCKS5 터널(`socks5h://127.0.0.1:1080`). HSP 호출만 이 프록시로 나갑니다. 비밀번호는 화면·로그에 `***` 로 가립니다. 없으면 표준 `HTTPS_PROXY` 를 따르거나 직접 나갑니다 |
| `HSP_APP_KEY`, `HSP_APP_SECRET` | – | 결제 내역 조회용 가맹점 자격증명(Agent Market과 같은 값, 같은 `.env`) |
| `HSP_UPSTREAM_TIMEOUT` | `20` | HSP 요청 제한 시간(초) |

고정 IP를 마련하는 방법은 세 가지입니다.
1. 고정 공인 IP가 있는 서버(클라우드 VM 등)에서 이 게이트웨이를 실행합니다. Agent Market은 어디서든 그 브리지 주소를 `HSP_GATEWAY_URL` 로 가리킵니다.
2. 고정 IP 서버에 HTTP 프록시(tinyproxy, squid 등)를 두고, 이 게이트웨이를 `HSP_PROXY_URL` 로 그 프록시에 연결합니다.
3. 고정 IP 서버로 SSH SOCKS5 터널(`ssh -D 127.0.0.1:1080`)을 열고 `HSP_PROXY_URL=socks5h://127.0.0.1:1080` 로 지정합니다. 현재 QA 구성과 절차는 [docs/HSP-QA-고정IP.md](../docs/HSP-QA-고정IP.md)에 있습니다.

어느 쪽이든 그 IP를 HashKey에 허용 요청합니다. 접근 점검은 `.venv/bin/python scripts/hsp-live-check.py` 로 합니다.

한계:
- HSP 결제자 API(`POST /api/v1/payment/pay-mandate`)의 요청 형식은 공식 문서에 없어, 이 샌드박스의 정의를 그대로 보냅니다. IP 허용과 자격증명을 받은 뒤 `hsp-live-check.py --create-order` 와 첫 결제로 확인해야 합니다.
- USDT(Permit2)는 HSP의 spender(facilitator) 주소가 필요합니다. HSP flow 문서가 주지 않으면 브리지로는 결제할 수 없습니다. USDC(EIP-3009)는 필요 없습니다.
- 웹훅은 HashKey 콘솔에 등록한 공개 HTTPS 주소로만 옵니다. 없으면 Agent Market이 결제 조회 API를 주기적으로 호출해 상태를 맞춥니다.

## 샌드박스 전용

| 경로 | 용도 |
|---|---|
| `POST /sandbox/merchants` | 가맹점 온보딩 (ES256K 공개키 → app_key / app_secret) |
| `POST /sandbox/faucet` | 테스트 USDC/USDT 발행 (온체인 모드: relayer 보유분에서 상한만큼 전송) |
| `GET /sandbox/balances/{address}` | 잔액 조회 (온체인 모드: `balanceOf`) |
| `POST /sandbox/chain/transfer` | EIP-3009 서명 이체. 환불·정산 relayer 역할 (온체인 모드: 실제 `transferWithAuthorization`) |
| `GET /sandbox/info` | 게이트웨이 정보. `chain` 에 모드·RPC·relayer 주소·잔액, 브리지 모드면 `upstream` 에 HSP 주소·프록시(가림)·전달 건수·마지막 결과 |
| `GET /sandbox/upstream/check` | 브리지 모드 전용. 출구 IP와 HSP 접근(차단·도달·인증) 점검 |
| `GET /sandbox/flows`, `/sandbox/payments`, `/sandbox/chain/txs`, `/sandbox/chain/blocks`, `/sandbox/webhooks`, `/sandbox/stats` | 탐색기용 조회 |
| `POST /sandbox/dev-wallet/pay` | 체크아웃 페이지의 테스트 지갑 결제 |
| 헤더 `X-Sandbox-Simulate: fail` | 온체인 실패(revert) 시뮬레이션 |

- 체크아웃 페이지: `/flow/{flow_id}` (MetaMask EIP-712 서명 또는 테스트 지갑)
- 탐색기: `/`
- 블록 생성: 1초 간격. 3 confirmations 이면 safe, 6 이면 finalized 입니다. `SANDBOX_BLOCK_TIME`, `SANDBOX_SAFE_DEPTH`, `SANDBOX_FINAL_DEPTH` 로 조정합니다.

## 실행 · 테스트

```bash
bash scripts/run-gateway.sh
```

```bash
.venv/bin/python -m pytest -q hsp-gateway-sandbox/backend/tests
```

- `test_onchain.py` 는 메모리 HashKey Chain(`hsp_gateway.testing.FakeHskChain`)으로 온체인 모드를 검증합니다.
  - 가짜 체인은 FiatToken처럼 calldata를 풀고 EIP-712 서명을 직접 검증합니다.
- `network` 표시가 붙은 2건은 실제 HashKey Chain 테스트넷의 USDC 컨트랙트에 `eth_call` 만 보냅니다.
  - 확인하는 것: 우리 서명이 잔액 검사 단계까지 통과하고, 변조한 서명은 `invalid signature` 로 거부되는지입니다.
  - 오프라인이면 건너뜁니다.
- `test_upstream.py` 는 live 브리지를 검증합니다.
  - 온체인 모드 게이트웨이 하나가 HashKey HSP 역할을 합니다. `RecordingProxy` 가 고정 IP 프록시 역할을 합니다. 두 relayer는 같은 메모리 체인을 씁니다.
  - 확인하는 것: HMAC 요청의 프록시 경유 전달, 결제자 Payment Mandate 실행, 공식 조회 API만으로 만든 flow 문서, 환불의 브리지 relayer 실행, Cloudflare 차단 안내, 프록시 비밀번호 가림.
  - `network` 1건은 실제 HSP QA에 인증 없는 조회를 1번 보내, 응답(현재 IP에서는 Cloudflare 차단)을 올바르게 판별하는지 봅니다.

