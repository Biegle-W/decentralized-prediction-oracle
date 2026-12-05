// Browser test for the web app. Needs a fresh `node demo.mjs` on Anvil, the jury ledger
// node on 127.0.0.1:5001, and the web server on 127.0.0.1:8000. It checks the seeded cases
// (LLM card, signature, bonds, juror panels, jury ledger card, comparison table), then runs
// the live flow on case 6 through the browser:
// buy before the cutoff -> advance time -> LLM proposal (the local resolver endpoint,
// in process, offline-stub-v1) -> dispute with the bond -> draw jury -> 8 juror commits ->
// reload -> 8 reveals -> finalize (the dispute fails, the bond is forfeited; ledger card
// checks result and archived evidence) -> claim, then the New case form.
// Set ORACLE_SCREENSHOT_DIR to save full-page screenshots of cases 2 and 3.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { Contract, JsonRpcProvider, formatEther, getAddress, parseEther } from '../web/vendor/ethers.min.js';
import { startResolverEndpoint } from '../resolver/endpoint.mjs';

const { chromium } = await import(process.env.ORACLE_PLAYWRIGHT ?? 'playwright');
const config = JSON.parse(await readFile('web/config.json', 'utf8'));
const chain = new JsonRpcProvider(config.rpc, undefined, { cacheTimeout: -1, batchMaxCount: 1 });
const oracle = new Contract(config.contracts.oracle.address, config.contracts.oracle.abi, chain);
const market = new Contract(config.contracts.market.address, config.contracts.market.abi, chain);
const roles = config.roles.map(({ address, role }) => ({ address: getAddress(address), role }));
const roleOf = address => roles.find(r => r.address === getAddress(address)).role;
const LIVE = config.openCase;
const [ORGANIZER, RESOLVER, DISPUTER, WHALE, TRADER_1, TRADER_2] = [0, 2, 3, 4, 5, 6].map(index => roles[index].address);

