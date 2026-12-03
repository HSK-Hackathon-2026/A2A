# On-chain evidence (testnets)

Everything the project claims to have done on a chain, as the chains themselves report it. The lists below were
read from public nodes on 2026-12-03 (Sepolia up to block 12260576), not from the market's database:

- **Payments**: every USDC `Transfer` into the team's receiving address on Sepolia.
- **Reviews**: every EAS `Attested` event under the two review schemas on HashKey Chain testnet, with the
  attestation each one points to read back from EAS.

| | Count | Where |
|---|---|---|
| Payments through HSP, settled in USDC | **32** (0.732789 USDC) | Ethereum Sepolia (11155111) |
| Reviews of paid calls, recorded as EAS attestations | **10** (8 through `ReviewResolver` 2.0.0, 2 through 1.0.0) | HashKey Chain testnet (133) |
| Review contracts deployed | 2 (`ReviewResolver` 2.0.0 in use, 1.0.0 before it) | HashKey Chain testnet (133) |

Testnet tokens have no value. Nothing here ran on a mainnet.

## 1. Contracts and addresses

| What | Address or id | Transaction |
|---|---|---|
| `ReviewResolver` 2.0.0 (in use: a review needs the paying wallet's signature and the market's payment voucher) | [`0x60f3df95E20386e0Bb17D65B95f43CEd3Ef83217`](https://testnet-explorer.hskchain.net/address/0x60f3df95E20386e0Bb17D65B95f43CEd3Ef83217) | deployed in [`0xdffd84f9…9a881f`](https://testnet-explorer.hskchain.net/tx/0xdffd84f99868b1acd7c07414708ec6418a7a0936de5158b0d5d265e04c9a881f) on 2026-12-01 13:38:08 UTC |
| Review schema of 2.0.0 | `0xfacc4ab8110ac6f15530a2d168be1cc8989ee5a1c6e8dd6208ba8813eeb27f6d` | registered in [`0xa0b6e94e…6b451c`](https://testnet-explorer.hskchain.net/tx/0xa0b6e94ec9d756d9402c84ed40e30bffea9b484c2100b57042fa5ac91d6b451c) |
| `ReviewResolver` 1.0.0 (earlier design: the market's key alone) | [`0xA3E7E259021f83e83967Fd25605490911B0b2C2e`](https://testnet-explorer.hskchain.net/address/0xA3E7E259021f83e83967Fd25605490911B0b2C2e) | deployed in [`0xb3fae27b…c5cef8`](https://testnet-explorer.hskchain.net/tx/0xb3fae27b777cdde20a137fe695da1a05fc7c02bb56f1a12ff1760ba138c5cef8) |
| Review schema of 1.0.0 | `0xb7f7e99733d3c2dd4cfd72e171fa2b58452362891cc49a1c2a65a6aed15356ba` | |
| EAS (predeployed on HashKey Chain) | `0x4200000000000000000000000000000000000021` | |
| Payment token: Sepolia USDC (EIP-3009) | [`0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238`](https://sepolia.etherscan.io/token/0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238) | |
| Receiving address of the team (`Call of Agents`) | [`0xCDd6c69e04C8FE14877102A201037DCda3AAe092`](https://sepolia.etherscan.io/address/0xCDd6c69e04C8FE14877102A201037DCda3AAe092#tokentxns) | |

## 2. Payments: HSP orders settled in USDC on Sepolia

All 32 transfers were submitted by one account, `0x85afd346143690afbec392524a8bae1e9ea8f500`, calling USDC's
`transferWithAuthorization`: the payer only signs an EIP-3009 authorization and HSP submits it. Two wallets paid:

- **Buyer agent** `0x9d01B593A9e901bF0B3512e212e4CCdbFe0E8A82`: a self-custody wallet. The command-line buyer agent
  (`scripts/a2a-agent.py`) signs with its own key under its owner's policy file. 13 payments.
- **Delego** `0x5EEe6eA8DF6A040daE62177Da72EC7c6b5a6da92`: the demo account's wallet, held by the Spend Guard. Delego
  pays from it after the pre-signature checks and the spend policy. 19 payments.

| # | Time (UTC) | USDC | Payer | Reviewed on chain | Transaction |
|---|---|---|---|---|---|
| 1 | 2026-12-01 05:49:48 | 0.011004 | Buyer agent | review 1 | [`0x10ebbb79…3bf6cb`](https://sepolia.etherscan.io/tx/0x10ebbb793e02d88ce2e3c192e0cb03be85e7566c486807fabee28e9aec3bf6cb) |
| 2 | 2026-12-01 06:51:48 | 0.011004 | Buyer agent | review 2 | [`0x18ce1d62…16f47f`](https://sepolia.etherscan.io/tx/0x18ce1d6209cc0c8e13ca94619acc7907415dc7b233b4418fa7d15967a716f47f) |
| 3 | 2026-12-01 07:12:24 | 0.011004 | Buyer agent |  | [`0x6d4220a0…119338`](https://sepolia.etherscan.io/tx/0x6d4220a0db498b35432c84d1dc3cfad2a6cbb221b3961d86b5ee5b0be8119338) |
| 4 | 2026-12-01 13:42:24 | 0.011004 | Buyer agent | review 3 | [`0x02645df6…e4182e`](https://sepolia.etherscan.io/tx/0x02645df61124cec250ca3227d5fc3a0b6b49fe0d218d3c6fd72bc9c4bde4182e) |
| 5 | 2026-12-01 14:01:24 | 0.011004 | Buyer agent | review 4 | [`0xe83f1d94…9bc0b0`](https://sepolia.etherscan.io/tx/0xe83f1d94350ac38f67bcdfa73b697d57e9015f1613232970f8d461ba9d9bc0b0) |
| 6 | 2026-12-01 14:13:48 | 0.011004 | Buyer agent |  | [`0x9b91ee67…e08df0`](https://sepolia.etherscan.io/tx/0x9b91ee67c8740e77aa06f5a29ffaaa5cbed0737757ea207ec37dec0a64e08df0) |
| 7 | 2026-12-01 14:14:00 | 0.011004 | Buyer agent |  | [`0x0b6cdd86…19875c`](https://sepolia.etherscan.io/tx/0x0b6cdd860ee672c082261ddbe1ddaa3b78772ad988892da493495030d819875c) |
| 8 | 2026-12-02 09:31:36 | 0.004401 | Delego |  | [`0x17edc267…31262d`](https://sepolia.etherscan.io/tx/0x17edc267e07a47284f9d21e4f3413c48d6adeca40106b5999bde1aca1231262d) |
| 9 | 2026-12-02 09:32:00 | 0.044009 | Delego |  | [`0xb62c8d60…0d81ce`](https://sepolia.etherscan.io/tx/0xb62c8d6044a80ed130a0b9a2197207959eb49d13f627388a7e777f2dc90d81ce) |
| 10 | 2026-12-02 13:58:12 | 0.022007 | Buyer agent | review 5 | [`0xd958fb5b…63232c`](https://sepolia.etherscan.io/tx/0xd958fb5b1b791e2ebe75e3065b36c35fdee9357f6a0a635db24c9addfd63232c) |
| 11 | 2026-12-02 13:59:24 | 0.022007 | Buyer agent | review 6 | [`0x28a484e1…0011b6`](https://sepolia.etherscan.io/tx/0x28a484e1f3c2f2e984c4529e1cf6f34acebea1af87985b489f04ad224d0011b6) |
| 12 | 2026-12-02 14:02:00 | 0.022007 | Buyer agent | review 7 | [`0xaab61971…965ea7`](https://sepolia.etherscan.io/tx/0xaab61971c0c988748677d5cee8ec9fd4eb415aaf37fcc2452322565f60965ea7) |
| 13 | 2026-12-02 14:02:24 | 0.022007 | Buyer agent | review 8 | [`0xff6f58f7…3a93f2`](https://sepolia.etherscan.io/tx/0xff6f58f779ba8cccfe4e351e9817bade05c366b5defac016e5827074ae3a93f2) |
| 14 | 2026-12-02 14:24:48 | 0.004401 | Delego |  | [`0x35130b8e…2a91ff`](https://sepolia.etherscan.io/tx/0x35130b8e4414a97fa53b7ea4c62cf29d1cb37981528fe1942cf62427142a91ff) |
| 15 | 2026-12-02 14:26:36 | 0.044014 | Delego |  | [`0x55870ccf…de3695`](https://sepolia.etherscan.io/tx/0x55870ccfdad09164eadecd0ca7c67fccf4ff89b1d36419877d771e71a1de3695) |
| 16 | 2026-12-02 15:10:12 | 0.022007 | Buyer agent | review 9 | [`0x3a7355dd…d8e635`](https://sepolia.etherscan.io/tx/0x3a7355dd4c15ff142cb08fbd1a7cb81505b0ac520aae1f5437c906589dd8e635) |
| 17 | 2026-12-02 15:10:36 | 0.022007 | Buyer agent | review 10 | [`0x728de66c…5a22f4`](https://sepolia.etherscan.io/tx/0x728de66c28175be42623ad4790bf4f1a881eca3a1535d9245628961ba65a22f4) |
| 18 | 2026-12-02 15:31:36 | 0.004401 | Delego |  | [`0xd3324bbd…53a234`](https://sepolia.etherscan.io/tx/0xd3324bbd33149201ca8ab15bdc4220be1c13a7d017a2e5bad486e0b1d253a234) |
| 19 | 2026-12-02 15:32:00 | 0.044009 | Delego |  | [`0x2c0fd7ce…9ae226`](https://sepolia.etherscan.io/tx/0x2c0fd7ce8ccd3dbe8cd3077c54cd27791a0bba939725b54fe3dd2444a09ae226) |
| 20 | 2026-12-02 16:32:12 | 0.004402 | Delego |  | [`0xfeec48d3…4f0bf8`](https://sepolia.etherscan.io/tx/0xfeec48d3992f00610be40f0a49bedf562fd5d5132358f63aa17f6fcaf14f0bf8) |
| 21 | 2026-12-02 16:32:36 | 0.044014 | Delego |  | [`0x6b510173…5d49a6`](https://sepolia.etherscan.io/tx/0x6b510173680afd7a5c02dceed70cab3e5e4c183ac1a9c731599393be315d49a6) |
| 22 | 2026-12-02 17:07:12 | 0.004401 | Delego |  | [`0xdf874708…f12461`](https://sepolia.etherscan.io/tx/0xdf8747084b80a0a66e5de97e9940d2875366bc04d4f59bf913dd8e74c6f12461) |
| 23 | 2026-12-02 17:07:24 | 0.004401 | Delego |  | [`0x1a3f6260…673269`](https://sepolia.etherscan.io/tx/0x1a3f6260f20835400aacf1171df8cea4379db17b1a4058af8350614eff673269) |
| 24 | 2026-12-02 17:07:36 | 0.044009 | Delego |  | [`0x63d99fe5…316f95`](https://sepolia.etherscan.io/tx/0x63d99fe591143cb82fbcd70ff6dd28777f138cb4eacf1ec6c378fcaa00316f95) |
| 25 | 2026-12-02 17:07:48 | 0.044009 | Delego |  | [`0x8e1b395a…f6b612`](https://sepolia.etherscan.io/tx/0x8e1b395a554ccaa43f22e3e9ee8a047bbf644dc7d0b1e2d3717d8eee73f6b612) |
| 26 | 2026-12-02 17:32:36 | 0.004401 | Delego |  | [`0xb78e4fcc…1cd9fc`](https://sepolia.etherscan.io/tx/0xb78e4fcccc90207e266a9bea6640c21042adf1efd8fc031a1cdf38a3c21cd9fc) |
| 27 | 2026-12-02 17:33:00 | 0.044009 | Delego |  | [`0x91050dd8…4c0f4c`](https://sepolia.etherscan.io/tx/0x91050dd895bceb15116c225d6d4299df86b4e016eac96c0ec278b087d74c0f4c) |
| 28 | 2026-12-02 17:47:00 | 0.004401 | Delego |  | [`0xaa6a7da0…acaf1e`](https://sepolia.etherscan.io/tx/0xaa6a7da06f40dab12562d810834d56513807eba87484519c53468da344acaf1e) |
| 29 | 2026-12-02 17:47:24 | 0.044009 | Delego |  | [`0x6bc510ca…13f764`](https://sepolia.etherscan.io/tx/0x6bc510ca294c8c40c2991a21192766b5fd4423a3528361f0a0b095aecd13f764) |
| 30 | 2026-12-02 18:33:24 | 0.004401 | Delego |  | [`0xf9c312f1…306575`](https://sepolia.etherscan.io/tx/0xf9c312f1ae48b249dc612247267072c0cc20f5b25c117e556e5cb6e69c306575) |
| 31 | 2026-12-02 18:33:48 | 0.044009 | Delego |  | [`0xc6fd2883…cca9e7`](https://sepolia.etherscan.io/tx/0xc6fd28834b29e1640abeab49ecf81adb2cf0ac34d253e68cfc5dcdac52cca9e7) |
| 32 | 2026-12-02 18:35:24 | 0.088018 | Delego |  | [`0x04e8ae76…a26ee2`](https://sepolia.etherscan.io/tx/0x04e8ae7602cf6c8952d997262ad5c9fa6f914d19c7d892a41b6e0c7560a26ee2) |

Payment 32 is the one a person approved in the Delego chat: 0.088 USDC is above the demo account's approval
threshold of 0.08, so the wallet signed only after the approval.

## 3. Reviews: EAS attestations on HashKey Chain testnet

Each review names the payment it is about (`paymentTx`, `paymentChainId`), and every one of those payments is in
the table above. In all of them the attester EAS recorded is the wallet that paid, and none has been revoked.

| # | Time (UTC) | Resolver | Score | Reviews payment | Seller wallet | Transaction |
|---|---|---|---|---|---|---|
| 1 | 2026-12-01 06:22:54 | 1.0.0 | 5 / 5 | 1 | `0x0ef24cae…7e2633` | [`0x1baec9d8…842570`](https://testnet-explorer.hskchain.net/tx/0x1baec9d8ad7238860f8f368ec02f901f49f8f60f04ae9fdf15cf074949842570) |
| 2 | 2026-12-01 06:52:52 | 1.0.0 | 5 / 5 | 2 | `0xff7a7a0e…ba6c93` | [`0x7475e0cd…8dad9e`](https://testnet-explorer.hskchain.net/tx/0x7475e0cdf56d80fd57f51121f672de2df745c608f66073ce5d6b5130688dad9e) |
| 3 | 2026-12-01 13:42:44 | 2.0.0 | 5 / 5 | 4 | `0x0ef24cae…7e2633` | [`0x9a2bb553…a3d9c3`](https://testnet-explorer.hskchain.net/tx/0x9a2bb55323816a9f73e863cc4af37e3c655159e2ad7db60880e704b653a3d9c3) |
| 4 | 2026-12-01 14:01:38 | 2.0.0 | 4 / 5 | 5 | `0x0ef24cae…7e2633` | [`0xd0bd1455…f1af53`](https://testnet-explorer.hskchain.net/tx/0xd0bd1455b2aee19a4815e665e0925d722d3f87a676e75ed968d8e84283f1af53) |
| 5 | 2026-12-02 13:58:32 | 2.0.0 | 1 / 5 | 10 | `0x9dcda83d…19c51b` | [`0x74d99f14…23b63e`](https://testnet-explorer.hskchain.net/tx/0x74d99f148da53b573d84d5f4fe153c5fe9d00b3127431f31bcc3443cb823b63e) |
| 6 | 2026-12-02 13:59:46 | 2.0.0 | 1 / 5 | 11 | `0xcf5d2f9d…28d388` | [`0x8e52f997…544dcb`](https://testnet-explorer.hskchain.net/tx/0x8e52f997b70f85e8695b189019dac1ac75373b40cee6310ef72a2b8e1f544dcb) |
| 7 | 2026-12-02 14:02:10 | 2.0.0 | 1 / 5 | 12 | `0x68abf254…27b827` | [`0x98df01af…1c4aa5`](https://testnet-explorer.hskchain.net/tx/0x98df01af83bdc2bcca639c5cf2bd85988c9e3584b1f648b09fc550f7161c4aa5) |
| 8 | 2026-12-02 14:02:34 | 2.0.0 | 1 / 5 | 13 | `0x27e1c079…094c7c` | [`0x4a914504…47af3b`](https://testnet-explorer.hskchain.net/tx/0x4a914504f4f2c086fecc8f78573353818cebc30a151f4f98806953674b47af3b) |
| 9 | 2026-12-02 15:10:22 | 2.0.0 | 1 / 5 | 16 | `0x89f6d081…4cf7c7` | [`0x9c638a1a…28aa57`](https://testnet-explorer.hskchain.net/tx/0x9c638a1a5780ec3d8b7d5da27e03a2fc8c50ae02382de674d85e1b793c28aa57) |
| 10 | 2026-12-02 15:10:46 | 2.0.0 | 1 / 5 | 17 | `0x9f02d890…1d07dd` | [`0x803312b2…95a04a`](https://testnet-explorer.hskchain.net/tx/0x803312b2c46a0db77e3c5840ddd437d348623af8f716fa3fbb7d8bb66e95a04a) |

## 4. What is not on a chain

- **Reviews from custodial wallets.** A review goes on chain only when the paying wallet signs it, so reviews of
  payments made from an account wallet the Spend Guard holds (all of Delego's) stay in the market's own record.
  The market shows them as "market record only".
- **Refunds and seller payouts.** With the team's external receiving address these are operator actions
  ([SAFETY-NET.md](SAFETY-NET.md)) and are not part of this list.
- **The spend policy and the pre-signature checks.** They run before a signature exists. A refused payment leaves
  nothing on a chain, which is the point; the offline attack demo (`scripts/demo-attacks.py`) shows them.

## 5. Check it yourself

Open any link above, or ask a node directly. For example, the receipt of the last payment:

```bash
curl -s https://ethereum-sepolia-rpc.publicnode.com -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"eth_getTransactionReceipt","params":["0x04e8ae7602cf6c8952d997262ad5c9fa6f914d19c7d892a41b6e0c7560a26ee2"]}'
```
