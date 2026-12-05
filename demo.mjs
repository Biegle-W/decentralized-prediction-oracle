// Demo and evaluation for the two layer oracle (see the report, Section XI).
//
// Needs `forge build` (artifacts in out/) and a fresh `anvil --accounts 20`. It:
//   1. deploys JurorRegistry -> EventOracle -> PredictionMarket and links the market;
//   2. registers 13 identity verified jurors (accounts 7-19) by identity commitment, and
//      shows that the same person cannot register a second wallet and that the resolver
//      and the identity verifier cannot become jurors;
//   3. runs cases 1-5: trades before the cutoff, the LLM layer after it (resolver library,
//      offline-stub-v1, signed proposal), the dispute with its bond or the escalation, the
//      jury draw in a later block, the jurors' commit and reveal votes, finalize, bond
//      settlement and market claims;
//   4. computes and asserts the three comparison rows (LLM only, UMA style token vote,
//      two layers) and the market payouts;
//   5. creates case 6 for the live demo (before its cutoff, market open) and writes
//      web/config.json;
//   6. unless --no-ledger is given, waits for the jury ledger node to adopt the new
//      deployment, archives the transcripts and dispute evidence files, and checks that
//      the ledger mirrors and agrees with cases 1-5.
import { randomBytes } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { parseArgs } from 'node:util';
import {
  AbiCoder, ContractFactory, JsonRpcProvider, formatEther, getAddress, keccak256, parseEther, sha256, toUtf8Bytes,
} from './web/vendor/ethers.min.js';
import { startEvidenceApi } from './resolver/evidence-api.mjs';
import { openMcpClient, resolveCase, submit } from './resolver/harness.mjs';

const { values: cliArgs } = parseArgs({
  options: { 'no-ledger': { type: 'boolean', default: false } },
});
const NO_LEDGER = cliArgs['no-ledger'];

const RPC = 'http://127.0.0.1:8545';
const LEDGER_URL = 'http://127.0.0.1:5001';
const LEDGER_TIMEOUT_MS = 60_000;
const WINDOW = 3600; // seconds per phase for the seeded cases
const CUTOFF_DELAY = 600; // seeded cases: trading is open for 10 minutes of chain time
const OPEN_CUTOFF_DELAY = 3600; // case 6: trading is open for an hour of chain time
const OPEN_WINDOW = 86_400; // case 6: a day per phase, so the live demo is never rushed
const RESOLVER_ENDPOINT = 'http://127.0.0.1:8601';

const ANSWER = ['Unresolved', 'Yes', 'No']; // EventOracle.Answer
const REASON = ['Pending', 'NoProposal', 'LLMUnchallenged', 'PanelAgreement', 'InsufficientReveals', 'NoPanelAgreement'];
const BOND_STATUS = ['None', 'Pending', 'Refundable', 'Claimed', 'Forfeited'];
const PHASE = ['BeforeCutoff', 'Proposal', 'Challenge', 'Commit', 'Reveal', 'Ready', 'Finalized'];
const Y = 1;
const N = 2;

// Account roles. Accounts 7-19 are jurors and are labeled by pseudonym once registered.
const ROLE_NAMES = ['Organizer', 'Identity verifier', 'LLM resolver', 'Disputer', 'Whale trader', 'Trader 1', 'Trader 2'];
const ORGANIZER = 0;
const REGISTRAR = 1;
const RESOLVER = 2;
const DISPUTER = 3;
const WHALE = 4;
const TRADER_1 = 5;
const TRADER_2 = 6;
const FIRST_JUROR = 7;