const endpoint = await startResolverEndpoint({ port: Number(new URL(config.resolverEndpoint).port), offline: true });
const browser = await chromium.launch({ executablePath: process.env.ORACLE_BROWSER_EXECUTABLE, headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const text = selector => page.locator(selector).innerText();

  // Selects a case and waits until the page shows its question and the expected text.
  const showCase = async (id, expected) => {
    const { question } = await oracle.getCase(id);
    await page.locator('#cases').selectOption(String(id));
    await page.locator('#question').getByText(question, { exact: true }).waitFor();
    await page.getByText(expected, { exact: false }).first().waitFor();
  };
  // Selects a wallet and waits until the page has re-rendered for it.
  const useWallet = async address => {
    await page.locator('#wallets').selectOption(getAddress(address));
    await page.locator('#market-body').getByText(roleOf(address) + ':', { exact: false }).waitFor();
  };
  const act = async name => {
    await page.getByRole('button', { name, exact: true }).click();
    await page.waitForFunction(() => !document.querySelector('#notice').textContent.startsWith('Submitting'));
    const notice = await text('#notice');
    assert.ok(notice.startsWith('Confirmed '), `${name}: ${notice}`);
  };
  const advancePast = async (field, id = LIVE) => {
    const target = Number((await oracle.getCase(id))[field]);
    const latest = (await chain.getBlock('latest')).timestamp;
    await chain.send('evm_setNextBlockTimestamp', [Math.max(target, latest + 1)]);
    await chain.send('evm_mine', []);
  };
  const screenshot = async name => {
    if (process.env.ORACLE_SCREENSHOT_DIR) {
      await page.screenshot({ path: join(process.env.ORACLE_SCREENSHOT_DIR, name), fullPage: true });
    }
  };

  await page.goto('http://127.0.0.1:8000');
  await page.locator('#metrics tr').first().waitFor();

  // Comparison table (LLM only, UMA style token vote, two layers).
  const metrics = await text('#metrics');
  assert.match(metrics, /LLM only \(accept the LLM answer\)\s+3\s+2\s+0/);
  assert.match(metrics, /UMA style token vote \(whale group controls 66% of all staked UMA\)\s+4\s+1\s+0/);
  assert.match(metrics, /Two layers: LLM and two juror panels \(ours\)\s+4\s+0\s+1/);
  assert.ok((await text('#comparison')).includes('whale group controls 66% of all staked UMA; an answer needs 65% of all staked UMA'));
  assert.match(await text('#case-rows'), /Case 2 · Valley Cup final\s+Yes\s+Yes, 97\s+Whale trader \(bond forfeited\)\s+5:0 \/ 4:1\s+Yes ✓\s+No ✗/);
  assert.match(await text('#case-rows'), /Case 4 · [^\n]*\s+No\s+Yes, 88\s+Disputer \(bond claimed\)/);
  const signedByResolver = new RegExp(`Signed by\\s+LLM resolver · ${RESOLVER} · signature verified`);

  // Case 1: the LLM answer stood unchallenged; no jurors.
  await showCase(1, 'Result: Yes · LLM answer unchallenged');
  const llm1 = await text('#llm-body');
  assert.match(llm1, /offline-stub-v1[\s\S]*Confidence\s+95/);
  assert.match(llm1, signedByResolver);
  assert.match(await text('#jury-note'), /No jurors drawn/);

  // Case 2: the whale disputed, the jurors certified Yes, the whale lost its position and its bond.
  await showCase(2, 'Result: Yes · Both panels agreed');
  const seeded2 = config.cases['2'];
  const llm2 = await text('#llm-body');
  assert.match(llm2, /Model ID\s+offline-stub-v1/);
  assert.match(llm2, /Confidence\s+97/);
  assert.match(llm2, signedByResolver);
  assert.ok(llm2.includes(seeded2.llm.attestation) && llm2.includes(seeded2.llm.evidenceDigest) && llm2.includes(seeded2.llm.rationale));
  const dispute2 = await text('#dispute-body');
  assert.match(dispute2, /Disputed by\s+Whale trader/);
  assert.match(dispute2, /Bond\s+0\.1 ETH · forfeited/);
  const panels2 = await text('#panels');
  assert.ok(panels2.includes('Panel 1 · Yes 5 · No 0 · Abstain 0') && panels2.includes('Panel 2 · Yes 4 · No 1 · Abstain 0'), panels2);
  for (const juror of seeded2.panels.flat()) assert.ok(panels2.includes(`${juror.pseudonym} · revealed ${juror.vote}`), juror.pseudonym);
  await page.locator('#ledger-body').getByText('Synced at ledger block', { exact: false }).waitFor({ timeout: 20_000 });
  const ledger2 = await text('#ledger-body');
  assert.match(ledger2, /Synced at ledger block \d+ · agrees with contract/);
  for (const label of ['Draw', 'Sealed votes', 'Result', 'Bond', 'Payouts']) {
    assert.match(ledger2, new RegExp(`${label}:\\s*ok`), ledger2);
  }
  assert.ok(ledger2.includes('LLM transcript') && ledger2.includes('Dispute evidence'), ledger2);
  assert.equal(await page.locator('#ledger-body a[href$="/documents/2/llm_transcript"]').count(), 1);
  assert.equal(await page.locator('#ledger-body a[href$="/documents/2/dispute_evidence"]').count(), 1);
  await useWallet(WHALE);
  assert.match(await text('#market-body'), /Yes pool\s+15 ETH\s+No pool\s+60 ETH\s+Your position\s+Whale trader: Yes 0 ETH · No 60 ETH/);
  assert.equal(await page.getByRole('button', { name: 'Claim', exact: true }).count(), 0, 'the losing whale has nothing to claim');
  assert.equal(await page.getByRole('button', { name: 'Claim bond', exact: true }).count(), 0, 'the forfeited bond cannot be claimed');
  await screenshot('case-2.png'); // shown from the whale's wallet
  await useWallet(ORGANIZER);

  // Case 3: low LLM confidence escalated straight to the jurors.
  await showCase(3, 'Result: No · Both panels agreed');
  assert.match(await text('#dispute-body'), /Escalated: the LLM resolver's confidence \(58\)/);
  assert.match(await text('#llm-body'), /Proposed answer\s+Unresolved \(escalated to jurors\)\s+Model answer\s+Yes\s+Confidence\s+58/);
  assert.match(await text('#panels'), /Panel 1 · Yes 1 · No 4 · Abstain 0[\s\S]*Panel 2 · Yes 0 · No 5 · Abstain 0/);
  await screenshot('case-3.png');

  // Case 4: the LLM was wrong at high confidence; the honest dispute overturned it and the
  // disputer claimed its bond back.
  await showCase(4, 'Result: No · Both panels agreed');
  const llm4 = await text('#llm-body');
  assert.match(llm4, /Model ID\s+offline-stub-v1[\s\S]*Confidence\s+88/);
  assert.ok(llm4.includes(config.cases['4'].llm.attestation), 'case 4 attestation');
  const dispute4 = await text('#dispute-body');
  assert.match(dispute4, /Disputed by\s+Disputer/);
  assert.match(dispute4, /Bond\s+0\.1 ETH · claimed/);
  // Case 5: contested evidence, the LLM escalated at 60, the panels disagree, the market is refunded.
  await showCase(5, 'Result: Unresolved · Escalated: unresolved (no panel agreement)');
  const llm5 = await text('#llm-body');
  assert.match(llm5, /Model ID\s+offline-stub-v1[\s\S]*Proposed answer\s+Unresolved \(escalated to jurors\)\s+Model answer\s+Yes\s+Confidence\s+60/);
  assert.ok(llm5.includes(config.cases['5'].llm.attestation), 'case 5 attestation');
  assert.match(await text('#dispute-body'), /Escalated: the LLM resolver's confidence \(60\)/);
  assert.match(await text('#panels'), /Panel 1 · Yes 4 · No 1[\s\S]*Panel 2 · Yes 2 · No 3/);
  assert.match(await text('#case-rows'), /Case 5 · Harbor Bridge reopening\s+Yes\s+Yes, 60 → escalated\s+n\/a \(escalated\)\s+4:1 \/ 2:3\s+Unresolved \(refund\)\s+Yes ✓/);
  assert.deepEqual(config.cases['5'].market.payouts.map(p => p.amount), ['2.0', '2.0'], 'case 5 refunds both traders');

  // Live flow on case 6. 1. Buy before the cutoff.
  await showCase(LIVE, 'Market open until the cutoff; the LLM proposal comes after it');
  assert.match(await text('#phase'), /Before cutoff · market open/);
  assert.match(await text('#llm-body'), new RegExp(`node resolver/resolve.mjs --case ${LIVE}`));
  assert.equal(await page.getByRole('button', { name: 'Request LLM proposal', exact: true }).count(), 0, 'no proposal before the cutoff');
  await useWallet(TRADER_1);
  await page.locator('#amount').fill('2');
  await act('Buy Yes');
  await useWallet(TRADER_2);
  await page.locator('#amount').fill('1');
  await act('Buy No');
  await useWallet(roles[7].address);
  assert.match(await text('#market-body'), /Registered jurors can never trade/);
  assert.equal(await page.getByRole('button', { name: 'Buy Yes', exact: true }).count(), 0);

  // 2. Advance time past the cutoff: trading closes.
  await advancePast('cutoff');
  await useWallet(TRADER_1);
  await page.locator('#refresh').click();
  await page.getByText('Awaiting the LLM proposal', { exact: true }).waitFor();
  assert.match(await text('#market-body'), /Trading\s+Market closed at cutoff/);
  assert.equal(await page.getByRole('button', { name: 'Buy Yes', exact: true }).count(), 0, 'no buying after the cutoff');

  // 3. Request the signed LLM proposal.
  await useWallet(ORGANIZER);
  await act('Request LLM proposal');
  await page.getByText('LLM proposal: Yes', { exact: true }).waitFor();
  const llm6 = await text('#llm-body');
  assert.match(llm6, /Model ID\s+offline-stub-v1[\s\S]*Confidence\s+95[\s\S]*Rationale\s+Station North/);
  assert.match(llm6, signedByResolver);
  const proposed = await oracle.getCase(LIVE);
  assert.equal(proposed.llm.reportURI, `resolver/out/case-${LIVE}.json`);
  assert.equal(getAddress(proposed.llm.signer), RESOLVER);
  const transcript = JSON.parse(await readFile(`resolver/out/case-${LIVE}.json`, 'utf8'));
  assert.equal(transcript.signer, RESOLVER, 'the transcript records the signer');
  assert.match(transcript.signature, /^0x[0-9a-f]{130}$/);

  // 4. Dispute with the bond (paid automatically).
  const fundBefore = await oracle.jurorFund();
  await useWallet(DISPUTER);
  await page.locator('#source').fill('/evidence/north-dispute.txt');
  await page.locator('#file').setInputFiles('web/evidence/north-dispute.txt');
  await act('Dispute');
  await page.getByText('LLM proposal: Yes · disputed', { exact: true }).waitFor();
  assert.match(await text('#dispute-body'), /Bond\s+0\.1 ETH · pending until finalize/);
  assert.match(await text('#jury-note'), new RegExp(`Jury draw pending \\(block ${(await oracle.getCase(LIVE)).drawBlock}\\)`));
  assert.match(await text('#phase'), /Commit · jury draw pending/);

  // 5. Any wallet draws the jury once the booked block exists.
  await useWallet(TRADER_2);
  await act('Draw jury');
  await page.getByText('10 identity verified jurors drawn at random', { exact: false }).waitFor();
  const drawn = (await oracle.jurorsOf(LIVE)).map(address => getAddress(address));
  assert.equal(new Set(drawn).size, 10);

  // 6. Four jurors per panel commit Yes: enough to certify (4 of 5 in each panel).
  const voters = [...drawn.slice(0, 4), ...drawn.slice(5, 9)];
  await useWallet(WHALE);
  assert.match(await text('#action-hint'), /Only the 10 jurors drawn for this case can vote/);
  // A ballot left over from a commit that never reached the chain must not be reused for a
  // different vote: plant a stale No ballot for the first juror, then commit Yes.
  await page.evaluate(([key, ballot]) => localStorage.setItem(key, ballot), [
    ['oracle', config.instance, 31337, config.contracts.oracle.address.toLowerCase(), LIVE, voters[0].toLowerCase()].join(':'),
    JSON.stringify({ answer: 2, salt: `0x${'11'.repeat(32)}` }),
  ]);
  for (const juror of voters) {
    await useWallet(juror);
    await page.locator('#vote').selectOption('1');
    await act('Commit');
  }
  // 7. Advance time and reload: ballots (answer + salt) survive in localStorage.
  await advancePast('commitEnd');
  await page.reload();
  await showCase(LIVE, 'Reveal');
  // 8. Eight reveals.
  for (const juror of voters) {
    await useWallet(juror);
    await act('Reveal');
  }
  const panels6 = await text('#panels');
  assert.ok(panels6.includes('Panel 1 · Yes 4 · No 0 · Abstain 0') && panels6.includes('Panel 2 · Yes 4 · No 0 · Abstain 0'), panels6);
  assert.match(panels6, /not committed/);

  // 9. Advance time, Refresh, Finalize: the jurors uphold the LLM answer, so the dispute fails.
  await advancePast('revealEnd');
  await page.locator('#refresh').click();
  await act('Finalize');
  await page.getByText('Result: Yes · Both panels agreed', { exact: true }).waitFor();
  await page.getByText('Finalization transaction:', { exact: false }).waitFor();
  await page.waitForFunction(() => {
    const body = document.querySelector('#ledger-body')?.textContent ?? '';
    return body.includes('Synced at ledger block') && /Result:\s*ok/.test(body) && body.includes('Dispute evidence');
  }, { timeout: 20_000 });
  const ledger6 = await text('#ledger-body');
  assert.match(ledger6, /Synced at ledger block \d+ · agrees with contract/);
  assert.match(ledger6, /Draw:\s*ok/);
  assert.match(ledger6, /Sealed votes:\s*ok/);
  assert.match(ledger6, /Result:\s*ok/);
  assert.match(ledger6, /Bond:\s*ok/);
  assert.ok(ledger6.includes('LLM transcript') && ledger6.includes('Dispute evidence'), ledger6);
  assert.equal(await page.locator('#ledger-body a[href$="/documents/6/llm_transcript"]').count(), 1);
  assert.equal(await page.locator('#ledger-body a[href$="/documents/6/dispute_evidence"]').count(), 1);

  // 10. The disputer's bond is forfeited to the juror fund; the winning trader claims.
  await useWallet(DISPUTER);
  assert.match(await text('#dispute-body'), /Bond\s+0\.1 ETH · forfeited/);
  assert.equal(await page.getByRole('button', { name: 'Claim bond', exact: true }).count(), 0, 'a forfeited bond cannot be claimed');
  assert.equal(await oracle.jurorFund() - fundBefore, parseEther('0.1'));
  await useWallet(TRADER_2);
  assert.equal(await page.getByRole('button', { name: 'Claim', exact: true }).count(), 0, 'the losing side has nothing to claim');
  await useWallet(TRADER_1);
  await act('Claim');
  await page.locator('#market-body').getByText('3 ETH', { exact: true }).waitFor();
  const [claimed] = await market.queryFilter(market.filters.Claimed(LIVE, TRADER_1));
  assert.equal(formatEther(claimed.args.amount), '3.0');

  // New case form: a blank cutoff opens trading for 10 minutes; a case without an evidence
  // plan gets the CLI command instead.
  await useWallet(ORGANIZER);
  await page.getByRole('button', { name: 'New case', exact: true }).click();
  await page.locator('#new-question').fill('Browser test: Did Station West record at least 25 mm of rain?');
  await page.locator('#new-rules').fill('Use the fictional daily station report, threshold 25 mm.');
  await page.locator('#new-window').fill('3600');
  await page.getByRole('button', { name: 'Register case', exact: true }).click();
  await page.locator('#question').getByText('Browser test: Did Station West record at least 25 mm of rain?', { exact: true }).waitFor();
  const newId = Number(await oracle.caseCount());
  assert.match(await text('#phase'), /Before cutoff · market open/);
  assert.match(await text('#llm-body'), new RegExp(`node resolver/resolve.mjs --case ${newId} --spec <evidence-plan.json>`));
  await advancePast('cutoff', newId);
  await page.locator('#refresh').click();
  await page.getByText('Awaiting the LLM proposal', { exact: true }).waitFor();
  await page.getByRole('button', { name: 'Request LLM proposal', exact: true }).click();
  await page.getByText(`No evidence plan for case ${newId}`, { exact: false }).waitFor();
  assert.deepEqual(errors, []);
  console.log('PASS: comparison table; seeded cases 1 to 5 (LLM card and signature, dispute or escalation, bonds, juror panels, market, jury ledger); '
    + `live case ${LIVE}: buy, cutoff, signed LLM proposal via the resolver endpoint, dispute with bond, draw jury, 8 commits, reload, `
    + '8 reveals, finalize, jury ledger result and archived evidence, bond forfeited, claim; New case form.');
} finally {
  await browser.close();
  await endpoint.close();
  await chain.destroy();
}
