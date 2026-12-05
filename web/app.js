// Web app for the two layer oracle (see the report, Section X.D). It reads the chain for every
// case and uses web/config.json (written by demo.mjs) for addresses, ABIs, role names,
// juror pseudonyms and the seeded LLM transcripts.
import {
  AbiCoder, Contract, JsonRpcProvider, formatEther, getAddress, hexlify, keccak256, parseEther, sha256,
} from './vendor/ethers.min.js';

const byId = id => document.getElementById(id);
const ANSWERS = ['Unresolved', 'Yes', 'No'];
const PHASES = ['Before cutoff · market open', 'Proposal', 'Challenge', 'Commit', 'Reveal', 'Ready to finalize', 'Finalized'];
const REASONS = ['Pending', 'No LLM proposal', 'LLM answer unchallenged', 'Both panels agreed', 'Insufficient reveals', 'No panel agreement'];
const Phase = { BeforeCutoff: 0, Proposal: 1, Challenge: 2, Commit: 3, Reveal: 4, Ready: 5, Finalized: 6 };
const BondStatus = { None: 0, Pending: 1, Refundable: 2, Claimed: 3, Forfeited: 4 };
const BOND_TEXT = ['none', 'pending until finalize', 'refundable (the dispute won)', 'claimed (paid back to the disputer)', 'forfeited (the dispute failed; the bond went to the juror fund)'];
const CUTOFF_DELAY = 600; // a new case with no cutoff given: trading stays open for 10 minutes of chain time
const ZERO = '0x' + '0'.repeat(40);
const ORGANIZER = 0;

let config, chain, chainId, registry, oracle, market, accounts, resolverAddress, verifierAddress, disputeBond;
let current, busy = false;
let ledgerPollTimer = null;
let ledgerToken = 0;
let ledgerRenderedCase = null;
const roleByAddress = new Map();
const pseudonymByAddress = new Map();
const reports = new Map(); // case id -> LLM report fetched from the local resolver endpoint

const LEDGER_POLL_MS = 2000;
const LEDGER_POLL_LIMIT_MS = 20_000;
const LEDGER_SLOW_POLL_MS = 10_000; // after the first 20 s, poll less often while the page is visible
const LEDGER_CHECK_LABELS = [
  ['draw', 'Draw'],
  ['votes', 'Sealed votes'],
  ['result', 'Result'],
  ['bond', 'Bond'],
  ['payouts', 'Payouts'],
];
const LEDGER_DOC_LABELS = [
  ['llm_transcript', 'LLM transcript'],
  ['dispute_evidence', 'Dispute evidence'],
];

const notify = message => { byId('notice').textContent = message; };
const errorText = error => error.reason ?? error.shortMessage ?? error.message;
const same = (a, b) => a.toLowerCase() === b.toLowerCase();
const roleOf = address => roleByAddress.get(address.toLowerCase()) ?? 'Observer';
// Pseudonyms are 'Juror ' + the first 6 hex characters of the identity commitment,
// taken from config.json for the demo jurors and from the registry otherwise.
const jurorName = address => pseudonymByAddress.get(address.toLowerCase());
const eth = wei => formatEther(wei).replace(/\.0$/, '') + ' ETH';
const cliCommand = id => `node resolver/resolve.mjs --case ${id}` + (config.cases?.[id] ? '' : ' --spec <evidence-plan.json>');
const shortHash = value => {
  const text = String(value ?? '');
  return text.length > 18 ? `${text.slice(0, 10)}...${text.slice(-6)}` : text;
};

function bytesToBase64(bytes) {
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

function safeLedgerUrl(path = '/') {
  if (!config?.ledger) return null;
  try {
    const url = new URL(path, config.ledger);
    return ['http:', 'https:'].includes(url.protocol) ? url.href : null;
  } catch {
    return null;
  }
}

function el(tag, text, attributes = {}) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  Object.assign(node, attributes);
  return node;
}

function definitionList(rows) {
  const list = el('dl');
  for (const [term, value] of rows) {
    if (value === undefined || value === null || value === '') continue;
    list.append(el('dt', term));
    const dd = el('dd');
    dd.append(value instanceof Node ? value : document.createTextNode(String(value)));
    list.append(dd);
  }
  return list;
}