// Evaluation scenario (cases 1-5). `llm` is what the stub must produce on the fixtures; `votes` are the
// scripted per panel ballots, mapped onto whichever jurors the contract draws. `bond` is the expected
// bond status at finalize: a dispute that wins can claim its bond back, a dispute that fails loses it.
const SCENARIOS = [
  {
    id: 1, truth: 'Yes', evidence: '/evidence/rainfall.txt', llm: ['YES', 95],
    trades: [[TRADER_1, Y, '2'], [TRADER_2, N, '1']],
    expect: { outcome: 'Yes', reason: 'LLMUnchallenged' },
  },
  {
    id: 2, truth: 'Yes', evidence: '/evidence/sports.txt', llm: ['YES', 97],
    trades: [[WHALE, N, '60'], [TRADER_1, Y, '10'], [TRADER_2, Y, '5']],
    dispute: { by: WHALE, source: '/evidence/whale-dispute.txt', bond: 'Forfeited' },
    votes: [[Y, Y, Y, Y, Y], [Y, Y, Y, Y, N]],
    expect: { outcome: 'Yes', reason: 'PanelAgreement' },
  },
  {
    id: 3, truth: 'No', evidence: '/evidence/ceasefire.txt', llm: ['YES', 58],
    trades: [[TRADER_1, Y, '1'], [TRADER_2, N, '2']],
    votes: [[N, N, N, N, Y], [N, N, N, N, N]],
    expect: { outcome: 'No', reason: 'PanelAgreement' },
  },
  {
    id: 4, truth: 'No', evidence: '/evidence/levy.txt', llm: ['YES', 88],
    trades: [[TRADER_1, Y, '3'], [TRADER_2, N, '1']],
    dispute: { by: DISPUTER, source: '/evidence/levy.txt', bond: 'Refundable' },
    votes: [[N, N, N, N, Y], [N, N, N, N, Y]],
    expect: { outcome: 'No', reason: 'PanelAgreement' },
  },
  {
    // Contested evidence: the LLM leans Yes at only 60, so it escalates (no dispute). The
    // panels split, and with no LLM answer to fall back on the case is refunded.
    id: 5, truth: 'Yes', evidence: '/evidence/bridge.txt', llm: ['YES', 60],
    trades: [[TRADER_1, Y, '2'], [TRADER_2, N, '2']],
    votes: [[Y, Y, Y, Y, N], [Y, Y, N, N, N]],
    expect: { outcome: 'Unresolved', reason: 'NoPanelAgreement' },
  },
];
const OPEN_CASE = { id: 6, truth: 'Yes', evidence: '/evidence/rainfall.txt' };

// UMA style baseline (simulated here, not on the chain): disputed or escalated cases go to
// a token vote. UMA settles a vote only if one answer gets the votes of at least 65% of
// all staked UMA; otherwise the vote "rolls" to a later round, counted here as unresolved.
// The whale group (the whale trader plus stakers who follow it) controls 66% of all staked
// UMA and votes its market position whenever it has one (only case 2); otherwise it votes
// the truth like everyone else. So every case except case 2 is decided honestly.
const UMA_THRESHOLD = 65; // percent of all staked UMA that must vote for one answer
const UMA_RULE = 'an answer needs 65% of all staked UMA';
const WHALE_ASSUMPTION = 'whale group controls 66% of all staked UMA';
const UMA_STAKERS = [
  { name: 'Whale group (the whale trader and stakers who follow it)', share: 66, account: WHALE },
  { name: 'Other stakers', share: 34 },
];
// Expected comparison rows (correct / incorrect / unresolved), from the evaluation table (report, Table II).
const EXPECTED_ROWS = {
  llmOnly: [3, 2, 0],
  umaStyle: [4, 1, 0],
  twoLayer: [4, 0, 1],
};

// ---------------------------------------------------------------------------
// Chain helpers

const chain = new JsonRpcProvider(RPC, undefined, { cacheTimeout: -1, batchMaxCount: 1 });
const accounts = (await chain.send('eth_accounts', [])).map((account) => getAddress(account)); // checksummed
if (accounts.length < 20) throw new Error('Start Anvil with --accounts 20.');
const chainId = (await chain.getNetwork()).chainId;
const signers = await Promise.all(accounts.map((account) => chain.getSigner(account)));
const roleOf = (index) => ROLE_NAMES[index] ?? `Juror wallet ${index}`;

const mined = async (tx) => (await tx).wait();
const latest = async () => (await chain.getBlock('latest')).timestamp;
async function movePast(time) {
  await chain.send('evm_setNextBlockTimestamp', [Math.max(Number(time), (await latest()) + 1)]);
  await chain.send('evm_mine', []);
}
const fileDigest = async (publicPath) => sha256(await readFile(`web${publicPath}`));
const randomSalt = () => `0x${randomBytes(32).toString('hex')}`;

// Asserts that a call reverts with `reason` (staticCall: nothing is mined).
async function expectRevert(call, reason) {
  try {
    await call();
  } catch (error) {
    const text = [error.reason, error.shortMessage, error.message].filter(Boolean).join(' ');
    if (text.includes(reason)) return;
    throw new Error(`Expected revert "${reason}", got: ${text}`);
  }
  throw new Error(`Expected revert "${reason}", but the call succeeded`);
}

function check(condition, message) {
  if (!condition) throw new Error(`Demo assertion failed: ${message}`);
}

