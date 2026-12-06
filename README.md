# Decentralized Prediction for Real World Events: Improving the UMA Oracle

MITS6900G final project by Bruce Chen Wang and Huiqing Zhang.

- Report: [report/Final-Project-Report.pdf](report/Final-Project-Report.pdf)
- Presentation slides: [presentation/Presentation-Slides.pdf](presentation/Presentation-Slides.pdf)

## Overview

**The problem.** A prediction market needs someone to say what really happened. UMA, the oracle behind Polymarket, settles disputes with a token vote, so a whale (a holder of many tokens) who also holds a big market position can vote for the answer that pays it, even when that answer is false.

**Our fix.** This prototype settles Yes/No questions about real world events in two layers.

- **Layer 1: an LLM proposes.** After the observation cutoff, an LLM resolver with no bets in the market gathers evidence only through approved channels. Its evidence server runs in a permission sandbox. It asks any OpenAI-compatible LLM (or a fixed offline stub) for an answer and a confidence score. The resolver signs the answer with its private key, and the contract checks that signature before it accepts the answer. If nobody disputes the answer during the challenge window, it stands. An answer with confidence below 70 must be sent as `Unresolved`, which escalates the case straight to Layer 2.
- **Layer 2: verified people decide disputes.** Anyone except the resolver, the identity verifier and the jurors can dispute by paying a 0.1 ETH bond. The LLM may only post an answer once at least 10 jurors are registered, so every answer can be checked by a jury. A dispute or an escalation books a jury draw on a future block. Once that block exists, anyone clicks **Draw jury** (within one phase window), and ten verified jurors, known on the chain only by wallet and never by name, are picked at random into two panels of five. Jurors may never trade, each person has one vote, and votes stay sealed until the commit deadline (commit and reveal). An answer is certified only if at least 4 of 5 jurors in **each** panel reveal it.
- **Burden of proof.** If the panels do not certify an answer, a disputed case keeps the LLM answer (a dispute must win to change it), while an escalated case ends `Unresolved` and the market refunds both sides.
- **Bonds.** A dispute that wins gets its bond back. A dispute that fails loses its bond to the juror fund. In this prototype that money stays locked in the contract; paying jurors from it is future work.

Trading closes at the observation cutoff, so nobody can trade after seeing the LLM answer. All evidence is fictional, all funds are test funds, and everything runs on a local test chain (Anvil).

## Key terms

- **Blockchain:** a shared record of transactions that many computers keep identical copies of. Nobody can quietly change an old entry, because every copy would disagree. Think of a notebook that everyone can read, where pages can only be added and never torn out.
- **Smart contract:** a small program stored on a blockchain. It runs exactly as written, and nobody (not even its author) can change its rules once it is deployed. This project has three: the juror registry, the oracle and the market.
- **Wallet and private key:** a wallet is an account on the blockchain, named by its address. The private key is the secret number that controls it, like the only key to a safe. Whoever holds the key can send transactions and sign messages from that address.
- **Transaction:** a signed request to the blockchain, such as "buy 2 ETH of Yes" or "dispute case 6". Once it is included in a block it cannot be undone.
- **Oracle:** a service that tells a smart contract a fact from the outside world, such as a match result. A contract cannot look things up by itself, so it needs an oracle.
- **Prediction market:** people buy Yes or No shares on a question. Here the winners share the whole pool in proportion to what they paid; if the answer stays unresolved, everyone gets their money back.
- **UMA token vote:** UMA settles a disputed answer by a vote of people who have staked (locked up) UMA tokens. Votes are weighted by tokens, not by people. UMA needs 65% of all staked UMA to agree, and at least 5 million UMA to vote; otherwise the vote is repeated later.
- **Whale:** someone who holds a very large share of the tokens. In a token vote a whale, or a group that follows it, can outvote everyone else.
- **LLM (large language model):** a program trained on a lot of text that can read evidence and write an answer, like a very fast clerk. It can be wrong, which is why its answer can be disputed.
- **Sandbox:** a fenced area where a program runs with limited rights. Here Node's permission model lets the evidence server read only the evidence files and its own code, with no writing, no network and no starting other programs.
- **MCP (Model Context Protocol):** a standard way for an LLM tool to ask a separate server for information. Our MCP server answers questions such as "what rainfall did Station North record?" from the fictional evidence files.
- **API (application programming interface):** a fixed way for one program to ask another for data. The evidence API answers web requests such as `GET /weather/station-north`.
- **Hash (SHA-256, keccak256):** a function that turns any data into a short fingerprint. The same data always gives the same fingerprint, and changing even one letter gives a completely different one. SHA-256 and keccak256 are two common hash functions; the blockchain uses keccak256. The app shows the evidence fingerprint; the code calls it a digest, another word for a hash fingerprint.
- **Digital signature (ECDSA):** proof that the holder of a private key approved exactly this message, like a wax seal that only one ring can make. The resolver signs its answer with its private key, and the contract checks the signature. ECDSA is the signature method Ethereum uses.
- **Commit and reveal voting:** a juror first sends a sealed fingerprint of the vote (commit), and only after the commit deadline sends the vote itself (reveal). It is like handing in a sealed envelope: nobody can copy or react to another juror's vote.
- **Salt:** a random number mixed into the commit. Without it, someone could try "Yes" and "No", hash both, and see which one matches the sealed vote.
- **Identity commitment and secret pepper:** the identity verifier checks a juror's ID and stores only a fingerprint of the ID mixed with a secret value (the pepper). The same person always gets the same fingerprint, so one person cannot register two wallets, but nobody can read the ID back from the chain.
- **Random jury draw:** the jury is drawn at random using a future block's random value. The value does not exist yet when the dispute is sent, so nobody can choose the jurors by timing the dispute.
- **Dispute bond:** money (0.1 ETH) a disputer pays with a dispute. It comes back if the jurors overturn the LLM answer and is lost otherwise, which discourages disputes that only try to delay or cancel a market.
- **OpenAI-compatible:** uses the request and reply layout that OpenAI made popular for chat with an LLM. Many LLM servers accept it, so the resolver can talk to any of them without changes.
- **EIP-712:** an Ethereum standard for signing structured data. The signed message lists every field by name and includes the contract address and the chain, so a signature made for one contract cannot be reused on another.
- **Foundry, ethers and Playwright:** the tools behind the code. Foundry compiles and tests the contracts and runs the local chain; ethers is the library the web page and scripts use to talk to the chain; Playwright drives a real browser to test the web page.
- **Report URI:** the address (here a file path) of the saved conversation with the LLM.
- **Escalation:** when the LLM is unsure (confidence below 70) or cannot decide, the case goes straight to the jurors without waiting for a dispute.
- **Burden of proof:** who must convince the jurors. A disputer must win to change the LLM answer; if the jurors do not agree, the LLM answer stays.
- **Local test chain (Anvil):** a private blockchain running on your own computer with 20 funded test accounts. Nothing costs real money, and time can be moved forward with a command.
- **Attestation:** a fingerprint the resolver posts with its answer, combining the model name, the prompt, the evidence and the full conversation with the LLM. Anyone with the saved files can recompute it and see whether anything was changed.
- **Offline stub:** a small fixed program (`offline-stub-v1`) that stands in for a real LLM and gives the same answer every time, so the demo and tests repeat exactly.
- **Allowlist:** the short list of addresses the resolver is allowed to contact; every other address is refused.
- **CLI (command line interface):** a program you run by typing a command in a terminal, such as `node resolver/resolve.mjs`.
- **Challenge window:** the period after the LLM answer when anyone may dispute it; if nobody does, the answer stands.
- **Certify:** the jurors certify an answer when at least 4 of the 5 jurors in each panel reveal that same answer.