// Evidence links only point at this site's /evidence/ folder or at http(s) URLs.
function evidenceLink(source) {
  let url;
  try { url = new URL(source.startsWith('/evidence/') ? '.' + source : source, document.baseURI); } catch { /* plain label */ }
  if (url && ['http:', 'https:'].includes(url.protocol) && (/^https?:\/\//i.test(source) || source.startsWith('/evidence/'))) {
    return el('a', source, { href: url.href, target: '_blank', rel: 'noopener noreferrer' });
  }
  return document.createTextNode(source);
}

async function start() {
  const response = await fetch('./config.json', { cache: 'no-store' });
  if (!response.ok) throw new Error('Run node demo.mjs to generate config.json.');
  config = await response.json();
  if (config.version !== 1) throw new Error('config.json does not match this build. Restart Anvil and rerun node demo.mjs.');
  chain = new JsonRpcProvider(config.rpc, undefined, { cacheTimeout: -1, batchMaxCount: 1 });
  chainId = (await chain.getNetwork()).chainId;
  if (chainId !== 31337n) throw new Error('This interface requires local Anvil chain 31337.');
  const { registry: r, oracle: o, market: m } = config.contracts;
  registry = new Contract(r.address, r.abi, chain);
  oracle = new Contract(o.address, o.abi, chain);
  market = new Contract(m.address, m.abi, chain);
  resolverAddress = await oracle.resolver();
  verifierAddress = await registry.registrar();
  disputeBond = await oracle.DISPUTE_BOND();
  for (const { address, role } of config.roles) roleByAddress.set(address.toLowerCase(), role);
  for (const { address, pseudonym } of config.jurors) pseudonymByAddress.set(address.toLowerCase(), pseudonym);
  accounts = (await chain.send('eth_accounts', [])).map(account => getAddress(account));
  for (const wallet of accounts) byId('wallets').add(new Option(roleOf(wallet) + ' · ' + wallet.slice(0, 8), wallet));
  await syncCases();
  byId('cases').value = String(config.openCase ?? 1);
  renderComparison();
  // A new selection hides the old actions until the page has re-read the chain for it.
  const reselect = () => { current = null; byId('actions').hidden = true; return safeRefresh(); };
  byId('cases').addEventListener('change', reselect);
  byId('wallets').addEventListener('change', reselect);
  byId('refresh').addEventListener('click', safeRefresh);
  byId('toggle-create').addEventListener('click', () => {
    const form = byId('create');
    form.hidden = !form.hidden;
    byId('toggle-create').setAttribute('aria-expanded', String(!form.hidden));
    if (!form.hidden) byId('new-question').focus();
  });
  byId('create').addEventListener('submit', createCase);
  byId('actions').addEventListener('submit', submit);
  await refresh();
}

function renderComparison() {
  if (!config.comparison) return;
  for (const row of config.comparison.rows) {
    const tr = byId('metrics').insertRow();
    for (const value of [row.name, row.correct, row.incorrect, row.unresolved]) tr.insertCell().textContent = value;
  }
  const label = answer => ({ YES: 'Yes', NO: 'No', UNRESOLVED: 'Unresolved' })[answer] ?? answer;
  const mark = (answer, truth) => answer === 'Unresolved' ? ' (refund)' : answer === truth ? ' ✓' : ' ✗';
  for (const c of Object.values(config.cases).filter(c => !c.open)) {
    const jurors = c.dispute || c.llm.escalated
      ? c.tallies.map(t => `${t.yes}:${t.no}`).join(' / ')
      : 'n/a';
    const cells = [
      'Case ' + c.id + ' · ' + c.title, c.truth,
      `${label(c.llm.answer)}, ${c.llm.confidence}${c.llm.escalated ? ' → escalated' : ''}`,
      c.dispute ? `${c.dispute.by} (bond ${c.dispute.bondStatus.toLowerCase()})` : c.llm.escalated ? 'n/a (escalated)' : 'none',
      jurors,
      c.comparison.twoLayer + mark(c.comparison.twoLayer, c.truth),
      c.comparison.umaStyle + mark(c.comparison.umaStyle, c.truth),
    ];
    const tr = byId('case-rows').insertRow();
    for (const value of cells) tr.insertCell().textContent = value;
  }
  byId('comparison').hidden = false;
}

async function syncCases() {
  const select = byId('cases');
  const count = Number(await oracle.caseCount());
  for (let id = select.options.length + 1; id <= count; id++) select.add(new Option('Case ' + id, id));
}

async function safeRefresh() {
  try { await syncCases(); await refresh(); } catch (error) { notify(errorText(error)); }
}

// Re-reads the chain, then reports the confirmed transaction, so the page is current
// when "Confirmed" appears.
async function confirmed(hash) {
  try {
    await refresh();
    notify('Confirmed ' + hash);
  } catch (error) {
    notify('Confirmed ' + hash + ' (refresh failed: ' + errorText(error) + ')');
  }
}

async function createCase(event) {
  event.preventDefault();
  if (busy) return;
  busy = true;
  byId('create-submit').disabled = true;
  notify('Registering case…');
  try {
    const question = byId('new-question').value.trim();
    const rules = byId('new-rules').value.trim();
    if (!question || !rules) throw new Error('Enter a question and resolution rules.');
    const localCutoff = byId('new-cutoff').value;
    // Anvil mines only on demand: mine one block so "latest" is the current chain time.
    await chain.send('evm_mine', []);
    const chainNow = (await chain.getBlock('latest')).timestamp;
    let cutoff = chainNow + CUTOFF_DELAY;
    if (localCutoff) {
      // The chain clock can run ahead of the wall clock (the demo moves time forward), so the
      // picked time counts from now and is moved onto the chain clock by the same offset.
      const offset = Math.floor((new Date(localCutoff).getTime() - Date.now()) / 1000);
      if (!(offset > 0)) throw new Error('The cutoff must be in the future.');
      cutoff = chainNow + offset;
    }
    const signer = await chain.getSigner(byId('wallets').value);
    const tx = await oracle.connect(signer).createCase(question, rules, cutoff, Number(byId('new-window').value));
    const receipt = await tx.wait();
    const created = receipt.logs.map(log => oracle.interface.parseLog(log)).find(log => log?.name === 'CaseCreated');
    await syncCases();
    byId('cases').value = String(created.args.id);
    byId('create').hidden = true;
    byId('toggle-create').setAttribute('aria-expanded', 'false');
    await confirmed(receipt.hash);
  } catch (error) {
    notify(errorText(error));
  } finally {
    byId('create-submit').disabled = false;
    busy = false;
  }
}

// The LLM report for a proposal: the seeded transcript summary in config, or the one the
// local resolver endpoint saved. Only used when its attestation matches the chain.
async function llmReport(id, attestation) {
  const seeded = config.cases?.[id]?.llm;
  if (seeded?.attestation === attestation) return seeded;
  const cached = reports.get(id);
  if (cached?.attestation === attestation) return cached;
  if (!config.resolverEndpoint) return null;
  try {
    const response = await fetch(`${config.resolverEndpoint}/report/${id}`, { cache: 'no-store' });
    if (!response.ok) return null;
    const report = await response.json();
    const summary = { ...report.decision, attestation: report.attestation };
    reports.set(id, summary);
    return summary.attestation === attestation ? summary : null;
  } catch {
    return null; // endpoint not running
  }
}

async function refresh() {
  const id = Number(byId('cases').value);
  const wallet = byId('wallets').value;
  const [c, phaseValue, panel, first, second, commitment, hasRevealed, drawn, position, poolYes, poolNo, isJuror, drawBy, ethBlock] = await Promise.all([
    oracle.getCase(id), oracle.phase(id), oracle.panelOf(id, wallet), oracle.tally(id, 1), oracle.tally(id, 2),
    oracle.commitments(id, wallet), oracle.revealed(id, wallet), oracle.jurorsOf(id),
    market.positionOf(id, wallet), market.pool(id, 1), market.pool(id, 2), registry.isJuror(wallet),
    oracle.drawDeadline(id), chain.getBlockNumber(),
  ]);
  const [committedLogs, revealedLogs, claimedLogs, resolvedLogs] = await Promise.all([
    oracle.queryFilter(oracle.filters.VoteCommitted(id)), oracle.queryFilter(oracle.filters.VoteRevealed(id)),
    market.queryFilter(market.filters.Claimed(id, wallet)), oracle.queryFilter(oracle.filters.Resolved(id)),
  ]);
  const report = c.proposed ? await llmReport(id, c.llm.attestation) : null;
  // A juror registered after the demo is not in config.json: read its commitment.
  const unnamed = drawn.filter(address => address !== ZERO && !pseudonymByAddress.has(address.toLowerCase()));
  await Promise.all(unnamed.map(async address => {
    const identity = await registry.identityOf(address);
    pseudonymByAddress.set(address.toLowerCase(), 'Juror ' + identity.slice(2, 8));
  }));
  if (id !== Number(byId('cases').value) || wallet !== byId('wallets').value) return; // selection changed meanwhile
  const phase = Number(phaseValue);
  const seeded = config.cases?.[id];

  // A disputed or escalated case waits for its jury draw (the contract reports Commit meanwhile).
  // After the draw deadline the contract reports Ready and the case settles with no votes.
  const juryPending = (c.escalated || c.disputer !== ZERO) && !c.juryDrawn && phase === Phase.Commit;

  // Case header
  byId('phase').textContent = PHASES[phase] + (juryPending ? ' · jury draw pending' : '');
  byId('question').textContent = c.question;
  byId('rules').textContent = c.rules;
  const limit = juryPending ? drawBy : [c.cutoff, c.proposalEnd, c.challengeEnd, c.commitEnd, c.revealEnd][phase];
  byId('deadline').textContent = limit
    ? (juryPending ? 'Draw the jury before ' : 'Phase ends ') + new Date(Number(limit) * 1000).toLocaleString() + ' (chain time)'
    : '';
  byId('outcome').textContent = c.finalized
    ? 'Result: ' + ANSWERS[Number(c.outcome)] + ' · ' + reasonText(c)
    : !c.proposed
      ? (phase === Phase.BeforeCutoff ? 'Market open until the cutoff; the LLM proposal comes after it' : 'Awaiting the LLM proposal')
      : c.escalated ? 'LLM escalated the case to the juror panels'
        : 'LLM proposal: ' + ANSWERS[Number(c.llm.answer)] + (c.disputer === ZERO ? '' : ' · disputed');
  byId('case-evidence').replaceChildren();
  if (seeded?.evidence) {
    const item = el('li', 'Case evidence (fictional): ');
    item.append(evidenceLink(seeded.evidence));
    byId('case-evidence').append(item);
  }
  const finalization = seeded?.finalization ?? resolvedLogs.at(-1)?.transactionHash;
  byId('receipt').textContent = c.finalized && finalization ? 'Finalization transaction: ' + finalization : '';

  renderLLM(id, c, phase, report);
  renderDispute(c, phase);
  renderJury(c, juryPending, drawn, first, second, committedLogs, revealedLogs);

  // Market
  const [yes, no] = position;
  const total = poolYes + poolNo;
  let claimable = 0n;
  if (c.finalized) {
    const outcome = Number(c.outcome);
    const winning = outcome === 1 ? poolYes : outcome === 2 ? poolNo : 0n;
    claimable = winning === 0n ? yes + no : ((outcome === 1 ? yes : no) * total) / winning;
  }
  const claimed = claimedLogs.reduce((sum, log) => sum + log.args.amount, 0n);
  byId('market-body').replaceChildren(definitionList([
    ['Yes pool', eth(poolYes)],
    ['No pool', eth(poolNo)],
    ['Your position', `${roleOf(wallet)}: Yes ${eth(yes)} · No ${eth(no)}`],
    ['Claimed', claimed ? eth(claimed) : null],
    ['Claimable', claimable ? eth(claimable) : null],
    ['Trading', isJuror ? 'Registered jurors can never trade.'
      : same(wallet, resolverAddress) ? 'The LLM resolver holds no positions.'
        : same(wallet, verifierAddress) ? 'The identity verifier holds no positions.'
          : phase !== Phase.BeforeCutoff ? 'Market closed at cutoff' : null],
  ]));

  // Actions by phase and role
  const actions = [];
  let hint = '';
  const trader = !isJuror && !same(wallet, resolverAddress) && !same(wallet, verifierAddress);
  if (phase === Phase.BeforeCutoff && trader) actions.push('Buy Yes', 'Buy No');
  if (phase === Phase.Proposal) {
    if (same(wallet, accounts[ORGANIZER])) actions.push('Request LLM proposal');
    else hint = 'The organizer can request the LLM proposal.';
  }
  if (phase === Phase.Challenge) {
    if (same(wallet, resolverAddress)) hint = 'The LLM resolver cannot dispute its own answer.';
    else if (isJuror) hint = 'Registered jurors cannot dispute.';
    else if (same(wallet, verifierAddress)) hint = 'The identity verifier cannot dispute.';
    else actions.push('Dispute');
  }
  const hasCommitted = BigInt(commitment) !== 0n;
  if (juryPending) actions.push('Draw jury'); // any wallet may draw
  else if (phase === Phase.Commit || phase === Phase.Reveal) {
    if (!panel) hint = 'Only the 10 jurors drawn for this case can vote.';
    else if (phase === Phase.Commit && !hasCommitted) actions.push('Commit');
    else if (phase === Phase.Reveal && hasCommitted && !hasRevealed) actions.push('Reveal');
  }
  if (phase === Phase.Ready) actions.push('Finalize');
  if (phase === Phase.Finalized && claimable > 0n) actions.push('Claim');
  if (Number(c.bondStatus) === BondStatus.Refundable && same(wallet, c.disputer)) actions.push('Claim bond');
  current = { id, wallet, panel: Number(panel), phase, actions, hasCommitted };
  byId('actions').hidden = actions.length === 0 && !hint;
  byId('action-title').textContent = actions.length ? `Actions for case ${id} · ${roleOf(wallet)}` : `Case ${id}`;
  byId('action-hint').textContent = hint;
  byId('amount-field').hidden = !actions.includes('Buy Yes');
  byId('vote-field').hidden = !actions.includes('Commit');
  for (const name of ['source-field', 'file-field']) byId(name).hidden = !actions.includes('Dispute');
  byId('buttons').replaceChildren(...actions.map(action => el('button', action, { type: 'submit', value: action })));
  await refreshLedger(id, c, ethBlock);
}

// When the panels do not certify (Insufficient reveals / No panel agreement), the burden of
// proof decides: a disputed case keeps the LLM answer, an escalated one is Unresolved.
function reasonText(c) {
  const reason = Number(c.reason);
  if (reason !== 4 && reason !== 5) return REASONS[reason];
  const why = REASONS[reason].toLowerCase();
  return c.escalated ? `Escalated: unresolved (${why})` : `Dispute failed: LLM answer stands (${why})`;
}

function renderLLM(id, c, phase, report) {
  const body = byId('llm-body');
  if (!c.proposed) {
    const command = el('code', cliCommand(id));
    const when = phase === Phase.BeforeCutoff
      ? 'The resolver may propose only after the observation cutoff; until then the market is open.'
      : 'The resolver collects evidence through the evidence API and the MCP server, signs its answer with the resolver key and sends it with an attestation.';
    body.replaceChildren(
      el('p', 'No LLM proposal yet. ' + when),
      definitionList([['Run', command], ['Offline stub', el('code', cliCommand(id) + ' --offline')]]),
    );
    return;
  }
  const answer = Number(c.llm.answer);
  const proposed = answer === 0 ? 'Unresolved (escalated to jurors)' : ANSWERS[answer];
  // The contract stored the address its signature check recovered; it only accepts the resolver.
  const signer = c.llm.signer;
  const signedBy = `${roleOf(signer)} · ${signer}` + (same(signer, resolverAddress) ? ' · signature verified' : ' · not the resolver');
  body.replaceChildren(definitionList([
    ['Model ID', c.llm.modelId],
    ['Proposed answer', proposed],
    ['Model answer', report?.answer && report.answer !== 'UNRESOLVED' && answer === 0 ? ANSWERS[report.answer === 'YES' ? 1 : 2] : null],
    ['Confidence', String(c.llm.confidence)],
    ['Rationale', report?.rationale ?? `See the transcript at ${c.llm.reportURI}.`],
    ['Citations', report?.citations?.length ? report.citations.join(', ') : null],
    ['Signed by', signedBy],
    ['Evidence fingerprint', el('code', c.llm.evidenceDigest)],
    ['Attestation', el('code', c.llm.attestation)],
    ['Report URI', c.llm.reportURI],
  ]));
}

function renderDispute(c, phase) {
  const body = byId('dispute-body');
  if (c.escalated) {
    body.replaceChildren(el('p', `Escalated: the LLM resolver's confidence (${c.llm.confidence}) was below 70 or it could not decide, so the case skipped the challenge window and went straight to the juror panels.`));
  } else if (c.disputer !== ZERO) {
    const source = el('span');
    source.append(evidenceLink(c.disputeSource));
    body.replaceChildren(definitionList([
      ['Disputed by', `${roleOf(c.disputer)} (${c.disputer.slice(0, 8)})`],
      ['Counter evidence', source],
      ['SHA-256', el('code', c.disputeHash)],
      ['Bond', `${eth(c.bond)} · ${BOND_TEXT[Number(c.bondStatus)]}`],
    ]));
  } else if (phase === Phase.Challenge) {
    body.replaceChildren(el('p', `Challenge window open: anyone except the LLM resolver, the identity verifier and registered jurors can dispute by paying a ${eth(disputeBond)} bond. The bond comes back only if the jurors overturn the LLM answer.`));
  } else {
    body.replaceChildren(el('p', c.proposed ? 'Not disputed.' : 'No proposal to dispute yet.'));
  }
}

function renderJury(c, juryPending, drawn, first, second, committedLogs, revealedLogs) {
  const jurors = [...drawn].filter(address => address !== ZERO);
  byId('panels').replaceChildren();
  if (juryPending) {
    byId('jury-note').textContent = `Jury draw pending (block ${c.drawBlock}). The 10 jurors are picked at random using the random value of block ${c.drawBlock}, which did not exist yet when the case was ${c.escalated ? 'escalated' : 'disputed'}. Any wallet can click Draw jury.`;
    return;
  }
  if (jurors.length === 0 && (c.escalated || c.disputer !== ZERO)) {
    byId('jury-note').textContent = `The jury draw deadline passed with no jury drawn, so there are no votes. At finalize the LLM answer stands${c.escalated ? ' (Unresolved for an escalated case)' : ' and the dispute bond is forfeited'}.`;
    return;
  }
  if (jurors.length === 0) {
    byId('jury-note').textContent = 'No jurors drawn. Only a dispute or an escalation draws 10 of the registered jurors at random.';
    return;
  }
  byId('jury-note').textContent = '10 identity verified jurors drawn at random (one person, one vote; jurors hold no market positions). An answer (Yes, No or Unresolved) is certified only if at least 4 of 5 jurors in each panel reveal it.';
  const committed = new Set(committedLogs.map(log => log.args.voter.toLowerCase()));
  const votes = new Map(revealedLogs.map(log => [log.args.voter.toLowerCase(), ANSWERS[Number(log.args.answer)]]));
  for (const [index, tally] of [first, second].entries()) {
    const box = el('div');
    box.append(el('h4', `Panel ${index + 1} · Yes ${tally[0]} · No ${tally[1]} · Abstain ${tally[2]}`));
    const list = el('ul');
    for (const address of jurors.slice(index * 5, index * 5 + 5)) {
      const key = address.toLowerCase();
      const status = votes.has(key) ? 'revealed ' + votes.get(key) : committed.has(key) ? 'committed (hidden)' : 'not committed';
      list.append(el('li', `${jurorName(address)} · ${status}`));
    }
    box.append(list);
    byId('panels').append(box);
  }
}

function ledgerBadgeClass(status) {
  if (status === 'ok') return 'is-ok';
  if (status === 'mismatch') return 'is-mismatch';
  if (status === 'pending') return 'is-pending';
  return 'is-muted';
}

function renderLedger(id, state) {
  const body = byId('ledger-body');
  const keepOpen = ledgerRenderedCase === id && Boolean(body.querySelector('details')?.open);
  ledgerRenderedCase = id;

  if (state.mode === 'unconfigured') {
    body.replaceChildren(el('p', 'No jury ledger URL is configured in config.json.'));
    return;
  }
  if (state.mode === 'offline') {
    body.replaceChildren(
      el('p', 'Status: offline. Start the jury ledger node to mirror contract events, re-check outcomes and archive documents.'),
      definitionList([['Run', el('code', 'python ledger/node.py --config web/config.json')]]),
    );
    return;
  }

  const { status, detail, synced } = state;
  const statusWrap = el('span');
  let statusText;
  if (synced) {
    statusText = `Synced at ledger block ${status.length}`;
    if (detail) statusText += detail.agrees ? ' · agrees with contract' : ' · MISMATCH with contract';
  } else if (status.instance !== config.instance) {
    statusText = 'Syncing (waiting for node to load this deployment)';
  } else {
    const notes = [`ledger block ${status.length}`];
    if (status.pending > 0) notes.push(`${status.pending} pending`);
    if (status.waiting_documents > 0) notes.push(`${status.waiting_documents} waiting docs`);
    statusText = `Syncing (${notes.join(', ')})`;
  }
  statusWrap.append(document.createTextNode(statusText));
  const explorerHref = safeLedgerUrl('/');
  if (explorerHref) {
    statusWrap.append(document.createTextNode(' · '));
    statusWrap.append(el('a', 'Block explorer', { href: explorerHref, target: '_blank', rel: 'noopener noreferrer' }));
  }

  if (!detail) {
    body.replaceChildren(
      definitionList([['Status', statusWrap]]),
      el('p', synced ? `Case ${id} has not been mirrored yet.` : `Waiting for case ${id} to be mirrored on the ledger.`),
    );
    return;
  }

  const checksList = el('ul', undefined, { className: 'ledger-checks' });
  for (const [key, label] of LEDGER_CHECK_LABELS) {
    const info = detail.checks?.[key] ?? { status: 'not checked', reason: '' };
    const text = info.status === 'mismatch' && info.reason
      ? `${label}: ${info.status} (${info.reason})`
      : `${label}: ${info.status}`;
    checksList.append(el('li', text, {
      className: `ledger-badge ${ledgerBadgeClass(info.status)}`,
      title: info.reason || '',
    }));
  }

  const docsWrap = el('div', undefined, { className: 'ledger-docs' });
  const docs = detail.documents ?? {};
  for (const [kind, label] of LEDGER_DOC_LABELS) {
    const meta = docs[kind];
    if (!meta) continue;
    const item = el('span');
    const href = safeLedgerUrl(`/documents/${encodeURIComponent(String(id))}/${encodeURIComponent(kind)}`);
    if (href) {
      item.append(el('a', label, { href, target: '_blank', rel: 'noopener noreferrer' }));
    } else {
      item.append(document.createTextNode(label));
    }
    item.append(document.createTextNode(` (block #${meta.ledger_block})`));
    docsWrap.append(item);
  }
  if (!docsWrap.childNodes.length) {
    docsWrap.append(document.createTextNode('None archived yet'));
  }

  const resultSummary = detail.contract_result
    ? `Contract: ${detail.contract_result.outcome} (${detail.contract_result.reason}) · Ledger: ${detail.ledger_result?.outcome ?? '?'} (${detail.ledger_result?.reason ?? '?'})`
    : null;

  const nodes = [
    definitionList([
      ['Status', statusWrap],
      ['Contract vs ledger', resultSummary],
      ['Checks', checksList],
      ['Documents', docsWrap],
    ]),
  ];

  const steps = detail.steps ?? [];
  const details = el('details');
  details.open = keepOpen;
  details.append(el('summary', `Mirrored steps (${steps.length})`));
  if (steps.length === 0) {
    details.append(el('p', 'No mirrored events for this case yet.'));
  } else {
    const scroll = el('div', undefined, { className: 'scroll' });
    const table = el('table');
    const thead = el('thead');
    const headRow = el('tr');
    for (const heading of ['Ledger block', 'Event', 'Eth block', 'Eth tx']) headRow.append(el('th', heading));
    thead.append(headRow);
    const tbody = el('tbody');
    for (const step of steps) {
      const tr = el('tr');
      tr.append(el('td', `#${step.ledger_block}`));
      const eventCell = el('td');
      eventCell.append(el('code', step.event));
      tr.append(eventCell);
      tr.append(el('td', `${step.eth_block}:${step.log_index}`));
      const txCell = el('td');
      txCell.append(el('code', shortHash(step.tx_hash), { title: step.tx_hash ?? '' }));
      tr.append(txCell);
      tbody.append(tr);
    }
    table.append(thead, tbody);
    scroll.append(table);
    details.append(scroll);
  }
  nodes.push(details);
  body.replaceChildren(...nodes);
}

async function refreshLedger(id, c, ethBlock) {
  if (ledgerPollTimer !== null) {
    clearTimeout(ledgerPollTimer);
    ledgerPollTimer = null;
  }
  const token = ++ledgerToken;
  const statusUrl = safeLedgerUrl('/status');
  if (!statusUrl) {
    renderLedger(id, { mode: 'unconfigured' });
    return;
  }
  const deadline = Date.now() + LEDGER_POLL_LIMIT_MS;

  const poll = async () => {
    if (token !== ledgerToken || id !== Number(byId('cases').value)) return;
    let status;
    try {
      const response = await fetch(statusUrl, { cache: 'no-store', signal: AbortSignal.timeout(2500) });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      status = await response.json();
    } catch {
      if (token === ledgerToken && id === Number(byId('cases').value)) {
        renderLedger(id, { mode: 'offline' });
        schedule();
      }
      return;
    }

    let detail = null;
    if (status.instance === config.instance) {
      const caseUrl = safeLedgerUrl(`/cases/${encodeURIComponent(String(id))}`);
      if (caseUrl) {
        try {
          const caseRes = await fetch(caseUrl, { cache: 'no-store', signal: AbortSignal.timeout(2500) });
          if (caseRes.ok) detail = await caseRes.json();
        } catch { /* retry on next poll */ }
      }
    }

    if (token !== ledgerToken || id !== Number(byId('cases').value)) return;
    const instanceReady = status.instance === config.instance;
    const headCaughtUp = status.eth_head !== null && status.eth_head !== undefined && Number(status.eth_head) >= ethBlock;
    const caseCaughtUp = Boolean(detail)
      && (!c.proposed || detail.llm !== null)
      && (c.disputer === ZERO || detail.dispute !== null)
      && (!c.juryDrawn || Boolean(detail.panels))
      && (!c.finalized || detail.contract_result !== null);
    const synced = instanceReady && Boolean(status.synced) && status.pending === 0 && status.waiting_documents === 0 && headCaughtUp && caseCaughtUp;
    renderLedger(id, { mode: 'online', status, detail, synced });

    if (!synced) schedule();
  };

  // Polls every 2 s for the first 20 s, then every 10 s. A hidden page skips the fetch but
  // keeps the timer, so polling resumes when the page is shown again.
  const schedule = () => {
    if (token !== ledgerToken) return;
    if (ledgerPollTimer !== null) clearTimeout(ledgerPollTimer);
    ledgerPollTimer = setTimeout(() => {
      ledgerPollTimer = null;
      if (document.hidden) schedule();
      else poll();
    }, Date.now() < deadline ? LEDGER_POLL_MS : LEDGER_SLOW_POLL_MS);
  };

  await poll();
}

async function postDisputeEvidence(id, bytes) {
  const url = safeLedgerUrl('/documents/new');
  if (!url || !config?.instance || !bytes) return '';
  try {
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        instance: config.instance,
        case_id: String(id),
        kind: 'dispute_evidence',
        content: bytesToBase64(bytes),
      }),
      signal: AbortSignal.timeout(3000),
    });
    if (response.status !== 201 && response.status !== 202) {
      const answer = await response.json().catch(() => ({}));
      return `The jury ledger did not archive the evidence file: ${answer.message ?? `HTTP ${response.status}`}`;
    }
    return '';
  } catch {
    return 'The jury ledger node is not reachable, so the evidence file was not archived on the ledger.';
  }
}