async function deploy(name, from, ...args) {
  const artifact = JSON.parse(await readFile(`out/${name}.sol/${name}.json`, 'utf8'));
  const contract = await new ContractFactory(artifact.abi, artifact.bytecode.object, signers[from]).deploy(...args);
  await contract.waitForDeployment();
  return { contract, address: await contract.getAddress(), abi: artifact.abi };
}

// ---------------------------------------------------------------------------
// 1. Deploy (registry, then oracle, then market)

const registry = await deploy('JurorRegistry', ORGANIZER, accounts[REGISTRAR], accounts[RESOLVER]);
const oracle = await deploy('EventOracle', ORGANIZER, registry.address, accounts[RESOLVER]);
const market = await deploy('PredictionMarket', ORGANIZER, oracle.address, registry.address);
await mined(registry.contract.connect(signers[REGISTRAR]).setMarket(market.address));
const oracleRef = { address: oracle.address, abi: oracle.abi };
const DISPUTE_BOND = await oracle.contract.DISPUTE_BOND();
const as = (deployment, index) => deployment.contract.connect(signers[index]);

// ---------------------------------------------------------------------------
// 2. Register 13 jurors (the identity verifier's job):
//    identityCommitment = keccak256(abi.encode(keccak256(normalizedGovernmentId), registrarPepper)).
// In production the pepper is a secret only the verifier holds; this fixed demo pepper is
// public on purpose. Neither the fictional IDs nor the pepper go on-chain or into config.

const DEMO_REGISTRAR_PEPPER = keccak256(toUtf8Bytes('MITS6900G demo registrar pepper (public, demo only)'));
const normalizeId = (governmentId) => governmentId.toUpperCase().replace(/[^A-Z0-9]/g, '');
const identityCommitmentOf = (governmentId) => keccak256(AbiCoder.defaultAbiCoder().encode(
  ['bytes32', 'bytes32'], [keccak256(toUtf8Bytes(normalizeId(governmentId))), DEMO_REGISTRAR_PEPPER],
));
const fictionalIdOf = (index) => `FX-${4100 + index}-DEMO`;

const jurors = [];
for (let index = FIRST_JUROR; index < 20; index++) {
  const identityCommitment = identityCommitmentOf(fictionalIdOf(index));
  await mined(as(registry, REGISTRAR).register(accounts[index], identityCommitment));
  jurors.push({ index, address: accounts[index], identityCommitment, pseudonym: `Juror ${identityCommitment.slice(2, 8)}` });
}
const jurorByAddress = new Map(jurors.map((juror) => [juror.address.toLowerCase(), juror])); // keyed lower-case
check(Number(await registry.contract.jurorCount()) === 13, '13 jurors registered');
// Sybil resistance: the first juror's ID, typed differently, normalizes to the same
// commitment, so registering it again with another wallet is rejected.
const retyped = fictionalIdOf(FIRST_JUROR).toLowerCase().replace(/-/g, ' ');
check(identityCommitmentOf(retyped) === jurors[0].identityCommitment, 'normalized IDs give the same commitment');
await expectRevert(() => as(registry, REGISTRAR).register.staticCall(accounts[DISPUTER], identityCommitmentOf(retyped)), 'Identity already registered');
// The resolver and the identity verifier can never be jurors.
for (const index of [RESOLVER, REGISTRAR]) {
  await expectRevert(() => as(registry, REGISTRAR).register.staticCall(accounts[index], identityCommitmentOf(`FX-ROLE-${index}`)), 'Role cannot be juror');
}
console.log(`Registered 13 jurors; re-registering "${retyped}" with another wallet was rejected: Identity already registered.`);
console.log('Registering the LLM resolver or the identity verifier as a juror was rejected: Role cannot be juror.');

// ---------------------------------------------------------------------------
// 3. Cases 1-5

const evidenceApi = await startEvidenceApi({ port: 0 });
const mcp = await openMcpClient();
const planOf = async (id) => JSON.parse(await readFile(`resolver/specs/case-${id}.json`, 'utf8'));
const results = [];

// Creates a case whose observation cutoff is `cutoffDelay` seconds after the current chain time.
// Trading is open until the cutoff; the LLM resolver may propose only after it.
async function createCase(plan, window, cutoffDelay) {
  const cutoff = (await latest()) + cutoffDelay;
  const receipt = await mined(as(oracle, ORGANIZER).createCase(plan.question, plan.rules, cutoff, window));
  const event = receipt.logs.map((log) => oracle.contract.interface.parseLog(log)).find((log) => log?.name === 'CaseCreated');
  return Number(event.args.id);
}