## Requirements

- [Foundry](https://book.getfoundry.sh/) (`forge`, `anvil`, `cast`). Solidity 0.8.24 is pinned; the first `forge build` may need internet access to fetch the compiler.
- Node.js 25 or later (tested on 26.14). The MCP evidence server runs under Node's `--permission` model.
- Python 3 (serves the web app, and runs the jury ledger in `ledger/` with Flask, pycryptodome and requests).
- Playwright's Chromium, only for the browser test (`npx playwright install chromium`).

The browser library (ethers 6.15.0) is included in `web/vendor/`, so the web app needs no build step.

## Quick start

Clone the repository and run everything from its root. Install the exact Node dependencies from the lockfile once:

```sh
git clone https://github.com/Biegle-W/decentralized-prediction-oracle.git
cd decentralized-prediction-oracle
npm ci
npx playwright install chromium   # only needed for npm run test:browser
```

**Terminal 1: the local chain**

```sh
anvil --host 127.0.0.1 --port 8545 --accounts 20 --quiet
```

Anvil runs silently on `http://127.0.0.1:8545` (chain ID 31337) with 20 funded, unlocked accounts.

**Terminal 2: the jury ledger node**

```sh
python3 -m venv ledger/.venv && . ledger/.venv/bin/activate
pip install -r ledger/requirements.txt
python ledger/node.py --port 5001 --config web/config.json
```

The node watches `web/config.json` (waiting if it does not exist yet, and starting a fresh chain whenever a new `node demo.mjs` writes a new deployment), mirrors every contract event into its proof of work chain, checks every jury draw, sealed vote, outcome, bond and payout independently in Python, and serves a block explorer at `http://127.0.0.1:5001`.

**Terminal 3: build, test and seed the demo** (keep it open for the `cast` commands used in the live demo)

```sh
forge build
forge test --offline
npm run test:resolver
node demo.mjs
```

- `forge build` compiles `src/JurorRegistry.sol`, `src/EventOracle.sol` and `src/PredictionMarket.sol`. Recent Foundry versions also print linter warnings (for example `block-timestamp` for the phase deadlines). They are expected and do not fail the build.
- `forge test --offline` reports 84 passing tests.
- `npm run test:resolver` reports 56 passing tests.
- `node demo.mjs` deploys the contracts, registers 13 jurors, plays cases 1 to 5 from start to finish, checks every outcome, bond and payout, leaves case 6 open for the live demo, writes `web/config.json`, archives the transcripts (cases 1 to 5) and dispute evidence files (cases 2 and 4) on the jury ledger node, and checks that the ledger synced and agrees with every case (pass `--no-ledger` to skip the ledger step). It ends with:

  ```
  PASS: all case outcomes, juror tallies, bonds, juror fund, comparison rows and payouts match.
  PASS: the jury ledger mirrored <n> contract events; jury draws, sealed votes, results, bonds and payouts of cases 1 to 5 match the contract; transcripts and evidence archived.
  ```

**Terminal 4: the web app**

```sh
python3 -m http.server 8000 --bind 127.0.0.1 --directory web
```

Open http://127.0.0.1:8000.

**Terminal 5 (optional): the local resolver endpoint** behind the browser's **Request LLM proposal** button

```sh
npm run resolver-endpoint -- --offline   # always the fixed offline-stub-v1
npm run resolver-endpoint                # uses the LLM_* settings below, or the stub
```

It prints `Resolver endpoint listening on http://127.0.0.1:8601` (with ` (offline-stub-v1)` when `--offline` is given). It listens only on this computer and accepts browser requests only from the local web app. Without it, the LLM proposal card shows the matching CLI command instead.

For a clean run at any time, restart Anvil (Terminal 1) and rerun `node demo.mjs` (Terminal 2 adopts the new deployment in `web/config.json` automatically).

## What to look at in the browser

The page header reads **Real world event oracle**. Use the **Case** menu to pick a case and the **Local demo wallet** menu to act as a role. At the bottom, **Comparison across sample cases 1 to 5** compares three decision rules on the same five cases:

| Decision rule | Correct | Incorrect | Unresolved |
|---|---:|---:|---:|
| LLM only (accept the LLM answer) | 3 | 2 | 0 |
| UMA style token vote (whale group controls 66% of all staked UMA) | 4 | 1 | 0 |
| Two layers: LLM and two juror panels (ours) | 4 | 0 | 1 |

The seeded cases:

| Case | Scenario (fictional) | Truth | LLM layer (confidence) | Dispute (bond) | Jurors P1 / P2 (Yes:No) | Two layer result | UMA style token vote | Payouts (ETH) |
|---|---|---|---|---|---|---|---|---|
| 1 | Station West at least 25 mm (31 mm) | Yes | Yes (95) | none | n/a | Yes ✓ (LLM answer unchallenged) | Yes ✓ | Trader 1 gets 3 |
| 2 | Cedar won the final 3 to 1; the whale holds a 60 ETH No position | Yes | Yes (97) | whale (bond forfeited) | 5:0 / 4:1 | Yes ✓ (both panels agreed) | No ✗ (the whale group votes its position) | Trader 1 gets 50, Trader 2 gets 25; the whale's 60 ETH loses |
| 3 | Formal ceasefire signed? (only a "humanitarian pause") | No | Yes (58), escalated | n/a | 1:4 / 0:5 | No ✓ (both panels agreed) | No ✓ | Trader 2 gets 3 |
| 4 | Misleading headline ("passes"; the article says "tabled") | No | Yes (88) | honest disputer (bond claimed back) | 1:4 / 1:4 | No ✓ (both panels agreed) | No ✓ | Trader 2 gets 4 |
| 5 | Two official sources conflict | Yes | Yes (60), escalated | n/a | 4:1 / 2:3 | Unresolved, refund (no panel agreement) | Yes ✓ | Both traders refunded 2 |

How to read the rows:

- **LLM only** is wrong on cases 3 and 4.
- **UMA style** sends disputed and escalated cases to a token vote that the demo script simulates (it is not UMA's contract). Following UMA's rule, an answer needs 65% of all staked UMA; if no answer gets there, the vote is repeated later, which we count as unresolved. The whale group (the whale trader plus stakers who follow it) controls 66% of all staked UMA and votes its market position on case 2, so its one error is the whale case. Every other case is voted honestly.
- **Two layers** makes no errors. Case 5 is genuinely contested: the LLM escalates at confidence 60, Panel 2 splits 2:3, and because the case was escalated rather than disputed it ends Unresolved and refunds both sides.
- **Bonds:** the whale's failed dispute on case 2 lost 0.1 ETH to the juror fund; the honest disputer on case 4 won and claimed its 0.1 ETH back.

The evaluation is illustrative: the cases are fictional, the juror votes are scripted and the token vote is simulated.

Suggested checks:

1. Select **Case 2**. The **Layer 1 · LLM proposal** card shows `Model ID` (`offline-stub-v1`), `Confidence` (`97`), `Rationale`, `Signed by` (`LLM resolver · 0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC · signature verified`), `Evidence fingerprint` and `Attestation`. **Dispute** shows `Disputed by` `Whale trader` and `Bond` `0.1 ETH · forfeited (the dispute failed; the bond went to the juror fund)`. **Layer 2 · Juror panels** shows `Panel 1 · Yes 5 · No 0 · Abstain 0` and `Panel 2 · Yes 4 · No 1 · Abstain 0`. **Jury ledger (Python chain)** shows `Synced at ledger block N · agrees with contract`, all five checks (`Draw`, `Sealed votes`, `Result`, `Bond`, `Payouts`) as `ok`, and links to the archived `LLM transcript` and `Dispute evidence`.
2. Switch **Local demo wallet** to **Whale trader**. **Market pools** shows `Yes pool` 15 ETH, `No pool` 60 ETH, the whale's position of No 60 ETH, and no **Claim** or **Claim bond** button.
3. Select **Case 4**: **Dispute** shows `Bond` `0.1 ETH · claimed (paid back to the disputer)`.
4. Select **Case 3** (escalated at confidence 58, the panels decide No) and **Case 5** (escalated at confidence 60, panels split 4:1 / 2:3, refunded).

## Live demo on case 6

Case 6 ("Did Station North record at least 25 mm of rain on 20 November 2026?") opens with its market open for one hour of chain time and then uses an 86,400 second phase window. Anvil's clock follows the real clock, so start the live demo within an hour of `node demo.mjs` (or rerun it on a fresh Anvil). Each entry in **Local demo wallet** reads `<role> · <first 8 characters of the address>`; pick the entry whose name starts with the role given below.

1. **Open the case.** Select **Case 6** in **Case**. The phase reads **Before cutoff · market open** and the status **Market open until the cutoff; the LLM proposal comes after it**.
2. **Trade before the cutoff.** Select **Trader 1**, set **Amount in ETH** to `2` and click **Buy Yes**; wait for `Confirmed 0x...`. Select **Trader 2**, set **Amount in ETH** to `1` and click **Buy No**.
3. **Juror trading ban.** Select any **Juror** wallet. **Market pools** shows **Registered jurors can never trade.** and no buy buttons.
4. **Cutoff.** In Terminal 3, move the chain clock past the cutoff:

   ```sh
   cast rpc evm_increaseTime 3601 && cast rpc evm_mine
   ```

   Click **Refresh**. The phase reads **Proposal**, the status **Awaiting the LLM proposal**, and a trader's **Market pools** card shows **Market closed at cutoff** with no buy buttons.
5. **Layer 1: signed LLM proposal.** Select **Organizer** and click **Request LLM proposal** (needs Terminal 5). Without Terminal 5, run `node resolver/resolve.mjs --case 6 --offline` in Terminal 3 and click **Refresh**. Either way the resolver signs the answer with the **LLM resolver** key (account 2), checks the signature locally, sends `proposeLLM` (which the contract accepts only because the signature recovers to the resolver address), and posts the transcript to the jury ledger if configured.
   - The status reads **LLM proposal: Yes** and the phase **Challenge**.
   - The **Layer 1 · LLM proposal** card shows `Model ID` `offline-stub-v1`, `Confidence` `95`, `Signed by` `LLM resolver · 0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC · signature verified`, the `Evidence fingerprint`, the `Attestation` and `Report URI` `resolver/out/case-6.json`. With Terminal 5 running, `Rationale` starts with `Station North: 29 mm`; without it, `Rationale` reads `See the transcript at resolver/out/case-6.json.` (the full rationale, the signature and the signer are in that file and in the CLI's JSON output).
6. **Dispute with a bond.** Select **Disputer**, enter `/evidence/north-dispute.txt` in **Counter evidence URL or label**, choose the file `web/evidence/north-dispute.txt` in **Counter evidence file**, and click **Dispute**. The 0.1 ETH bond is paid automatically, and the browser posts the evidence file to the jury ledger. The status reads **LLM proposal: Yes · disputed**, the phase **Commit · jury draw pending**, **Dispute** shows `Bond` `0.1 ETH · pending until finalize`, and **Layer 2 · Juror panels** reads **Jury draw pending (block N)**.
7. **Draw jury.** Select any wallet (for example **Trader 2**) and click **Draw jury**. Anvil only makes a block when asked, so the app first mines up to the booked block, then sends `drawJury`. **Layer 2 · Juror panels** now lists 10 different jurors, 5 per panel.
8. **Non juror voting ban.** Select **Whale trader**. The hint reads **Only the 10 jurors drawn for this case can vote.**
9. **Commit.** For the first 4 jurors listed in Panel 1 and the first 4 in Panel 2, select that juror's wallet, leave **Vote** at **Yes**, and click **Commit**. Each shows `committed (hidden)`; the vote and its 32 byte salt are saved in the browser's local storage.
10. **Reveal.** In Terminal 3, move past the commit window:

    ```sh
    cast rpc evm_increaseTime 86401 && cast rpc evm_mine
    ```

    Reload the page. Case 6 is selected again and the phase reads **Reveal**. For each of the same 8 jurors, select the wallet and click **Reveal** (the saved votes survive the reload). The panels show `Panel 1 · Yes 4 · No 0 · Abstain 0` and `Panel 2 · Yes 4 · No 0 · Abstain 0`.
11. **Finalize.** In Terminal 3, move past the reveal window:

    ```sh
    cast rpc evm_increaseTime 86401 && cast rpc evm_mine
    ```

    Click **Refresh**; the phase reads **Ready to finalize**. Click **Finalize** (any wallet may). The page shows **Result: Yes · Both panels agreed** and the **Finalization transaction:**. Within a couple of seconds the **Jury ledger (Python chain)** card updates to `Synced at ledger block N · agrees with contract`, `Result: ok`, and links to the archived `LLM transcript` and `Dispute evidence`.
12. **Bond and claim.** The jurors upheld the LLM answer, so the dispute failed: **Dispute** shows `Bond` `0.1 ETH · forfeited (the dispute failed; the bond went to the juror fund)`, and the **Disputer** has no **Claim bond** button. The juror fund now holds both forfeited bonds (case 2 and case 6). On a fresh Anvil the demo always deploys the oracle at the same address, so you can check it with:

    ```sh
    cast call 0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512 "jurorFund()(uint256)"
    ```

    It prints `200000000000000000 [2e17]` (0.2 ETH). Select **Trader 2** (losing No side): there is no **Claim** button. Select **Trader 1** and click **Claim**; **Market pools** shows **Claimed** 3 ETH, the whole 2 + 1 ETH pool.
13. **Optional: a new case.** As **Organizer**, click **New case**, copy the **Question** and **Resolution rules** exactly from `resolver/specs/case-1.json` (Question: `Did Station West record at least 25 mm of rain on 20 November 2026?`; Resolution rules: `Resolve YES if the official daily report for Station West shows 25 mm or more of rain on 20 November 2026, otherwise NO. Fictional demo case.`), leave **Observation cutoff (optional, local date and time, counted from now)** blank (the cutoff is then 10 minutes after the current chain time), set **Phase window in seconds** (for example `3600`), and click **Register case**. The page switches to the new case (case 7 on a fresh chain) in **Before cutoff · market open**. Move past the cutoff with `cast rpc evm_increaseTime 601 && cast rpc evm_mine` and click **Refresh**. Cases you create have no built in evidence plan, so run the resolver CLI with the plan written for that same question: `node resolver/resolve.mjs --case 7 --spec resolver/specs/case-1.json --offline`. The resolver refuses a plan whose question or rules differ from the case. Then click **Refresh**. For a 3600 second window, advance time with `cast rpc evm_increaseTime 3601 && cast rpc evm_mine`.

If a juror's commit fails and the juror then picks a different vote, the app replaces the saved vote and salt before trying again, so the later reveal always matches what is on the chain.

## Jury ledger (our own Python blockchain)

The `ledger/` folder is a proof of work blockchain of our own. It applies the concepts taught with the course's base blockchain code, in our own implementation (Flask node, SHA-256 block links, proof of work with difficulty `000`, RSA-signed transactions, fixed mining reward and longest valid chain consensus) and tightly linked to the three Solidity contracts (`JurorRegistry`, `EventOracle` and `PredictionMarket`). The contracts remain the source of truth; the ledger mirrors, independently verifies and archives their work.

- **Deployment-bound genesis:** block 1 embeds the deployment link from `web/config.json` (`chain_id`, `instance` and the three contract addresses). A chain with a different genesis link is invalid. When `node demo.mjs` writes a new deployment instance, a running node starts a fresh chain automatically.
- **Mirroring contract events:** a background follower polls the Ethereum node over JSON-RPC and relays every event of the three contracts in exact `(eth_block, log_index)` order as signed `event` transactions, together with the Ethereum block number, block hash, transaction hash, log index, decoded event arguments and decoded call data (`question`, `rules`, `cutoff`, `window`, sealed vote commitments and vote salts).
- **Verification against Ethereum:** on every submit and on every full chain replay, each node checks every `event` record against the Ethereum node: the transaction receipt must exist with status 1 and matching block number and canonical block hash, the log at `log_index` must come from the linked contract with identical decoded arguments, `eth_getLogs` must contain no skipped known event (no gap), and the decoded call data fields must match the transaction input. Nobody can invent, alter, reorder or leave out a record, so the relaying node needs no trust.
- **Independent checks:** while replaying the chain, Python independently recomputes five checks for every case and reports each as `ok`, `mismatch`, `pending` or `not checked`:
  - **Draw:** recomputes `_drawJurors` from the draw block hash, case ID and juror pool size at the first `JuryDrawPending`.
  - **Sealed votes:** checks every commit is by a drawn juror on the right panel, every reveal follows a commit, and `keccak256(abi.encode(...))` of the revealed vote and salt matches the sealed commitment.
  - **Result:** recomputes the outcome and reason using the two-panel 4-of-5 rule and burden of proof rule.
  - **Bond:** checks a winning dispute refunds the 0.1 ETH bond once and a failed dispute forfeits it in the finalization transaction.
  - **Payouts:** checks every `Claimed` amount against the market pool and refund rules.
- **Document archive:** `document` transactions store off-chain files that the contract only holds as hashes: full LLM resolver transcripts (`llm_transcript`, up to 512 KiB, verified by canonical JSON SHA-256 and `keccak256` attestation against `LLMProposed.attestation`) and dispute evidence files (`dispute_evidence`, base64, up to 64 KiB decoded, verified by SHA-256 against `Disputed.evidenceHash`). `POST /documents/new` accepts files for the active deployment instance (201 accepted, 202 waiting until the contract event is mirrored, 406 rejected, 409 instance mismatch), and `GET /documents/<case_id>/<kind>` serves them to the browser and explorer.
- **Wallets, mining and consensus:** each node generates its own RSA key in `ledger/data/node-<port>.json` (gitignored, no shared secret file) to sign records it relays, mines pending transactions into proof of work blocks (hash starting with `000`), and exposes a block explorer at `/`. Two nodes started with the same `web/config.json` can sync via `POST /nodes/register` and `GET /nodes/resolve`, which replays every rule against Ethereum and adopts the longest valid chain that keeps every event and document the node already holds.
- **Limitations of the ledger:** it trusts the Ethereum JSON-RPC node it reads from, does not handle Ethereum chain reorganisations, and binds one chain to one deployment instance.

```sh
cd ledger
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m unittest -v                                          # 21 tests (no network needed; one reads resolver/out/case-2.json and is skipped until node demo.mjs has run)
python node.py --port 5001 --config ../web/config.json         # node 1 with explorer at http://127.0.0.1:5001
python check.py --node http://127.0.0.1:5001 --wait 60         # waits for sync and checks every case
python node.py --port 5002 --config ../web/config.json --no-follow   # optional second node for consensus
curl -X POST -d "nodes=127.0.0.1:5001" http://127.0.0.1:5002/nodes/register
curl http://127.0.0.1:5002/nodes/resolve                       # node 2 verifies and adopts node 1's chain
```

## Connecting an LLM

The resolver works with any OpenAI-compatible Chat Completions API: a server you run yourself (vLLM, llama.cpp server, Ollama, LM Studio) or a cloud provider. No server address or provider is built in. A CLI flag overrides the matching environment variable.

| Variable / flag | Meaning |
|---|---|
| `LLM_BASE_URL` / `--llm-base-url` | API root ending in `/v1`, for example `http://my-server:8080/v1`. If unset, the offline stub decides. |
| `LLM_MODEL` / `--llm-model` | Model name. If unset, the first ID from `GET {base}/models` is used. |
| `LLM_API_KEY` | Optional. Sent as a bearer token only when set. Never logged or written to transcripts or errors. |
| `LLM_TIMEOUT_MS` | Request timeout in milliseconds; the default is 120000. |

```sh
LLM_BASE_URL=http://my-server:8080/v1 LLM_MODEL=my-model node resolver/resolve.mjs --case 6
LLM_BASE_URL=http://my-server:8080/v1 LLM_MODEL=my-model npm run resolver-endpoint
```

- **Request:** `POST {base}/chat/completions` with `{model, messages, temperature: 0}` and nothing specific to one provider. The LLM host is added to the harness's network allowlist next to the evidence API and the local chain.
- **Reply:** the first JSON object in the reply is used (code fences and leading text are tolerated). It must be exactly `{answer, confidence, rationale, citations}`, and every citation must name a collected evidence item.
- **Model ID:** recorded on the chain and in `resolver/out/case-<id>.json` as `<model>@<host>`, never with keys or credentials.
- **Offline fallback:** if `LLM_BASE_URL` is unset, `--offline` is given, the call fails, or the reply fails validation, the fixed stub `offline-stub-v1` decides and the reason is recorded. The stub reads news headlines first on purpose, a known weakness that case 4 exposes. The demo and all tests use the stub, so results are repeatable.

## Resolver CLI

```sh
node resolver/resolve.mjs --case <id> [--spec <file>] [--offline] [--rpc <url>] [--dry-run] [--config <file>] \
                          [--llm-base-url <url ending in /v1>] [--llm-model <name>]
```

```sh
# Three alternatives: once one of them posts a proposal, case 6 leaves the Proposal phase
# and the others stop with a message.
node resolver/resolve.mjs --case 6 --offline             # fixed offline-stub-v1
node resolver/resolve.mjs --case 6                       # LLM if configured, otherwise the stub
node resolver/resolve.mjs --case 6 --offline --dry-run   # decide and print JSON, no transaction (only in the Proposal phase, or when the chain cannot be reached)
```

The CLI:

1. reads the question, the rules and the phase from the chain (address from `web/config.json`, or `--config`), and stops unless the case is in the **Proposal** phase, so the LLM never runs before the cutoff or after a proposal;
2. runs the evidence plan in `resolver/specs/case-<id>.json`, or the file given with `--spec`, and stops if the plan was written for a different question or different rules than the case on the chain (the offline stub decides by the plan's own rule, so a mismatched plan could answer the wrong question);
3. uses the evidence API on 127.0.0.1:8600 if one is running there (`npm run evidence-api`), otherwise starts its own on a free local port;
4. writes the transcript to `resolver/out/case-<id>.json`;
5. unless `--dry-run` is given, signs the proposal with the resolver key (account 2), checks the signature and the contract's `proposalDigest` locally, sends `proposeLLM`, and adds the `signer` and `signature` to the transcript;
6. if `web/config.json` has a `ledger` URL, posts the saved transcript to the ledger node's `/documents/new` endpoint (warning only if the node is down, never failing the proposal);
7. prints one JSON object, including the transaction (with the signer and the signature).

The signed message uses the EIP-712 format: the domain is `EventOracle`, version `1`, the chain ID and the oracle address, and the fields are `LLMProposal(uint256 caseId,uint8 answer,uint8 confidence,bytes32 evidenceDigest,bytes32 attestation,bytes32 modelIdHash,bytes32 reportURIHash)`. Because the contract checks the signature, any wallet may deliver a signed proposal.

## Testing

| Suite | Command | Result | Coverage |
|---|---|---|---|
| Foundry | `forge test --offline` | 84 tests (EventOracle 55, PredictionMarket 16, JurorRegistry 11, WhaleScenario 2) | Registration only by the verifier and only after the market is set, unique identities, no resolver, verifier or trader as juror, no trading or disputing by jurors, the resolver or the verifier, no proposal (and a full refund) when fewer than 10 jurors exist, trading closed at the cutoff, signed proposals (relayed by anyone, wrong signer, changed fields, an altered copy of a valid signature), the confidence rule, escalation, the dispute bond (claimed once when the dispute wins, even by a disputer that tries to claim twice, and forfeited to the juror fund when it fails), the jury draw from a future block (not before that block, still possible 256 blocks later, booked again after that with the same deadline, settled with no votes after the draw deadline, the same whoever calls it, 10 different jurors), every two panel outcome including unanimous Unresolved, the burden of proof rule, payouts in proportion to what each winner paid, refunds, and two whale scenarios from start to finish including the cancel for refund attack. |
| Node | `npm run test:resolver` | 56 tests | Stub decisions, repeatable attestations, the network allowlist (other hosts and redirects refused, the LLM host contacted only when configured), refusing an evidence plan written for a different question, the MCP permission sandbox, MCP tool requests and replies, escalation below 70, the signed proposal (recovers to the resolver, matches the digest formula written in the contract, fails when any field is changed; the demo also checks the resolver's digest against the deployed contract's `proposalDigest` before every proposal), archiving transcripts to the jury ledger (local-only, warn on failure), and the LLM client against a fake OpenAI-compatible server (optional key, picking the model name automatically, reading the reply, never logging the key, rejecting badly formed addresses). |
| Python (ledger) | `cd ledger && python -m unittest -v` | 21 tests | Mirroring a full disputed case against an in-memory Ethereum RPC, rejecting forged event args, wrong contract addresses, wrong log indices, wrong block hashes, failed transactions, skipped events (gaps), duplicates, out of order records and mismatched call data, ignoring unknown logs in the gap check, independent draw, sealed vote, result (all reasons), bond and payout agreement and mismatch flags, transcript canonical JSON and dispute evidence validation (accepted, tampered and waiting before event), proof of work, tamper detection, deployment-bound genesis, RSA signatures, consensus adopting a longer valid chain and rejecting a longer chain with a forged record or one that drops mirrored events or archived documents, node HTTP routes, CORS, the `check.py` CLI, a transcript whose signer differs from the event, refused odd input, and an unreachable Ethereum node reported as pending rather than as a mismatch. |
| Browser (Playwright) | `npm run test:browser` | prints `PASS: ...` | The comparison table, seeded cases 1 to 5 (signature, bonds, panels, market, jury ledger checks and archived documents), and the live case 6 flow: buy, cutoff, signed LLM proposal, dispute with bond and evidence upload, Draw jury, 8 commits, reload, 8 reveals, finalize, jury ledger result and archived evidence check, bond forfeited, claim, then the **New case** form. |

To run the browser test, keep Anvil (Terminal 1), the jury ledger node (Terminal 2) and the web server (Terminal 4) running on a **fresh** `node demo.mjs`, and stop Terminal 5 if it is running (the test starts its own offline endpoint on 127.0.0.1:8601):

```sh
npm run test:browser
```

It prints:

```
PASS: comparison table; seeded cases 1 to 5 (LLM card and signature, dispute or escalation, bonds, juror panels, market, jury ledger); live case 6: buy, cutoff, signed LLM proposal via the resolver endpoint, dispute with bond, draw jury, 8 commits, reload, 8 reveals, finalize, jury ledger result and archived evidence, bond forfeited, claim; New case form.
```

The browser test completes case 6 and registers case 7, so restart Anvil and rerun `node demo.mjs` before the live demo or another browser test run. To use an already installed Chromium, set `ORACLE_BROWSER_EXECUTABLE` to its path.

## Project layout

```
src/                  Solidity contracts
  JurorRegistry.sol     juror registry run by the identity verifier (identity commitments, no traders or role wallets)
  EventOracle.sol       cases, phases, signed proposeLLM, escalation, dispute bond, jury draw, commit and reveal, finalize
  PredictionMarket.sol  Yes/No market (winners share the pool), trading until the cutoff, juror trading ban, payouts and refunds
test/                 Foundry tests (*.t.sol) and the Playwright browser test (browser.mjs)
resolver/             Layer 1: the LLM resolver
  harness.mjs           evidence collection, LLM client, offline stub, attestation, signing and submission
  mcp-server.mjs        MCP evidence tools, run under Node's permission model
  evidence-api.mjs      HTTP evidence API that only reads the fixtures
  fixture-store.mjs     fixture reader shared by the API and the MCP server
  resolve.mjs           command line resolver
  endpoint.mjs          local endpoint behind the Request LLM proposal button
  fixtures/             fictional weather, sports and news records
  specs/                evidence plans for cases 1 to 6
  test/                 Node tests
web/                  browser app (index.html, app.js, styles.css), counter evidence files, included ethers library
ledger/               linked Python blockchain (node.py, ledger.py, eth.py, wallet.py, check.py, templates/, test_ledger.py)
demo.mjs              deploys the contracts, plays cases 1 to 5, checks the results, opens case 6, syncs with the jury ledger
report/               the report (Final-Project-Report.pdf)
presentation/         the presentation slides (Presentation-Slides.pdf)
```

Generated files (`out/`, `cache/`, `web/config.json`, `resolver/out/`, `ledger/data/`) are ignored by git.

## Roles and accounts

`node demo.mjs` assigns the 20 Anvil accounts as follows. Deployment order: JurorRegistry(registrar, resolver), EventOracle(registry, resolver), PredictionMarket(oracle, registry), then `registry.setMarket(market)`.

| Account | Role |
|---|---|
| 0 | Organizer (deployer, creates cases) |
| 1 | Identity verifier (registrar) |
| 2 | LLM resolver (its key signs every proposal) |
| 3 | Disputer (honest challenger) |
| 4 | Whale trader (large position, disputes for profit) |
| 5, 6 | Trader 1, Trader 2 |
| 7 to 19 | 13 verified jurors, shown as `Juror` + the first 6 characters of their identity commitment |

A juror's identity commitment on the chain is `keccak256(abi.encode(keccak256(normalizedGovernmentId), registrarPepper))`. The pepper is a secret held by the verifier; the demo uses a fixed, public pepper and fictional IDs. It shows that registering the same person with a second wallet is rejected, and that the resolver and the verifier cannot register as jurors.

## Limitations

- **Random draw:** the jury is drawn at random using a future block's random value. The producer of that block could still nudge the value. Also, once that block exists anyone can work out the coming jury before clicking **Draw jury**. If nobody draws the jury within 256 blocks, the draw is booked again, so a party could wait in the hope of a better jury. Honest parties (the web app, the other side, the organizer) should click **Draw jury** promptly. A production system would use a fair random number service, which removes both problems (future work).
- **Trusted identity verifier:** the registrar is a single trusted verifier; juror uniqueness relies on its checks and its secret pepper. The jury is drawn only from the jurors registered when the case was disputed or escalated, so jurors registered later (including the disputer) cannot be drawn for that case.
- **Juror fund:** forfeited bonds are recorded in `jurorFund` and stay locked in the contract. No function pays them out; paying jurors from the fund is future work.
- **Juror bribery remains possible:** a failed dispute leaves the LLM answer in place, so silencing a few jurors no longer cancels a market. But the 10 drawn jurors are public once drawn, so bribing or pressuring 8 of them (4 per panel) to certify a false answer is still possible in principle. Private voting tools could address this (future work).
- **Scripted evaluation:** the five evaluation cases, their evidence and the juror votes are scripted; the UMA style row is a simulation, not UMA's contracts; the stub does not measure any real model's accuracy.
- **Sandbox scope:** only the MCP evidence server runs under Node's permission model. The rest of the resolver runs as a normal Node program; the harness enforces a network allowlist (the evidence API, the local chain and the configured LLM host). It is not a container. The attestation proves what was hashed, not that the model reasoned correctly; making the LLM's answer repeatable and checkable is future work.
- **Local chain only:** the app uses unlocked Anvil accounts and has no wallet integration.
- **Pseudonymous, not invisible:** jurors are known on the chain by wallet address, and a revealed vote is public, so anyone can see how a wallet voted. Only the identity verifier can link a wallet to a person. Jurors are excluded by wallet: the contract cannot see bets a juror places from another wallet or on another platform.
- **Transcripts:** the LLM transcript is a local file named by case number, so another run for the same case number overwrites it. The browser shows the transcript's summary and checks the signature, and links to the archived copy verified by the jury ledger, but does not recompute the evidence fingerprint itself. A production system would store transcripts under names derived from their fingerprint.
- **Jury ledger:** trusts the Ethereum JSON-RPC node it reads from, does not handle Ethereum chain reorganisations, and binds one chain to one deployment instance. Two nodes that each archived a different document refuse each other's chain until one of them receives the other's document.
- **Short phase windows:** a case window shorter than about two blocks leaves no time to draw a jury, so a dispute then keeps the LLM answer. The demo uses long windows.
- **One dispute per case:** only the first dispute is accepted, so the first disputer's evidence is the only evidence recorded for the case.
- **Shared allowlist:** the resolver uses one network allowlist for both the evidence steps and the LLM call, so either part may reach any approved host.
- **Ledger storage:** a node keeps its chain in memory. After a restart it mirrors the contract events again from Ethereum, but a node with no peer loses the archived transcripts and evidence files, which have to be posted again. A vote sent through another contract leaves no sealed vote or salt in the transaction data, so the ledger reports that vote check as not checked.
- **Archived transcripts:** the jury ledger keeps the first transcript archived for a case and refuses later copies. Fields outside the hashed core, such as the report URI, are stored as sent.
- **Other known limits of this prototype:** if nobody clicks **Draw jury** within one phase window, the case settles with no votes (a disputed case keeps the LLM answer and the bond is lost; an escalated case ends Unresolved); a winner whose address refuses ETH cannot be paid to a different address; the registry trusts that it was linked to the right market at deployment; and a signed proposal from an old local chain could match a new one after the chain is reset, because the signature covers the case number but not the question text.

## Division of work

- **Bruce Chen Wang** wrote the code for the contracts, the resolver harness and MCP server, the web app, the Python jury ledger (`ledger/`), the demo script and the tests.
- **Huiqing Zhang** carried out the research on Polymarket, UMA, identity and LLM resolvers, wrote the report and prepared the presentation. He also reviewed the code and hardened the ledger node and the web app.

## Repository history

This public repository is the release copy of the project. The work was done in two earlier private repositories, a development repository and a staging repository, with commits from 4 December 2026. On 5 December 2026 the code was brought over from them into this repository in a few large commits, one per part of the system, which is why most commits here carry that date. Later changes were made here directly, through commits, branches and pull requests.

## License note

`web/vendor/ethers.min.js` is ethers 6.15.0, included unchanged with its license in `web/vendor/LICENSE.md`.
