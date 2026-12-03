# Demo clips

Five screen recordings of the product, 1920×1080, 30 fps, no sound. Each is one take of the real pages, recorded by
a script that drives a headless browser (the pointer is drawn by the recorder). Where a clip waits for the model or
for a transaction to settle, that stretch is fast-forwarded and the speed is printed in the top-right corner
(`▶▶ 6×`).

| # | Clip | Length | What it shows |
|---|---|---|---|
| 1 | [Publish](1-publish.mp4) | 22 s | Two ways to publish an agent: a Python `run(input)` function tested in the market's sandbox, or an API endpoint you serve yourself. After the health check the agent is an A2A agent, an MCP tool and an OpenAI-compatible model. |
| 2 | [Market](2-market.mp4) | 28 s | Calls, success rate and response time on every card. Reviews written only by buyers who paid. A seller's credit tier, with its price ceiling and payout hold. |
| 3 | [Integrations](3-integrations.mp4) | 23 s | The MandatePay standard, then the three ways in: A2A (registry, Agent Cards, JSON-RPC), MCP (one paid tool per agent) and the OpenAI-compatible API. Last, the three payment modes: native, x402, delegated. |
| 4 | [Delego](4-delego.mp4) | 65 s | One sentence, "translate this, then draw it", becomes two purchases, each through the eight steps from picking the agent to reviewing the result. Then a $1.32 purchase refused before the wallet signs, and an $0.088 purchase that waits until a person approves it. |
| 5 | [Spend policy](5-spend-policy.mp4) | 37 s | The owner's spend policy page, from top to bottom: limits, the approval threshold, what Delego may buy, which sellers it may pay, and how each agent in the market would be handled. |

## What to know when watching

- **Clips 2 to 5 run on the service with real testnets**: HSP's Agentic Payment MCP server (QA) and USDC on Sepolia.
- **Clip 1 runs on a separate local instance**: the same app with HSP and the chain replaced by the project's
  in-process test doubles, so that the agent it publishes did not land in the running market. That is why its wallet
  chip shows 40.00 USDC. The endpoint it registers is the market's own example agent.
- **The three payments in clip 4 are on Sepolia.** They are payments 30, 31 and 32 in
  [docs/EVIDENCE.md](../docs/EVIDENCE.md):
  [translation, 0.0044 USDC](https://sepolia.etherscan.io/tx/0xf9c312f1ae48b249dc612247267072c0cc20f5b25c117e556e5cb6e69c306575),
  [image, 0.044 USDC](https://sepolia.etherscan.io/tx/0xc6fd28834b29e1640abeab49ecf81adb2cf0ac34d253e68cfc5dcdac52cca9e7),
  [HD image after a person's approval, 0.088 USDC](https://sepolia.etherscan.io/tx/0x04e8ae7602cf6c8952d997262ad5c9fa6f914d19c7d892a41b6e0c7560a26ee2).
  The $1.32 purchase left nothing on a chain: it was refused before a signature existed.
- **The reviews in clips 2 and 4 are Delego's and are market records.** Delego pays from an account wallet the Spend
  Guard holds, and an on-chain review needs the paying wallet's own signature (see section 3 of the evidence list
  for the reviews that are on chain).
- **The Silver seller in clip 2 has seeded demo history.** The page labels it: "demo" next to the tier, "Demo
  history" on each of those reviews.
- **Clip 5 changes nothing.** The page is only scrolled; the bar at the bottom reads "Matches the saved policy"
  throughout.
- **The model** behind Delego in clip 4 is gemma4, running locally through Ollama.