async function runScenario(scenario) {
  const plan = await planOf(scenario.id);
  const id = await createCase(plan, WINDOW, CUTOFF_DELAY);
  check(id === scenario.id, `case ${scenario.id} has id ${id}`);

  // Traders buy while the market is open (before the cutoff).
  for (const [index, side, amount] of scenario.trades) {
    await mined(as(market, index).buy(id, side, { value: parseEther(amount) }));
  }
  if (id === 2) {
    // Neither side of the separation can be crossed: the whale (a trader) cannot become
    // a juror, a juror cannot trade, and neither can the LLM resolver wallet.
    await expectRevert(() => as(registry, REGISTRAR).register.staticCall(accounts[WHALE], identityCommitmentOf('FX-WHALE-DEMO')), 'Trader cannot be juror');
    await expectRevert(() => as(market, FIRST_JUROR).buy.staticCall(id, N, { value: 1n }), 'Jurors cannot trade');
    await expectRevert(() => as(market, RESOLVER).buy.staticCall(id, N, { value: 1n }), 'Resolver cannot trade');
  }

  // Trading closes at the cutoff; the LLM resolver may propose only after it.
  await movePast((await oracle.contract.getCase(id)).cutoff);
  await expectRevert(() => as(market, TRADER_1).buy.staticCall(id, Y, { value: 1n }), 'Market closed');

  // Layer 1: the resolver collects evidence (API + MCP), decides with offline-stub-v1,
  // attests, saves the transcript, signs the answer with the resolver key and sends proposeLLM.
  const llm = await resolveCase(
    { caseId: id, question: plan.question, rules: plan.rules, evidence: plan.evidence, stub: plan.stub },
    { offline: true, mcp, evidenceApiUrl: evidenceApi.url, rpcUrl: RPC },
  );
  check(llm.decision.answer === scenario.llm[0] && llm.decision.confidence === scenario.llm[1],
    `case ${id} LLM answer ${llm.decision.answer} ${llm.decision.confidence}, expected ${scenario.llm.join(' ')}`);
  const proposalTx = await submit(llm, { oracle: oracleRef, rpcUrl: RPC });
  check(proposalTx.signer === accounts[RESOLVER] && (await oracle.contract.getCase(id)).llm.signer === accounts[RESOLVER],
    `case ${id} proposal is signed by the resolver`);

  let dispute = null;
  if (scenario.dispute) {
    const { by, source } = scenario.dispute;
    const hash = await fileDigest(source);
    if (id === 4) {
      // A registered juror cannot dispute, and a dispute must pay exactly the bond.
      await expectRevert(() => as(oracle, FIRST_JUROR).dispute.staticCall(id, source, hash, { value: DISPUTE_BOND }), 'Jurors cannot dispute');
      await expectRevert(() => as(oracle, by).dispute.staticCall(id, source, hash), 'Bond required');
    }
    const receipt = await mined(as(oracle, by).dispute(id, source, hash, { value: DISPUTE_BOND }));
    dispute = { by: roleOf(by), address: accounts[by], source, hash, tx: receipt.hash, bond: formatEther(DISPUTE_BOND) };
  }
  const escalated = llm.proposal.escalated;
  check(escalated === (id === 3 || id === 5), `case ${id} escalation`);
  check(Boolean(dispute || escalated) === Boolean(scenario.votes), `case ${id} goes to jurors iff disputed or escalated`);

  // Layer 2: the jury is drawn from the hash of the block after the dispute or escalation,
  // so nobody knew the jurors when it was sent. Anvil mines only on demand, so mine that
  // block, then anyone (here the organizer) calls drawJury. The drawn jurors then vote
  // in two steps: commit a hidden vote, then reveal it.
  const panels = [[], []];
  if (scenario.votes) {
    check(Number(await oracle.contract.phase(id)) === PHASE.indexOf('Commit'), `case ${id} is in Commit`);
    const pending = await oracle.contract.getCase(id);
    check(!pending.juryDrawn && Number(pending.drawBlock) === (await chain.getBlockNumber()) + 1, `case ${id} books the next block`);
    if (id === 2) {
      await expectRevert(() => as(oracle, FIRST_JUROR).commitVote.staticCall(id, keccak256(toUtf8Bytes('early'))), 'Jury not drawn');
    }
    await chain.send('evm_mine', []);
    await mined(as(oracle, ORGANIZER).drawJury(id));
    check((await oracle.contract.getCase(id)).juryDrawn, `case ${id} jury drawn`);
    const drawn = [...(await oracle.contract.jurorsOf(id))];
    check(new Set(drawn.map((a) => a.toLowerCase())).size === 10 && drawn.every((a) => jurorByAddress.has(a.toLowerCase())),
      `case ${id} drew 10 distinct registered jurors`);
    if (dispute?.by === roleOf(WHALE)) {
      // The whale disputed, but it is not a juror and cannot vote.
      await expectRevert(() => as(oracle, WHALE).commitVote.staticCall(id, keccak256(toUtf8Bytes('forged'))), 'Invalid commitment');
    }
    const ballots = [];
    for (const [k, address] of drawn.entries()) {
      const panel = k < 5 ? 1 : 2;
      check(Number(await oracle.contract.panelOf(id, address)) === panel, `juror ${address} in panel ${panel}`);
      const answer = scenario.votes[panel - 1][k % 5];
      const salt = randomSalt();
      const index = jurorByAddress.get(address.toLowerCase()).index;
      await mined(as(oracle, index).commitVote(id, await oracle.contract.computeCommitment(id, address, answer, salt)));
      ballots.push({ index, address, panel, answer, salt });
    }
    await movePast((await oracle.contract.getCase(id)).commitEnd);
    for (const ballot of ballots) {
      await mined(as(oracle, ballot.index).revealVote(id, ballot.answer, ballot.salt));
      const juror = jurorByAddress.get(ballot.address.toLowerCase());
      panels[ballot.panel - 1].push({ address: ballot.address, pseudonym: juror.pseudonym, vote: ANSWER[ballot.answer] });
    }
    await movePast((await oracle.contract.getCase(id)).revealEnd);
  } else {
    await movePast((await oracle.contract.getCase(id)).challengeEnd);
  }

  const finalization = await mined(as(oracle, ORGANIZER).finalize(id));
  let onChain = await oracle.contract.getCase(id);
  const outcome = ANSWER[Number(onChain.outcome)];
  const reason = REASON[Number(onChain.reason)];
  check(outcome === scenario.expect.outcome && reason === scenario.expect.reason,
    `case ${id} finalized ${outcome} (${reason}), expected ${scenario.expect.outcome} (${scenario.expect.reason})`);
  const tallies = [];
  for (const panel of [1, 2]) {
    const [yes, no, abstain] = await oracle.contract.tally(id, panel);
    tallies.push({ yes: Number(yes), no: Number(no), abstain: Number(abstain) });
    const scripted = scenario.votes?.[panel - 1] ?? [];
    check(tallies[panel - 1].yes === scripted.filter((v) => v === Y).length
      && tallies[panel - 1].no === scripted.filter((v) => v === N).length && tallies[panel - 1].abstain === 0,
    `case ${id} panel ${panel} tally matches the scripted votes`);
  }

  // Bond settlement: a dispute that won claims its bond back once; a dispute that failed
  // lost its bond to the juror fund and has nothing to claim.
  if (dispute) {
    const status = BOND_STATUS[Number(onChain.bondStatus)];
    check(status === scenario.dispute.bond, `case ${id} bond is ${status}, expected ${scenario.dispute.bond}`);
    const disputer = scenario.dispute.by;
    if (status === 'Refundable') {
      const receipt = await mined(as(oracle, disputer).claimBond(id));
      const claimed = receipt.logs.map((log) => oracle.contract.interface.parseLog(log)).find((log) => log?.name === 'BondClaimed');
      check(claimed.args.amount === DISPUTE_BOND, `case ${id} bond refund`);
      dispute.bondClaimTx = receipt.hash;
      onChain = await oracle.contract.getCase(id);
    }
    await expectRevert(() => as(oracle, disputer).claimBond.staticCall(id), 'Nothing to claim');
    dispute.bondStatus = BOND_STATUS[Number(onChain.bondStatus)];
  }

  // Market settlement: every trader claims; a trader with nothing to collect cannot.
  const [poolYes, poolNo] = await Promise.all([market.contract.pool(id, Y), market.contract.pool(id, N)]);
  const positions = scenario.trades.map(([index, side, amount]) => ({ role: roleOf(index), address: accounts[index], side: ANSWER[side], amount }));
  const payouts = [];
  for (const index of new Set(scenario.trades.map(([trader]) => trader))) {
    const [yes, no] = await market.contract.positionOf(id, accounts[index]);
    const total = poolYes + poolNo;
    const winning = outcome === 'Yes' ? poolYes : outcome === 'No' ? poolNo : 0n;
    const expected = winning === 0n ? yes + no : ((outcome === 'Yes' ? yes : no) * total) / winning;
    if (expected === 0n) {
      await expectRevert(() => as(market, index).claim.staticCall(id), 'Nothing to claim');
      payouts.push({ role: roleOf(index), address: accounts[index], amount: '0' });
      continue;
    }
    const receipt = await mined(as(market, index).claim(id));
    const claimed = receipt.logs.map((log) => market.contract.interface.parseLog(log)).find((log) => log?.name === 'Claimed');
    check(claimed.args.amount === expected, `case ${id} payout to ${roleOf(index)}`);
    payouts.push({ role: roleOf(index), address: accounts[index], amount: formatEther(expected) });
  }

  return {
    id,
    title: plan.title,
    truth: scenario.truth,
    evidence: scenario.evidence,
    llm: {
      modelId: llm.modelId,
      mode: llm.mode,
      answer: llm.decision.answer,
      confidence: llm.decision.confidence,
      proposed: llm.proposal.answer,
      escalated,
      rationale: llm.decision.rationale,
      citations: llm.decision.citations,
      evidenceDigest: llm.evidenceDigest,
      promptHash: llm.promptHash,
      transcriptHash: llm.transcriptHash,
      attestation: llm.attestation,
      reportURI: llm.reportURI,
      signer: proposalTx.signer,
      signature: proposalTx.signature,
      tx: proposalTx.txHash,
    },
    dispute,
    panels,
    tallies,
    outcome,
    reason,
    finalization: finalization.hash,
    market: { poolYes: formatEther(poolYes), poolNo: formatEther(poolNo), positions, payouts },
  };
}