function storageKey(id, wallet) {
  return ['oracle', config.instance, chainId, config.contracts.oracle.address.toLowerCase(), id, wallet.toLowerCase()].join(':');
}

// Asks the optional local resolver endpoint to run the LLM resolver for this case.
async function requestProposal(id) {
  let response;
  try {
    response = await fetch(`${config.resolverEndpoint}/propose`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ caseId: id }),
    });
  } catch {
    throw new Error(`The local resolver endpoint is not running. Run: ${cliCommand(id)} (add --offline for the stub), or start npm run resolver-endpoint.`);
  }
  const result = await response.json();
  if (!response.ok) throw new Error(`${result.error}. CLI: ${cliCommand(id)}`);
  reports.set(id, { ...result.decision, attestation: result.attestation });
  return result.tx.txHash;
}

async function submit(event) {
  event.preventDefault();
  const action = event.submitter?.value;
  if (busy || !current?.actions.includes(action)) return;
  const { id, wallet, panel, hasCommitted } = current;
  busy = true;
  for (const button of byId('buttons').children) button.disabled = true;
  notify('Submitting local transaction…');
  try {
    const signer = await chain.getSigner(wallet);
    let hash;
    let ledgerWarning = '';
    if (action === 'Request LLM proposal') {
      hash = await requestProposal(id);
    } else {
      let tx;
      let disputeBytes = null;
      if (action === 'Buy Yes' || action === 'Buy No') {
        const amount = byId('amount').value.trim();
        if (!amount || Number(amount) <= 0) throw new Error('Enter an amount in ETH.');
        tx = await market.connect(signer).buy(id, action === 'Buy Yes' ? 1 : 2, { value: parseEther(amount) });
      } else if (action === 'Dispute') {
        const file = byId('file').files[0];
        const source = byId('source').value.trim();
        if (!file || !source) throw new Error('Enter a counter evidence reference and select the file to hash.');
        const bytes = new Uint8Array(await file.arrayBuffer());
        const evidenceHash = sha256(bytes);
        tx = await oracle.connect(signer).dispute(id, source, evidenceHash, { value: disputeBond }); // pays the bond
        disputeBytes = bytes;
      } else if (action === 'Draw jury') {
        // The draw needs the booked block to exist. Anvil mines a block only when asked,
        // so mine up to it first; on a public chain it arrives by itself within seconds.
        const { drawBlock } = await oracle.getCase(id);
        while (await chain.getBlockNumber() < Number(drawBlock)) await chain.send('evm_mine', []);
        tx = await oracle.connect(signer).drawJury(id);
      } else if (action === 'Commit') {
        if (hasCommitted) throw new Error('This wallet already committed.');
        const key = storageKey(id, wallet);
        const answer = Number(byId('vote').value);
        // The chain has no commitment from this wallet yet, so a stored ballot can only be
        // left over from a commit that did not go through. Reuse it for the same vote; a
        // changed vote gets a new ballot with a new salt.
        const stored = JSON.parse(localStorage.getItem(key));
        const ballot = stored?.answer === answer
          ? stored
          : { answer, salt: hexlify(crypto.getRandomValues(new Uint8Array(32))) };
        const encoded = AbiCoder.defaultAbiCoder().encode(
          ['uint256', 'address', 'uint256', 'uint8', 'address', 'uint8', 'bytes32'],
          [chainId, config.contracts.oracle.address, id, panel, wallet, ballot.answer, ballot.salt]);
        localStorage.setItem(key, JSON.stringify(ballot)); // saved before sending, so a reload can still reveal
        tx = await oracle.connect(signer).commitVote(id, keccak256(encoded));
      } else if (action === 'Reveal') {
        const ballot = JSON.parse(localStorage.getItem(storageKey(id, wallet)));
        if (!ballot) throw new Error('Saved ballot missing in this browser profile.');
        tx = await oracle.connect(signer).revealVote(id, ballot.answer, ballot.salt);
      } else if (action === 'Finalize') {
        tx = await oracle.connect(signer).finalize(id);
      } else if (action === 'Claim') {
        tx = await market.connect(signer).claim(id);
      } else if (action === 'Claim bond') {
        tx = await oracle.connect(signer).claimBond(id);
      }
      hash = (await tx.wait()).hash;
      if (disputeBytes) ledgerWarning = await postDisputeEvidence(id, disputeBytes);
    }
    await confirmed(hash);
    if (ledgerWarning) notify(`${byId('notice').textContent} ${ledgerWarning}`);
  } catch (error) {
    notify(errorText(error));
  } finally {
    busy = false;
    for (const button of byId('buttons').children) button.disabled = false;
  }
}

start().catch(error => notify(errorText(error)));