try {
  for (const scenario of SCENARIOS) results.push(await runScenario(scenario));
} finally {
  await mcp.close();
  await evidenceApi.close();
}
check((await chain.getBalance(market.address)) === 0n, 'every case 1-5 stake was paid out or refunded');
// Only the whale's failed dispute (case 2) lost its bond; the honest disputer (case 4) got its bond back.
const jurorFund = await oracle.contract.jurorFund();
check(jurorFund === DISPUTE_BOND && (await chain.getBalance(oracle.address)) === jurorFund, 'the juror fund holds exactly the whale\'s bond');
check(results.find((r) => r.id === 2).dispute.bondStatus === 'Forfeited' && results.find((r) => r.id === 4).dispute.bondStatus === 'Claimed',
  'case 2 bond forfeited, case 4 bond claimed');
// Case 5 (escalated, panels split) is refunded in full: each trader gets back exactly its stake.
const case5 = results.find((r) => r.id === 5);
check(case5.llm.escalated && !case5.dispute && case5.outcome === 'Unresolved'
  && case5.market.payouts.every((p) => Number(p.amount) === case5.market.positions
    .filter((q) => q.address === p.address).reduce((sum, q) => sum + Number(q.amount), 0)),
'case 5 is escalated, Unresolved and refunded');

// ---------------------------------------------------------------------------
// 4. Comparison rows over the five cases

const answerLabel = (answer) => ({ YES: 'Yes', NO: 'No', UNRESOLVED: 'Unresolved' })[answer] ?? answer;

// The whale's market position on a case, from the recorded trades (claims have
// already zeroed the on-chain stakes). Null when it did not trade the case.
function positionSide(result, account) {
  const sides = new Set(result.market.positions.filter((p) => p.address === accounts[account]).map((p) => p.side));
  return sides.size === 1 ? [...sides][0] : null;
}

// An undisputed answer stands. Otherwise every staker votes, and an answer wins only if
// it gets at least 65% of all staked UMA; if none does, the vote rolls (unresolved here).
function umaStyleAnswer(result) {
  if (!result.dispute && !result.llm.escalated) return answerLabel(result.llm.proposed);
  const votes = { Yes: 0, No: 0 };
  for (const staker of UMA_STAKERS) {
    const position = staker.account === undefined ? null : positionSide(result, staker.account);
    votes[position ?? result.truth] += staker.share;
  }
  return Object.keys(votes).find((answer) => votes[answer] >= UMA_THRESHOLD) ?? 'Unresolved';
}

const rows = { llmOnly: [0, 0, 0], umaStyle: [0, 0, 0], twoLayer: [0, 0, 0] };
const score = (row, answer, truth) => { rows[row][answer === 'Unresolved' ? 2 : answer === truth ? 0 : 1]++; };
for (const result of results) {
  result.comparison = {
    llmOnly: answerLabel(result.llm.answer),
    umaStyle: umaStyleAnswer(result),
    twoLayer: result.outcome,
  };
  for (const [row, answer] of Object.entries(result.comparison)) score(row, answer, result.truth);
}
for (const [row, expected] of Object.entries(EXPECTED_ROWS)) {
  check(rows[row].join('/') === expected.join('/'), `${row} row is ${rows[row].join('/')}, expected ${expected.join('/')}`);
}

// ---------------------------------------------------------------------------
// 5. Case 6 stays before its cutoff (market open) for the live demo

const openPlan = await planOf(OPEN_CASE.id);
const openId = await createCase(openPlan, OPEN_WINDOW, OPEN_CUTOFF_DELAY);
check(openId === OPEN_CASE.id && Number(await oracle.contract.phase(openId)) === PHASE.indexOf('BeforeCutoff'), 'case 6 is open before its cutoff');

const comparisonRows = [
  ['llmOnly', 'LLM only (accept the LLM answer)'],
  ['umaStyle', `UMA style token vote (${WHALE_ASSUMPTION})`],
  ['twoLayer', 'Two layers: LLM and two juror panels (ours)'],
].map(([key, name]) => ({ key, name, correct: rows[key][0], incorrect: rows[key][1], unresolved: rows[key][2] }));

const config = {
  version: 1,
  rpc: RPC,
  chainId: Number(chainId),
  instance: randomBytes(16).toString('hex'), // namespaces saved ballots in the browser
  resolverEndpoint: RESOLVER_ENDPOINT,
  ledger: LEDGER_URL,
  contracts: {
    registry: { address: registry.address, abi: registry.abi },
    oracle: { address: oracle.address, abi: oracle.abi },
    market: { address: market.address, abi: market.abi },
  },
  roles: accounts.slice(0, 20).map((address, index) => ({
    index, address, role: jurorByAddress.get(address.toLowerCase())?.pseudonym ?? roleOf(index),
  })),
  jurors: jurors.map(({ address, pseudonym, identityCommitment }) => ({ address, pseudonym, identityCommitment })),
  cases: Object.fromEntries([
    ...results.map((result) => [result.id, result]),
    [openId, { id: openId, title: openPlan.title, truth: OPEN_CASE.truth, evidence: OPEN_CASE.evidence, open: true }],
  ]),
  comparison: {
    rows: comparisonRows,
    umaRule: UMA_RULE,
    whaleAssumption: WHALE_ASSUMPTION,
    umaStakers: UMA_STAKERS.map(({ name, share }) => ({ name, sharePercent: share })),
  },
  disputeBond: formatEther(DISPUTE_BOND),
  jurorFund: formatEther(jurorFund),
  openCase: openId,
};
await writeFile('web/config.json', `${JSON.stringify(config, null, 2)}\n`);

// ---------------------------------------------------------------------------
// Report

const voteText = (tally) => (tally ? `${tally.yes}:${tally.no}` : 'n/a');
console.log(`Contracts: registry ${registry.address}, oracle ${oracle.address}, market ${market.address}`);
console.table(results.map((r) => ({
  case: r.id,
  truth: r.truth,
  llm: `${answerLabel(r.llm.answer)} ${r.llm.confidence}${r.llm.escalated ? ' -> escalated' : ''}`,
  dispute: r.dispute ? `${r.dispute.by} (bond ${r.dispute.bondStatus.toLowerCase()})` : r.llm.escalated ? 'n/a (escalated)' : 'none',
  'jurors P1 / P2 (Yes:No)': r.tallies[0].yes + r.tallies[0].no ? `${voteText(r.tallies[0])} / ${voteText(r.tallies[1])}` : 'n/a',
  'two layers': `${r.outcome} (${r.reason})`,
  'UMA style': r.comparison.umaStyle,
})));
console.table(comparisonRows.map(({ name, correct, incorrect, unresolved }) => ({ rule: name, correct, incorrect, unresolved })));
console.table(results.flatMap((r) => r.market.payouts.map((p) => ({ case: r.id, trader: p.role, payoutEth: p.amount }))));
console.log(`Juror fund: ${formatEther(jurorFund)} ETH (the whale's forfeited bond).`);
console.log(`Case ${openId} is open before its cutoff (market open). Wrote web/config.json.`);
console.log('PASS: all case outcomes, juror tallies, bonds, juror fund, comparison rows and payouts match.');

// ---------------------------------------------------------------------------
// 6. Sync with the Python jury ledger and archive off-chain documents

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const LEDGER_DOWN_HINT = 'Start the jury ledger node first: python ledger/node.py --config web/config.json (or pass --no-ledger).';

async function ledgerFetch(path, init = {}) {
  try {
    return await fetch(`${LEDGER_URL}${path}`, { ...init, signal: AbortSignal.timeout(5000) });
  } catch (error) {
    throw new Error(`Jury ledger node at ${LEDGER_URL} is not reachable (${error.cause?.code ?? error.message}). ${LEDGER_DOWN_HINT}`);
  }
}

async function waitForLedgerInstance(instance, deadline) {
  while (true) {
    const response = await ledgerFetch('/status');
    if (response.ok) {
      const status = await response.json();
      if (status.instance === instance) return status;
    }
    if (Date.now() >= deadline) {
      throw new Error(`Jury ledger node did not adopt deployment instance ${instance} within ${LEDGER_TIMEOUT_MS / 1000} s.`);
    }
    await sleep(500);
  }
}

async function postLedgerDocument(payload, deadline) {
  while (true) {
    const response = await ledgerFetch('/documents/new', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (response.status === 201 || response.status === 202) return;
    if (response.status === 409) {
      if (Date.now() >= deadline) {
        throw new Error(`Jury ledger node kept returning 409 (instance mismatch) for case ${payload.case_id} ${payload.kind}.`);
      }
      await sleep(500);
      continue;
    }
    let detail = `HTTP ${response.status}`;
    try {
      const body = await response.json();
      if (body?.message) detail = `${detail}: ${body.message}`;
    } catch { /* keep status only */ }
    throw new Error(`Jury ledger rejected case ${payload.case_id} ${payload.kind} (${detail}).`);
  }
}

async function syncWithLedger() {
  const deadline = Date.now() + LEDGER_TIMEOUT_MS;
  await waitForLedgerInstance(config.instance, deadline);

  // Archive every seeded LLM transcript (cases 1 to 5) and dispute evidence file (cases 2 and 4).
  for (const result of results) {
    const transcript = await readFile(`resolver/out/case-${result.id}.json`, 'utf8');
    await postLedgerDocument({
      instance: config.instance,
      case_id: String(result.id),
      kind: 'llm_transcript',
      content: transcript,
    }, deadline);
    if (result.dispute) {
      const evidenceBase64 = (await readFile(`web${result.dispute.source}`)).toString('base64');
      await postLedgerDocument({
        instance: config.instance,
        case_id: String(result.id),
        kind: 'dispute_evidence',
        content: evidenceBase64,
      }, deadline);
    }
  }

  // Wait until the node has mirrored and mined all contract events and archived all documents.
  while (true) {
    const statusRes = await ledgerFetch('/status');
    const status = statusRes.ok ? await statusRes.json() : null;
    if (status?.instance === config.instance && status.synced && status.pending === 0 && status.waiting_documents === 0) {
      const casesRes = await ledgerFetch('/cases');
      if (casesRes.ok) {
        const casesPayload = await casesRes.json();
        const ledgerCases = casesPayload.cases ?? {};
        const allPresent = results.every((r) => {
          const entry = ledgerCases[String(r.id)];
          if (!entry) return false;
          if (!entry.documents?.llm_transcript) return false;
          if (r.dispute && !entry.documents?.dispute_evidence) return false;
          return true;
        });
        if (allPresent) {
          for (const r of results) {
            const entry = ledgerCases[String(r.id)];
            check(entry.agrees === true, `ledger case ${r.id} disagrees with contract: ${JSON.stringify(entry.checks)}`);
            for (const [name, info] of Object.entries(entry.checks ?? {})) {
              check(info.status !== 'mismatch' && info.status !== 'pending',
                `ledger case ${r.id} check ${name} is ${info.status}: ${info.reason}`);
            }
          }
          const eventCount = Number(casesPayload.jurors ?? 0)
            + Object.values(ledgerCases).reduce((sum, c) => sum + Number(c.steps ?? 0), 0);
          console.log(`PASS: the jury ledger mirrored ${eventCount} contract events; jury draws, sealed votes, results, bonds and payouts of cases 1 to 5 match the contract; transcripts and evidence archived.`);
          return;
        }
      }
    }
    if (Date.now() >= deadline) {
      throw new Error(`Jury ledger node did not finish syncing and archiving within ${LEDGER_TIMEOUT_MS / 1000} s.`);
    }
    await sleep(500);
  }
}

try {
  if (!NO_LEDGER) await syncWithLedger();
} finally {
  await chain.destroy();
}
