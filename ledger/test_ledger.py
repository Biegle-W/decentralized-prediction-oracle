"""Unit tests for the linked jury ledger (no network required).

Run from inside ledger/:
  python -m unittest -v
"""
import base64
import copy
import io
import json
import os
import tempfile
import unittest

import check as ledger_check
from eth import (
    ANSWER_TO_INT,
    EthError,
    canonical_json,
    compute_attestation,
    decode_event_extra,
    decode_event_log,
    encode_calldata,
    encode_event_log,
    hex_to_int,
    keccak256_hex,
)
from ledger import (
    DISPUTE_BOND,
    POW_DIFFICULTY,
    JuryChain,
    LedgerError,
    compute_jury_draw,
    compute_vote_commitment,
    is_case_id,
    make_link,
    sha256_bytes_hex,
)
from node import LedgerNode, create_app
from wallet import make_tx, create_wallet

# Fixed Ethereum addresses and keys for deterministic tests.
CHAIN_ID = 31337
INSTANCE = '0123456789abcdef0123456789abcdef'
REGISTRY_ADDR = '0x' + '11' * 20
ORACLE_ADDR = '0x' + '22' * 20
MARKET_ADDR = '0x' + '33' * 20
OTHER_ADDR = '0x' + '99' * 20

ORGANIZER = '0x' + 'a0' * 20
RESOLVER = '0x' + 'a2' * 20
DISPUTER = '0x' + 'a3' * 20
TRADER_1 = '0x' + 'a5' * 20
TRADER_2 = '0x' + 'a6' * 20
JUROR_ADDRS = [f'0x{0xb0 + i:02x}' + f'{i:02x}' * 19 for i in range(13)]

LINK = make_link(CHAIN_ID, INSTANCE, REGISTRY_ADDR, ORACLE_ADDR, MARKET_ADDR)
RELAYER = create_wallet()
RELAYER_2 = create_wallet()


def fixed_bytes32(label):
    return keccak256_hex(label.encode('utf-8'))


class FakeEth:
    """In-memory Ethereum JSON-RPC double using the same ABI helpers as production."""

    def __init__(self, link=LINK):
        self.link = link
        self.blocks = {}
        self.receipts = {}
        self.txs = {}
        self.all_logs = []
        self._head = 0
        self._tx_seq = 0
        self._ensure_block(0)

    def _ensure_block(self, number):
        if number not in self.blocks:
            self.blocks[number] = {
                'number': hex(number),
                'hash': fixed_bytes32(f'eth-block-{number}'),
            }
        if number > self._head:
            self._head = number
        return self.blocks[number]

    def mine_empty_block(self):
        return self._ensure_block(self._head + 1)

    def add_tx(self, to_addr, events, calldata='0x', status=1, block_number=None):
        """Adds one Ethereum tx with one or more logs.

        Each item in `events` is either:
          (contract_name, event_name, args_dict)  for a known contract event, or
          {'address': '0x...', 'topics': [...], 'data': '0x...'}  for a raw/unknown log.
        """
        bn = self._head + 1 if block_number is None else block_number
        block = self._ensure_block(bn)
        self._tx_seq += 1
        tx_hash = fixed_bytes32(f'tx-{self._tx_seq}')
        next_log_index = sum(1 for lg in self.all_logs if hex_to_int(lg['blockNumber']) == bn)
        tx_logs = []
        for item in events:
            if isinstance(item, dict):
                raw_log = dict(item)
                addr = raw_log['address'].lower()
                topics = list(raw_log['topics'])
                data_hex = raw_log.get('data', '0x')
            else:
                contract_name, event_name, args = item
                encoded = encode_event_log(contract_name, event_name, args)
                addr = self.link[contract_name]
                topics = encoded['topics']
                data_hex = encoded['data']
            log = {
                'address': addr,
                'topics': topics,
                'data': data_hex,
                'blockNumber': hex(bn),
                'blockHash': block['hash'],
                'transactionHash': tx_hash,
                'logIndex': hex(next_log_index),
                'removed': False,
            }
            next_log_index += 1
            tx_logs.append(log)
            if status == 1:
                self.all_logs.append(log)

        self.txs[tx_hash] = {
            'hash': tx_hash,
            'to': to_addr.lower() if to_addr else None,
            'input': calldata,
            'blockNumber': hex(bn),
            'blockHash': block['hash'],
        }
        self.receipts[tx_hash] = {
            'transactionHash': tx_hash,
            'blockNumber': hex(bn),
            'blockHash': block['hash'],
            'status': hex(status),
            'logs': tx_logs,
        }
        return tx_hash, bn, block['hash'], tx_logs

    def chain_id(self):
        return self.link['chain_id']

    def block_number(self):
        return self._head

    def get_block(self, block_number):
        return self.blocks.get(block_number)

    def get_receipt(self, tx_hash):
        return self.receipts.get(tx_hash.lower())

    def get_transaction(self, tx_hash):
        return self.txs.get(tx_hash.lower())

    def get_logs(self, addresses, from_block, to_block):
        want = {a.lower() for a in addresses}
        return [
            lg for lg in self.all_logs
            if lg['address'].lower() in want
            and from_block <= hex_to_int(lg['blockNumber']) <= to_block
        ]


def build_event_tx(eth, log, link=LINK, wallet=RELAYER):
    """Builds a valid signed `event` ledger transaction from a FakeEth log."""
    contract, event, args = decode_event_log(log, link)
    tx_hash = log['transactionHash'].lower()
    eth_tx = eth.get_transaction(tx_hash)
    extra = decode_event_extra(event, eth_tx, link['oracle'])
    return make_tx(wallet, 'event', {
        'contract': contract,
        'event': event,
        'eth_block': hex_to_int(log['blockNumber']),
        'eth_block_hash': log['blockHash'].lower(),
        'tx_hash': tx_hash,
        'log_index': hex_to_int(log['logIndex']),
        'args': args,
        'extra': extra,
    })


def mirror_all(bc, eth, wallet=RELAYER, mine=True):
    """Mirrors all new known logs from FakeEth into bc."""
    st = bc.state(include_pending=True)
    last_pos = st.last_pos
    from_block = 0 if last_pos is None else last_pos[0]
    addrs = [bc.link['registry'], bc.link['oracle'], bc.link['market']]
    logs = eth.get_logs(addrs, from_block, eth.block_number())
    added = 0
    for lg in logs:
        if decode_event_log(lg, bc.link) is None:
            continue
        pos = (hex_to_int(lg['blockNumber']), hex_to_int(lg['logIndex']))
        if last_pos is None or pos > last_pos:
            bc.submit_transaction(build_event_tx(eth, lg, bc.link, wallet))
            added += 1
    if mine and added > 0:
        bc.mine()
    return added


def make_transcript(case_id, answer='YES', confidence=95):
    core = {
        'format': 'event-oracle-resolver-transcript/1',
        'caseId': int(case_id),
        'question': f'Question for case {case_id}?',
        'rules': 'Resolve YES if true, otherwise NO.',
        'modelId': 'offline-stub-v1',
        'mode': 'stub',
        'fallbackReason': 'Offline mode requested',
        'temperature': 0,
        'evidence': [{'id': 'E1', 'via': 'api', 'data': {'value': 1.0, 'ratio': 0.25}}],
        'evidenceDigest': fixed_bytes32(f'evidence-{case_id}'),
        'messages': [{'role': 'system', 'content': 'Decide.'}],
        'promptHash': fixed_bytes32(f'prompt-{case_id}'),
        'rawOutput': None,
        'decision': {'answer': answer, 'confidence': confidence, 'rationale': 'Matches evidence.', 'citations': ['E1']},
        'proposal': {'answer': answer, 'answerCode': 1 if answer == 'YES' else 2 if answer == 'NO' else 0, 'confidence': confidence, 'escalated': answer == 'UNRESOLVED'},
    }
    transcript_hash = '0x' + sha256_bytes_hex(canonical_json(core).encode('utf-8'))
    attestation = compute_attestation(core['modelId'], core['promptHash'], core['evidenceDigest'], transcript_hash)
    full = dict(core)
    full['transcriptHash'] = transcript_hash
    full['attestation'] = attestation
    full['reportURI'] = f'resolver/out/case-{case_id}.json'
    full['recordedAt'] = '2026-12-05T12:00:00.000Z'
    full['signer'] = RESOLVER
    full['signature'] = '0x' + 'ab' * 65
    return json.dumps(full, indent=2), attestation


def setup_jurors(eth, count=13):
    for i in range(count):
        eth.add_tx(REGISTRY_ADDR, [
            ('registry', 'JurorRegistered', {
                'wallet': JUROR_ADDRS[i],
                'identityCommitment': fixed_bytes32(f'juror-id-{i}'),
            }),
        ])


def play_disputed_case(
    eth,
    case_id=1,
    llm_answer='Yes',
    votes=None,
    expected_outcome='No',
    expected_reason='PanelAgreement',
    claim_bond=True,
    forfeit_bond=False,
    override_draw=None,
    bad_seal_index=None,
    override_payout=None,
):
    """Plays a full disputed case on FakeEth and returns transcript + evidence fixtures."""
    if votes is None:
        votes = ['No', 'No', 'No', 'No', 'Yes', 'No', 'No', 'No', 'No', 'Yes']

    cid = str(case_id)
    create_call = encode_calldata(
        'createCase(string,string,uint256,uint32)',
        ['string', 'string', 'uint256', 'uint32'],
        [f'Question for case {case_id}?', 'Resolve YES if true, otherwise NO.', 1700000600, 3600],
    )
    eth.add_tx(ORACLE_ADDR, [('oracle', 'CaseCreated', {'id': cid, 'creator': ORGANIZER})], calldata=create_call)

    # Market trades: TRADER_1 bets 3 ETH Yes, TRADER_2 bets 1 ETH No (total 4 ETH).
    eth.add_tx(MARKET_ADDR, [('market', 'Bought', {'caseId': cid, 'trader': TRADER_1, 'side': 'Yes', 'amount': str(3 * 10**18)})])
    eth.add_tx(MARKET_ADDR, [('market', 'Bought', {'caseId': cid, 'trader': TRADER_2, 'side': 'No', 'amount': str(1 * 10**18)})])

    transcript_json, attestation = make_transcript(case_id, answer=llm_answer.upper(), confidence=88)
    eth.add_tx(ORACLE_ADDR, [(
        'oracle', 'LLMProposed',
        {'id': cid, 'answer': llm_answer, 'confidence': '88', 'attestation': attestation, 'signer': RESOLVER},
    )])

    evidence_bytes = b'Counter-evidence document proving the official outcome was No.\n'
    evidence_hash = '0x' + sha256_bytes_hex(evidence_bytes)
    evidence_b64 = base64.b64encode(evidence_bytes).decode('ascii')

    draw_block = eth.block_number() + 2
    eth.add_tx(ORACLE_ADDR, [
        ('oracle', 'Disputed', {'id': cid, 'disputer': DISPUTER, 'evidenceHash': evidence_hash}),
        ('oracle', 'JuryDrawPending', {'id': cid, 'drawBlock': str(draw_block)}),
    ])

    block = eth.mine_empty_block()
    assert hex_to_int(block['number']) == draw_block
    jurors = compute_jury_draw(JUROR_ADDRS, len(JUROR_ADDRS), block['hash'], case_id)
    if override_draw is not None:
        jurors = list(override_draw)
    eth.add_tx(ORACLE_ADDR, [('oracle', 'JurorsDrawn', {'id': cid, 'jurors': jurors})])

    salts = []
    for idx, (voter, ans) in enumerate(zip(jurors, votes)):
        panel = 1 if idx < 5 else 2
        salt = fixed_bytes32(f'salt-{case_id}-{idx}')
        salts.append(salt)
        if ans is None:
            continue
        seal_ans = ans
        if bad_seal_index == idx:
            seal_ans = 'Yes' if ans != 'Yes' else 'No'
        seal = compute_vote_commitment(CHAIN_ID, ORACLE_ADDR, case_id, panel, voter, seal_ans, salt)
        commit_call = encode_calldata('commitVote(uint256,bytes32)', ['uint256', 'bytes32'], [case_id, seal])
        eth.add_tx(ORACLE_ADDR, [('oracle', 'VoteCommitted', {'id': cid, 'voter': voter, 'panel': str(panel)})], calldata=commit_call)

    for idx, (voter, ans) in enumerate(zip(jurors, votes)):
        if ans is None:
            continue
        panel = 1 if idx < 5 else 2
        reveal_call = encode_calldata(
            'revealVote(uint256,uint8,bytes32)',
            ['uint256', 'uint8', 'bytes32'],
            [case_id, ANSWER_TO_INT[ans], salts[idx]],
        )
        eth.add_tx(ORACLE_ADDR, [('oracle', 'VoteRevealed', {'id': cid, 'voter': voter, 'panel': str(panel), 'answer': ans})], calldata=reveal_call)

    finalize_events = []
    if forfeit_bond:
        finalize_events.append(('oracle', 'BondForfeited', {'id': cid, 'amount': str(DISPUTE_BOND)}))
    finalize_events.append(('oracle', 'Resolved', {'id': cid, 'outcome': expected_outcome, 'reason': expected_reason}))
    eth.add_tx(ORACLE_ADDR, finalize_events)

    if claim_bond:
        eth.add_tx(ORACLE_ADDR, [('oracle', 'BondClaimed', {'id': cid, 'disputer': DISPUTER, 'amount': str(DISPUTE_BOND)})])

    if expected_outcome == 'No':
        payout = 4 * 10**18 if override_payout is None else override_payout
        eth.add_tx(MARKET_ADDR, [('market', 'Claimed', {'caseId': cid, 'trader': TRADER_2, 'amount': str(payout)})])
    elif expected_outcome == 'Yes':
        payout = 4 * 10**18 if override_payout is None else override_payout
        eth.add_tx(MARKET_ADDR, [('market', 'Claimed', {'caseId': cid, 'trader': TRADER_1, 'amount': str(payout)})])
    else:
        eth.add_tx(MARKET_ADDR, [('market', 'Claimed', {'caseId': cid, 'trader': TRADER_1, 'amount': str(3 * 10**18)})])
        eth.add_tx(MARKET_ADDR, [('market', 'Claimed', {'caseId': cid, 'trader': TRADER_2, 'amount': str(1 * 10**18)})])

    return {
        'transcript_json': transcript_json,
        'attestation': attestation,
        'evidence_b64': evidence_b64,
        'evidence_hash': evidence_hash,
        'jurors': jurors,
    }


class MirrorAndValidationTests(unittest.TestCase):

    def test_valid_full_disputed_case(self):
        eth = FakeEth()
        setup_jurors(eth)
        fixtures = play_disputed_case(eth)
        bc = JuryChain(LINK, eth)
        mirror_all(bc, eth)

        bc.submit_transaction(make_tx(RELAYER, 'document', {
            'case_id': '1', 'kind': 'llm_transcript', 'content': fixtures['transcript_json'],
        }))
        bc.submit_transaction(make_tx(RELAYER, 'document', {
            'case_id': '1', 'kind': 'dispute_evidence', 'content': fixtures['evidence_b64'],
        }))
        bc.mine()

        self.assertTrue(bc.verify_chain(bc.chain))
        st = bc.state()
        self.assertEqual(len(st.jurors), 13)
        ev = st.evaluate_case('1', eth)
        self.assertTrue(ev['agrees'])
        for name in ('draw', 'votes', 'result', 'bond', 'payouts'):
            self.assertEqual(ev['checks'][name]['status'], 'ok', name)
        self.assertIn('llm_transcript', st.cases['1']['documents'])
        self.assertIn('dispute_evidence', st.cases['1']['documents'])

    def test_forged_event_records_rejected(self):
        eth = FakeEth()
        _, bn, bh, logs = eth.add_tx(REGISTRY_ADDR, [(
            'registry', 'JurorRegistered',
            {'wallet': JUROR_ADDRS[0], 'identityCommitment': fixed_bytes32('j0')},
        )])
        valid_tx = build_event_tx(eth, logs[0])

        # Forged arg
        bad_arg = copy.deepcopy(valid_tx['body']['data'])
        bad_arg['args']['wallet'] = JUROR_ADDRS[1]
        bc = JuryChain(LINK, eth)
        with self.assertRaisesRegex(LedgerError, 'do not match Ethereum log'):
            bc.submit_transaction(make_tx(RELAYER, 'event', bad_arg))

        # Wrong contract address (claims oracle emitted JurorRegistered -> unknown event for oracle)
        bad_contract = copy.deepcopy(valid_tx['body']['data'])
        bad_contract['contract'] = 'oracle'
        with self.assertRaisesRegex(LedgerError, 'Unknown contract event'):
            bc.submit_transaction(make_tx(RELAYER, 'event', bad_contract))

        # Wrong log index
        bad_index = copy.deepcopy(valid_tx['body']['data'])
        bad_index['log_index'] = 5
        with self.assertRaisesRegex(LedgerError, 'Matching log not found'):
            bc.submit_transaction(make_tx(RELAYER, 'event', bad_index))

        # Wrong block hash
        bad_bh = copy.deepcopy(valid_tx['body']['data'])
        bad_bh['eth_block_hash'] = fixed_bytes32('wrong-block-hash')
        with self.assertRaisesRegex(LedgerError, 'block hash does not match'):
            bc.submit_transaction(make_tx(RELAYER, 'event', bad_bh))

        # Log from an unlinked contract address
        _, _, _, other_logs = eth.add_tx(OTHER_ADDR, [{
            'address': OTHER_ADDR,
            'topics': encode_event_log('registry', 'JurorRegistered', {
                'wallet': JUROR_ADDRS[1], 'identityCommitment': fixed_bytes32('j1'),
            })['topics'],
            'data': '0x',
        }])
        wrong_addr_data = {
            'contract': 'registry',
            'event': 'JurorRegistered',
            'eth_block': hex_to_int(other_logs[0]['blockNumber']),
            'eth_block_hash': other_logs[0]['blockHash'],
            'tx_hash': other_logs[0]['transactionHash'],
            'log_index': 0,
            'args': {'wallet': JUROR_ADDRS[1], 'identityCommitment': fixed_bytes32('j1')},
            'extra': {},
        }
        bc.submit_transaction(valid_tx)
        with self.assertRaisesRegex(LedgerError, 'does not match a linked contract'):
            bc.submit_transaction(make_tx(RELAYER, 'event', wrong_addr_data))

    def test_failed_tx_rejected(self):
        eth = FakeEth()
        _, bn, bh, logs = eth.add_tx(REGISTRY_ADDR, [(
            'registry', 'JurorRegistered',
            {'wallet': JUROR_ADDRS[0], 'identityCommitment': fixed_bytes32('fail-j0')},
        )], status=0)
        tx = build_event_tx(eth, logs[0])
        bc = JuryChain(LINK, eth)
        with self.assertRaisesRegex(LedgerError, 'failed'):
            bc.submit_transaction(tx)

    def test_gap_duplicate_and_out_of_order_rejected(self):
        eth = FakeEth()
        _, _, _, logs0 = eth.add_tx(REGISTRY_ADDR, [('registry', 'JurorRegistered', {'wallet': JUROR_ADDRS[0], 'identityCommitment': fixed_bytes32('g0')})])
        _, _, _, logs1 = eth.add_tx(REGISTRY_ADDR, [('registry', 'JurorRegistered', {'wallet': JUROR_ADDRS[1], 'identityCommitment': fixed_bytes32('g1')})])
        _, _, _, logs2 = eth.add_tx(REGISTRY_ADDR, [('registry', 'JurorRegistered', {'wallet': JUROR_ADDRS[2], 'identityCommitment': fixed_bytes32('g2')})])

        tx0 = build_event_tx(eth, logs0[0])
        tx1 = build_event_tx(eth, logs1[0])
        tx2 = build_event_tx(eth, logs2[0])

        bc = JuryChain(LINK, eth)
        # Skipping the very first event
        with self.assertRaisesRegex(LedgerError, 'Skipped'):
            bc.submit_transaction(tx1)

        bc.submit_transaction(tx0)
        # Duplicate
        with self.assertRaisesRegex(LedgerError, 'out of order or duplicate'):
            bc.submit_transaction(tx0)
        # Gap between tx0 and tx2
        with self.assertRaisesRegex(LedgerError, 'Skipped'):
            bc.submit_transaction(tx2)

        bc.submit_transaction(tx1)
        bc.mine()
        # Out of order (earlier than last mirrored)
        with self.assertRaisesRegex(LedgerError, 'out of order or duplicate'):
            bc.submit_transaction(tx0)
        bc.submit_transaction(tx2)
        bc.mine()
        self.assertTrue(bc.verify_chain(bc.chain))

    def test_unknown_events_ignored_by_gap_rule(self):
        eth = FakeEth()
        _, _, _, logs0 = eth.add_tx(REGISTRY_ADDR, [('registry', 'JurorRegistered', {'wallet': JUROR_ADDRS[0], 'identityCommitment': fixed_bytes32('u0')})])
        # Unknown topic 0 emitted by the linked oracle contract, plus a log from an unrelated contract.
        eth.add_tx(ORACLE_ADDR, [{'address': ORACLE_ADDR, 'topics': [fixed_bytes32('UnknownEvent()')], 'data': '0x'}])
        eth.add_tx(OTHER_ADDR, [{'address': OTHER_ADDR, 'topics': [fixed_bytes32('Other()')], 'data': '0x'}])
        _, _, _, logs1 = eth.add_tx(REGISTRY_ADDR, [('registry', 'JurorRegistered', {'wallet': JUROR_ADDRS[1], 'identityCommitment': fixed_bytes32('u1')})])

        bc = JuryChain(LINK, eth)
        bc.submit_transaction(build_event_tx(eth, logs0[0]))
        bc.submit_transaction(build_event_tx(eth, logs1[0]))
        bc.mine()
        self.assertTrue(bc.verify_chain(bc.chain))
        self.assertEqual(len(bc.state().jurors), 2)

    def test_extra_mismatch_rejected_and_wrapper_call_empty_extra(self):
        eth = FakeEth()
        calldata = encode_calldata(
            'createCase(string,string,uint256,uint32)',
            ['string', 'string', 'uint256', 'uint32'],
            ['Will it rain?', 'Official gauge >= 25 mm.', 1700001000, 3600],
        )
        _, _, _, logs = eth.add_tx(ORACLE_ADDR, [('oracle', 'CaseCreated', {'id': '1', 'creator': ORGANIZER})], calldata=calldata)
        valid_tx = build_event_tx(eth, logs[0])
        bad_data = copy.deepcopy(valid_tx['body']['data'])
        bad_data['extra']['question'] = 'Tampered question?'
        bc = JuryChain(LINK, eth)
        with self.assertRaisesRegex(LedgerError, 'Extra fields do not match'):
            bc.submit_transaction(make_tx(RELAYER, 'event', bad_data))

        bc.submit_transaction(valid_tx)
        # Call sent to a wrapper contract (tx.to != oracle): extra must be {}.
        _, _, _, wrap_logs = eth.add_tx(OTHER_ADDR, [('oracle', 'CaseCreated', {'id': '2', 'creator': OTHER_ADDR})], calldata=calldata)
        wrap_tx = build_event_tx(eth, wrap_logs[0])
        self.assertEqual(wrap_tx['body']['data']['extra'], {})
        bc.submit_transaction(wrap_tx)
        bc.mine()
        self.assertTrue(bc.verify_chain(bc.chain))


class IndependentChecksTests(unittest.TestCase):

    def test_draw_mismatch_flagged(self):
        eth = FakeEth()
        setup_jurors(eth)
        # Pass an intentionally wrong jury list.
        play_disputed_case(eth, override_draw=JUROR_ADDRS[:10])
        bc = JuryChain(LINK, eth)
        mirror_all(bc, eth)
        ev = bc.state().evaluate_case('1', eth)
        self.assertEqual(ev['checks']['draw']['status'], 'mismatch')
        self.assertFalse(ev['agrees'])

    def test_sealed_vote_mismatch_flagged(self):
        eth = FakeEth()
        setup_jurors(eth)
        play_disputed_case(eth, bad_seal_index=3)
        bc = JuryChain(LINK, eth)
        mirror_all(bc, eth)
        ev = bc.state().evaluate_case('1', eth)
        self.assertEqual(ev['checks']['votes']['status'], 'mismatch')
        self.assertFalse(ev['agrees'])

        # A reveal whose salt is not in the transaction data cannot be verified,
        # so the check must not claim ok.
        eth2 = FakeEth()
        setup_jurors(eth2)
        play_disputed_case(eth2)
        bc2 = JuryChain(LINK, eth2)
        mirror_all(bc2, eth2)
        state = bc2.state()
        self.assertEqual(state.evaluate_case('1', eth2)['checks']['votes']['status'], 'ok')
        reveal = next(step for step in state.cases['1']['steps'] if step['event'] == 'VoteRevealed')
        reveal['extra'].pop('salt')
        votes = state.evaluate_case('1', eth2)['checks']['votes']
        self.assertEqual(votes['status'], 'not checked')
        self.assertIn('lack the sealed vote or salt', votes['reason'])

    def test_result_all_reasons_and_disagreement(self):
        eth = FakeEth()
        setup_jurors(eth)

        # Case 1: NoProposal -> Unresolved
        eth.add_tx(ORACLE_ADDR, [('oracle', 'CaseCreated', {'id': '1', 'creator': ORGANIZER})])
        eth.add_tx(ORACLE_ADDR, [('oracle', 'Resolved', {'id': '1', 'outcome': 'Unresolved', 'reason': 'NoProposal'})])

        # Case 2: LLMUnchallenged -> Yes
        eth.add_tx(ORACLE_ADDR, [('oracle', 'CaseCreated', {'id': '2', 'creator': ORGANIZER})])
        _, att2 = make_transcript(2, 'YES', 95)
        eth.add_tx(ORACLE_ADDR, [('oracle', 'LLMProposed', {'id': '2', 'answer': 'Yes', 'confidence': '95', 'attestation': att2, 'signer': RESOLVER})])
        eth.add_tx(ORACLE_ADDR, [('oracle', 'Resolved', {'id': '2', 'outcome': 'Yes', 'reason': 'LLMUnchallenged'})])

        # Case 3: Escalated + InsufficientReveals -> Unresolved
        eth.add_tx(ORACLE_ADDR, [('oracle', 'CaseCreated', {'id': '3', 'creator': ORGANIZER})])
        _, att3 = make_transcript(3, 'UNRESOLVED', 55)
        db3 = eth.block_number() + 2
        eth.add_tx(ORACLE_ADDR, [
            ('oracle', 'LLMProposed', {'id': '3', 'answer': 'Unresolved', 'confidence': '55', 'attestation': att3, 'signer': RESOLVER}),
            ('oracle', 'Escalated', {'id': '3'}),
            ('oracle', 'JuryDrawPending', {'id': '3', 'drawBlock': str(db3)}),
        ])
        b3 = eth.mine_empty_block()
        j3 = compute_jury_draw(JUROR_ADDRS, 13, b3['hash'], 3)
        eth.add_tx(ORACLE_ADDR, [('oracle', 'JurorsDrawn', {'id': '3', 'jurors': j3})])
        # Only 3 reveals in panel 1 -> InsufficientReveals
        for idx in range(3):
            salt = fixed_bytes32(f'c3-{idx}')
            seal = compute_vote_commitment(CHAIN_ID, ORACLE_ADDR, 3, 1, j3[idx], 'Yes', salt)
            eth.add_tx(ORACLE_ADDR, [('oracle', 'VoteCommitted', {'id': '3', 'voter': j3[idx], 'panel': '1'})],
                       calldata=encode_calldata('commitVote(uint256,bytes32)', ['uint256', 'bytes32'], [3, seal]))
            eth.add_tx(ORACLE_ADDR, [('oracle', 'VoteRevealed', {'id': '3', 'voter': j3[idx], 'panel': '1', 'answer': 'Yes'})],
                       calldata=encode_calldata('revealVote(uint256,uint8,bytes32)', ['uint256', 'uint8', 'bytes32'], [3, 1, salt]))
        eth.add_tx(ORACLE_ADDR, [('oracle', 'Resolved', {'id': '3', 'outcome': 'Unresolved', 'reason': 'InsufficientReveals'})])

        # Case 4: Disputed + NoPanelAgreement -> keeps LLM answer (Yes), bond forfeited
        play_disputed_case(
            eth, case_id=4, llm_answer='Yes',
            votes=['No', 'No', 'No', 'Yes', 'Yes', 'No', 'No', 'No', 'Yes', 'Yes'],
            expected_outcome='Yes', expected_reason='NoPanelAgreement',
            claim_bond=False, forfeit_bond=True,
        )

        # Case 5: Disputed + PanelAgreement(Unresolved) -> overrides Yes, bond refundable & claimed
        play_disputed_case(
            eth, case_id=5, llm_answer='Yes',
            votes=['Unresolved'] * 4 + ['Yes'] + ['Unresolved'] * 4 + ['No'],
            expected_outcome='Unresolved', expected_reason='PanelAgreement',
            claim_bond=True, forfeit_bond=False,
        )

        # Case 6: Contract reports wrong outcome (disagreement!)
        eth.add_tx(ORACLE_ADDR, [('oracle', 'CaseCreated', {'id': '6', 'creator': ORGANIZER})])
        _, att6 = make_transcript(6, 'YES', 95)
        eth.add_tx(ORACLE_ADDR, [('oracle', 'LLMProposed', {'id': '6', 'answer': 'Yes', 'confidence': '95', 'attestation': att6, 'signer': RESOLVER})])
        eth.add_tx(ORACLE_ADDR, [('oracle', 'Resolved', {'id': '6', 'outcome': 'No', 'reason': 'LLMUnchallenged'})])

        bc = JuryChain(LINK, eth)
        mirror_all(bc, eth)
        st = bc.state()
        for cid in ('1', '2', '3', '4', '5'):
            ev = st.evaluate_case(cid, eth)
            self.assertEqual(ev['checks']['result']['status'], 'ok', cid)
            self.assertTrue(ev['agrees'], cid)
        ev6 = st.evaluate_case('6', eth)
        self.assertEqual(ev6['checks']['result']['status'], 'mismatch')
        self.assertFalse(ev6['agrees'])

    def test_bond_and_payout_mismatches_flagged(self):
        # Failed dispute missing BondForfeited
        eth1 = FakeEth()
        setup_jurors(eth1)
        play_disputed_case(
            eth1, case_id=1, llm_answer='Yes',
            votes=['Yes'] * 5 + ['Yes'] * 5,
            expected_outcome='Yes', expected_reason='PanelAgreement',
            claim_bond=False, forfeit_bond=False,
        )
        bc1 = JuryChain(LINK, eth1)
        mirror_all(bc1, eth1)
        ev1 = bc1.state().evaluate_case('1', eth1)
        self.assertEqual(ev1['checks']['bond']['status'], 'mismatch')
        self.assertFalse(ev1['agrees'])

        # Wrong market payout amount
        eth2 = FakeEth()
        setup_jurors(eth2)
        play_disputed_case(eth2, case_id=1, override_payout=12345)
        bc2 = JuryChain(LINK, eth2)
        mirror_all(bc2, eth2)
        ev2 = bc2.state().evaluate_case('1', eth2)
        self.assertEqual(ev2['checks']['payouts']['status'], 'mismatch')
        self.assertFalse(ev2['agrees'])

        # Zero winning pool -> refund own stake
        eth3 = FakeEth()
        eth3.add_tx(ORACLE_ADDR, [('oracle', 'CaseCreated', {'id': '1', 'creator': ORGANIZER})])
        eth3.add_tx(MARKET_ADDR, [('market', 'Bought', {'caseId': '1', 'trader': TRADER_1, 'side': 'Yes', 'amount': str(2 * 10**18)})])
        _, att = make_transcript(1, 'NO', 90)
        eth3.add_tx(ORACLE_ADDR, [('oracle', 'LLMProposed', {'id': '1', 'answer': 'No', 'confidence': '90', 'attestation': att, 'signer': RESOLVER})])
        eth3.add_tx(ORACLE_ADDR, [('oracle', 'Resolved', {'id': '1', 'outcome': 'No', 'reason': 'LLMUnchallenged'})])
        eth3.add_tx(MARKET_ADDR, [('market', 'Claimed', {'caseId': '1', 'trader': TRADER_1, 'amount': str(2 * 10**18)})])
        bc3 = JuryChain(LINK, eth3)
        mirror_all(bc3, eth3)
        ev3 = bc3.state().evaluate_case('1', eth3)
        self.assertEqual(ev3['checks']['payouts']['status'], 'ok')


class DocumentArchiveTests(unittest.TestCase):

    def test_transcript_and_evidence_validation(self):
        eth = FakeEth()
        setup_jurors(eth)
        fixtures = play_disputed_case(eth)
        bc = JuryChain(LINK, eth)

        # Document before its event is mirrored must be rejected on ledger submit.
        with self.assertRaisesRegex(LedgerError, 'not been mirrored'):
            bc.submit_transaction(make_tx(RELAYER, 'document', {
                'case_id': '1', 'kind': 'llm_transcript', 'content': fixtures['transcript_json'],
            }))

        mirror_all(bc, eth)

        # Tampered transcript (rationale changed without updating transcriptHash)
        tampered = json.loads(fixtures['transcript_json'])
        tampered['decision']['rationale'] = 'Tampered rationale.'
        with self.assertRaisesRegex(LedgerError, 'Transcript hash does not match'):
            bc.submit_transaction(make_tx(RELAYER, 'document', {
                'case_id': '1', 'kind': 'llm_transcript', 'content': json.dumps(tampered),
            }))

        # Self-consistent transcript with different content -> attestation does not match on-chain LLMProposed
        other_transcript, _ = make_transcript(1, answer='NO', confidence=99)
        with self.assertRaisesRegex(LedgerError, 'attestation does not match'):
            bc.submit_transaction(make_tx(RELAYER, 'document', {
                'case_id': '1', 'kind': 'llm_transcript', 'content': other_transcript,
            }))

        # Wrong dispute evidence bytes
        wrong_b64 = base64.b64encode(b'not the real evidence').decode('ascii')
        with self.assertRaisesRegex(LedgerError, 'SHA-256 does not match'):
            bc.submit_transaction(make_tx(RELAYER, 'document', {
                'case_id': '1', 'kind': 'dispute_evidence', 'content': wrong_b64,
            }))

        # Valid transcript and evidence accepted; duplicates rejected.
        bc.submit_transaction(make_tx(RELAYER, 'document', {
            'case_id': '1', 'kind': 'llm_transcript', 'content': fixtures['transcript_json'],
        }))
        bc.submit_transaction(make_tx(RELAYER, 'document', {
            'case_id': '1', 'kind': 'dispute_evidence', 'content': fixtures['evidence_b64'],
        }))
        with self.assertRaisesRegex(LedgerError, 'already archived'):
            bc.submit_transaction(make_tx(RELAYER, 'document', {
                'case_id': '1', 'kind': 'llm_transcript', 'content': fixtures['transcript_json'],
            }))
        bc.mine()
        self.assertTrue(bc.verify_chain(bc.chain))

        # A longer valid chain with the same events but without the archived documents is refused.
        no_docs = JuryChain(LINK, eth, 'no-docs')
        mirror_all(no_docs, eth)
        while len(no_docs.chain) <= len(bc.chain):
            no_docs.mine()
        self.assertTrue(bc.verify_chain(no_docs.chain))
        self.assertFalse(bc.adopt_better_chain([no_docs.chain]))
        self.assertIn('llm_transcript', bc.state().cases['1']['documents'])

    def test_real_case_2_transcript_canonical_json(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(repo_root, 'resolver', 'out', 'case-2.json')
        if not os.path.exists(path):
            self.skipTest('resolver/out/case-2.json not present')
        with open(path, encoding='utf-8') as f:
            doc = json.load(f)
        non_core = {'transcriptHash', 'attestation', 'reportURI', 'recordedAt', 'signer', 'signature'}
        core = {k: v for k, v in doc.items() if k not in non_core}
        recomputed = '0x' + sha256_bytes_hex(canonical_json(core).encode('utf-8'))
        self.assertEqual(recomputed, doc['transcriptHash'])
        recomputed_att = compute_attestation(doc['modelId'], doc['promptHash'], doc['evidenceDigest'], doc['transcriptHash'])
        self.assertEqual(recomputed_att, doc['attestation'])


class ChainPoWAndConsensusTests(unittest.TestCase):

    def test_pow_tamper_genesis_link_and_signatures(self):
        eth = FakeEth()
        setup_jurors(eth, count=2)
        bc = JuryChain(LINK, eth)
        mirror_all(bc, eth)

        # Proof of work
        self.assertTrue(bc.block_digest(bc.chain[1]).startswith('0' * POW_DIFFICULTY))
        bad_nonce = copy.deepcopy(bc.chain)
        while bc.meets_target(bad_nonce[1]):
            bad_nonce[1]['nonce'] += 1
        self.assertFalse(bc.verify_chain(bad_nonce))

        # Tampered tx
        tampered = copy.deepcopy(bc.chain)
        tampered[1]['transactions'][0]['body']['data']['args']['wallet'] = JUROR_ADDRS[5]
        self.assertFalse(bc.verify_chain(tampered))

        # Different deployment link in genesis is invalid
        other_link = make_link(CHAIN_ID, 'ffffffffffffffffffffffffffffffff', REGISTRY_ADDR, ORACLE_ADDR, MARKET_ADDR)
        other_bc = JuryChain(other_link, eth)
        self.assertFalse(other_bc.verify_chain(bc.chain))

        # Bad signature and malformed tx rejected
        _, _, _, logs2 = eth.add_tx(REGISTRY_ADDR, [('registry', 'JurorRegistered', {'wallet': JUROR_ADDRS[2], 'identityCommitment': fixed_bytes32('j2')})])
        tx2 = build_event_tx(eth, logs2[0])
        forged_sig = copy.deepcopy(tx2)
        forged_sig['signature'] = '00' * 128
        with self.assertRaisesRegex(LedgerError, 'Invalid signature'):
            bc.submit_transaction(forged_sig)

        for malformed in ({}, {'body': {'type': 'event'}}, {'body': {'type': 'unknown', 'sender_public_key': RELAYER['public_key'], 'data': {}}, 'signature': ''}):
            with self.assertRaises(LedgerError):
                bc.submit_transaction(malformed)

    def test_consensus_adopts_longer_valid_and_rejects_forged(self):
        eth = FakeEth()
        setup_jurors(eth, count=3)

        node_a = JuryChain(LINK, eth, 'node-a')
        mirror_all(node_a, eth, wallet=RELAYER, mine=True)

        node_b = JuryChain(LINK, eth, 'node-b')
        self.assertTrue(node_b.adopt_better_chain([node_a.chain]))
        self.assertEqual(node_b.chain, node_a.chain)

        # Longer valid chain of reward-only blocks that drops the mirrored events is refused.
        empty = JuryChain(LINK, eth, 'node-c')
        for _ in range(len(node_a.chain)):
            empty.mine()
        self.assertTrue(node_b.verify_chain(empty.chain))
        self.assertFalse(node_b.adopt_better_chain([empty.chain]))
        self.assertEqual(node_b.chain, node_a.chain)

        # Longer chain with a forged record (even with valid proof of work) is refused.
        forged_chain = copy.deepcopy(node_a.chain)
        forged_chain.append({
            'block_number': 3,
            'timestamp': 1000,
            'transactions': [
                make_tx(RELAYER_2, 'event', {
                    'contract': 'registry',
                    'event': 'JurorRegistered',
                    'eth_block': 99,
                    'eth_block_hash': fixed_bytes32('fake-block'),
                    'tx_hash': fixed_bytes32('fake-tx'),
                    'log_index': 0,
                    'args': {'wallet': JUROR_ADDRS[9], 'identityCommitment': fixed_bytes32('fake-id')},
                    'extra': {},
                }),
                node_a.chain[1]['transactions'][-1],
            ],
            'nonce': 0,
            'previous_hash': node_a.block_digest(node_a.chain[-1]),
        })
        node_a.seal_block(forged_chain[-1])
        self.assertFalse(node_b.adopt_better_chain([forged_chain]))
        self.assertEqual(len(node_b.chain), 2)


class NodeApiAndCheckCliTests(unittest.TestCase):

    def _write_config(self, path, instance=INSTANCE):
        cfg = {
            'version': 1,
            'rpc': 'http://127.0.0.1:8545',
            'chainId': CHAIN_ID,
            'instance': instance,
            'contracts': {
                'registry': {'address': REGISTRY_ADDR, 'abi': []},
                'oracle': {'address': ORACLE_ADDR, 'abi': []},
                'market': {'address': MARKET_ADDR, 'abi': []},
            },
        }
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f)

    def test_node_routes_waiting_docs_cors_and_check_cli(self):
        eth = FakeEth()
        setup_jurors(eth)
        fixtures = play_disputed_case(eth)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, 'config.json')
            self._write_config(cfg_path, INSTANCE)
            node = LedgerNode(cfg_path, RELAYER, eth_factory=lambda _rpc: eth, follow=True)
            app = create_app(node)
            client = app.test_client()

            # Before mirroring: not synced
            st = client.get('/status').get_json()
            self.assertFalse(st['synced'])
            self.assertEqual(st['instance'], INSTANCE)

            # Document posted before events are mirrored -> 202 waiting
            r_wait = client.post('/documents/new', json={
                'instance': INSTANCE, 'case_id': '1', 'kind': 'llm_transcript', 'content': fixtures['transcript_json'],
            })
            self.assertEqual(r_wait.status_code, 202)
            self.assertEqual(r_wait.get_json()['status'], 'waiting')

            # Wrong instance -> 409
            r_inst = client.post('/documents/new', json={
                'instance': 'wrong-instance', 'case_id': '1', 'kind': 'llm_transcript', 'content': fixtures['transcript_json'],
            })
            self.assertEqual(r_inst.status_code, 409)

            # Bad kind -> 406
            r_bad = client.post('/documents/new', json={
                'instance': INSTANCE, 'case_id': '1', 'kind': 'other', 'content': 'abc',
            })
            self.assertEqual(r_bad.status_code, 406)

            # Follow and mine: mirrors all events AND submits the waiting transcript!
            node.follow_once()
            node.mine_if_pending()

            # Now post dispute evidence (event is already mirrored -> 201)
            r_ev = client.post('/documents/new', json={
                'instance': INSTANCE, 'case_id': 1, 'kind': 'dispute_evidence', 'content': fixtures['evidence_b64'],
            })
            self.assertEqual(r_ev.status_code, 201)
            node.mine_if_pending()

            # Status is now synced
            st2 = client.get('/status').get_json()
            self.assertTrue(st2['synced'])
            self.assertEqual(st2['waiting_documents'], 0)

            # Case detail and documents routes
            detail = client.get('/cases/1').get_json()
            self.assertTrue(detail['agrees'])
            self.assertIn('llm_transcript', detail['documents'])
            self.assertIn('dispute_evidence', detail['documents'])

            r_doc1 = client.get('/documents/1/llm_transcript')
            self.assertEqual(r_doc1.status_code, 200)
            self.assertEqual(r_doc1.get_json()['caseId'], 1)
            r_doc2 = client.get('/documents/1/dispute_evidence')
            self.assertEqual(r_doc2.status_code, 200)
            self.assertIn(b'Counter-evidence', r_doc2.data)

            # CORS checks
            r_cors_ok = client.get('/status', headers={'Origin': 'http://127.0.0.1:8000'})
            self.assertEqual(r_cors_ok.headers.get('Access-Control-Allow-Origin'), 'http://127.0.0.1:8000')
            r_cors_opt = client.options('/documents/new', headers={'Origin': 'http://localhost:8000'})
            self.assertEqual(r_cors_opt.status_code, 204)
            self.assertEqual(r_cors_opt.headers.get('Access-Control-Allow-Origin'), 'http://localhost:8000')
            r_cors_bad = client.get('/status', headers={'Origin': 'http://evil.example'})
            self.assertIsNone(r_cors_bad.headers.get('Access-Control-Allow-Origin'))
            r_cors_post_tx = client.post('/transactions/new', json={}, headers={'Origin': 'http://127.0.0.1:8000'})
            self.assertIsNone(r_cors_post_tx.headers.get('Access-Control-Allow-Origin'))
            # Browser requests from other sites cannot change the node; its own explorer can.
            r_csrf_reg = client.post('/nodes/register', data={'nodes': 'evil.example.com:80'},
                                     headers={'Origin': 'https://evil.example.com'})
            self.assertEqual(r_csrf_reg.status_code, 403)
            self.assertEqual(client.get('/mine', headers={'Sec-Fetch-Site': 'cross-site'}).status_code, 403)
            self.assertEqual(client.get('/nodes/resolve', headers={'Origin': 'null'}).status_code, 403)
            self.assertEqual(client.get('/mine', headers={'Sec-Fetch-Site': 'same-origin'}).status_code, 200)

            # Test check.py against the Flask test client (no network sockets)
            def fake_get(url, timeout=5):
                path = url.split('http://127.0.0.1:5001', 1)[1]
                resp = client.get(path)
                class _R:
                    status_code = resp.status_code
                    def json(self_inner):
                        return resp.get_json()
                    def raise_for_status(self_inner):
                        if self_inner.status_code >= 400:
                            raise RuntimeError(self_inner.status_code)
                return _R()

            buf = io.StringIO()
            rc = ledger_check.run_check('http://127.0.0.1:5001', wait_seconds=5, get=fake_get, sleeper=lambda _: None, out=buf)
            self.assertEqual(rc, 0)
            line = buf.getvalue().strip()
            self.assertIn('case 1: draw ok, votes ok, result ok (No, PanelAgreement), bond ok, payouts ok, transcript archived, evidence archived', line)

            # Config instance change resets chain and clears waiting documents
            self._write_config(cfg_path, 'fedcba9876543210fedcba9876543210')
            self.assertTrue(node.reload_config_if_needed())
            self.assertEqual(len(node.jury_chain.chain), 1)
            self.assertEqual(node.instance, 'fedcba9876543210fedcba9876543210')

    def test_two_node_consensus_and_five_demo_cases(self):
        eth = FakeEth()
        setup_jurors(eth)

        # Case 1: LLMUnchallenged (Yes), 2 trades, 1 winner claims
        eth.add_tx(ORACLE_ADDR, [('oracle', 'CaseCreated', {'id': '1', 'creator': ORGANIZER})],
                   calldata=encode_calldata('createCase(string,string,uint256,uint32)', ['string', 'string', 'uint256', 'uint32'],
                                            ['Did Station North record at least 25 mm?', 'Official gauge.', 1700000600, 3600]))
        eth.add_tx(MARKET_ADDR, [('market', 'Bought', {'caseId': '1', 'trader': TRADER_1, 'side': 'Yes', 'amount': str(2 * 10**18)})])
        eth.add_tx(MARKET_ADDR, [('market', 'Bought', {'caseId': '1', 'trader': TRADER_2, 'side': 'No', 'amount': str(1 * 10**18)})])
        t1, att1 = make_transcript(1, 'YES', 95)
        eth.add_tx(ORACLE_ADDR, [('oracle', 'LLMProposed', {'id': '1', 'answer': 'Yes', 'confidence': '95', 'attestation': att1, 'signer': RESOLVER})])
        eth.add_tx(ORACLE_ADDR, [('oracle', 'Resolved', {'id': '1', 'outcome': 'Yes', 'reason': 'LLMUnchallenged'})])
        eth.add_tx(MARKET_ADDR, [('market', 'Claimed', {'caseId': '1', 'trader': TRADER_1, 'amount': str(3 * 10**18)})])

        # Case 2: Disputed (failed), bond forfeited, Yes PanelAgreement
        f2 = play_disputed_case(
            eth, case_id=2, llm_answer='Yes',
            votes=['Yes'] * 5 + ['Yes'] * 4 + ['No'],
            expected_outcome='Yes', expected_reason='PanelAgreement',
            claim_bond=False, forfeit_bond=True,
        )

        # Case 3: Escalated, No PanelAgreement
        eth.add_tx(ORACLE_ADDR, [('oracle', 'CaseCreated', {'id': '3', 'creator': ORGANIZER})])
        eth.add_tx(MARKET_ADDR, [('market', 'Bought', {'caseId': '3', 'trader': TRADER_1, 'side': 'Yes', 'amount': str(1 * 10**18)})])
        eth.add_tx(MARKET_ADDR, [('market', 'Bought', {'caseId': '3', 'trader': TRADER_2, 'side': 'No', 'amount': str(2 * 10**18)})])
        t3, att3 = make_transcript(3, 'UNRESOLVED', 58)
        db3 = eth.block_number() + 2
        eth.add_tx(ORACLE_ADDR, [
            ('oracle', 'LLMProposed', {'id': '3', 'answer': 'Unresolved', 'confidence': '58', 'attestation': att3, 'signer': RESOLVER}),
            ('oracle', 'Escalated', {'id': '3'}),
            ('oracle', 'JuryDrawPending', {'id': '3', 'drawBlock': str(db3)}),
        ])
        b3 = eth.mine_empty_block()
        j3 = compute_jury_draw(JUROR_ADDRS, 13, b3['hash'], 3)
        eth.add_tx(ORACLE_ADDR, [('oracle', 'JurorsDrawn', {'id': '3', 'jurors': j3})])
        v3 = ['No', 'No', 'No', 'No', 'Yes', 'No', 'No', 'No', 'No', 'No']
        for idx, (voter, ans) in enumerate(zip(j3, v3)):
            panel = 1 if idx < 5 else 2
            salt = fixed_bytes32(f'c3-salt-{idx}')
            seal = compute_vote_commitment(CHAIN_ID, ORACLE_ADDR, 3, panel, voter, ans, salt)
            eth.add_tx(ORACLE_ADDR, [('oracle', 'VoteCommitted', {'id': '3', 'voter': voter, 'panel': str(panel)})],
                       calldata=encode_calldata('commitVote(uint256,bytes32)', ['uint256', 'bytes32'], [3, seal]))
            eth.add_tx(ORACLE_ADDR, [('oracle', 'VoteRevealed', {'id': '3', 'voter': voter, 'panel': str(panel), 'answer': ans})],
                       calldata=encode_calldata('revealVote(uint256,uint8,bytes32)', ['uint256', 'uint8', 'bytes32'], [3, ANSWER_TO_INT[ans], salt]))
        eth.add_tx(ORACLE_ADDR, [('oracle', 'Resolved', {'id': '3', 'outcome': 'No', 'reason': 'PanelAgreement'})])
        eth.add_tx(MARKET_ADDR, [('market', 'Claimed', {'caseId': '3', 'trader': TRADER_2, 'amount': str(3 * 10**18)})])

        # Case 4: Disputed (won), bond claimed, No PanelAgreement
        f4 = play_disputed_case(
            eth, case_id=4, llm_answer='Yes',
            votes=['No', 'No', 'No', 'No', 'Yes', 'No', 'No', 'No', 'No', 'Yes'],
            expected_outcome='No', expected_reason='PanelAgreement',
            claim_bond=True, forfeit_bond=False,
        )

        # Case 5: Escalated, NoPanelAgreement -> Unresolved refund
        eth.add_tx(ORACLE_ADDR, [('oracle', 'CaseCreated', {'id': '5', 'creator': ORGANIZER})])
        eth.add_tx(MARKET_ADDR, [('market', 'Bought', {'caseId': '5', 'trader': TRADER_1, 'side': 'Yes', 'amount': str(2 * 10**18)})])
        eth.add_tx(MARKET_ADDR, [('market', 'Bought', {'caseId': '5', 'trader': TRADER_2, 'side': 'No', 'amount': str(2 * 10**18)})])
        t5, att5 = make_transcript(5, 'UNRESOLVED', 60)
        db5 = eth.block_number() + 2
        eth.add_tx(ORACLE_ADDR, [
            ('oracle', 'LLMProposed', {'id': '5', 'answer': 'Unresolved', 'confidence': '60', 'attestation': att5, 'signer': RESOLVER}),
            ('oracle', 'Escalated', {'id': '5'}),
            ('oracle', 'JuryDrawPending', {'id': '5', 'drawBlock': str(db5)}),
        ])
        b5 = eth.mine_empty_block()
        j5 = compute_jury_draw(JUROR_ADDRS, 13, b5['hash'], 5)
        eth.add_tx(ORACLE_ADDR, [('oracle', 'JurorsDrawn', {'id': '5', 'jurors': j5})])
        v5 = ['Yes', 'Yes', 'Yes', 'Yes', 'No', 'Yes', 'Yes', 'No', 'No', 'No']
        for idx, (voter, ans) in enumerate(zip(j5, v5)):
            panel = 1 if idx < 5 else 2
            salt = fixed_bytes32(f'c5-salt-{idx}')
            seal = compute_vote_commitment(CHAIN_ID, ORACLE_ADDR, 5, panel, voter, ans, salt)
            eth.add_tx(ORACLE_ADDR, [('oracle', 'VoteCommitted', {'id': '5', 'voter': voter, 'panel': str(panel)})],
                       calldata=encode_calldata('commitVote(uint256,bytes32)', ['uint256', 'bytes32'], [5, seal]))
            eth.add_tx(ORACLE_ADDR, [('oracle', 'VoteRevealed', {'id': '5', 'voter': voter, 'panel': str(panel), 'answer': ans})],
                       calldata=encode_calldata('revealVote(uint256,uint8,bytes32)', ['uint256', 'uint8', 'bytes32'], [5, ANSWER_TO_INT[ans], salt]))
        eth.add_tx(ORACLE_ADDR, [('oracle', 'Resolved', {'id': '5', 'outcome': 'Unresolved', 'reason': 'NoPanelAgreement'})])
        eth.add_tx(MARKET_ADDR, [('market', 'Claimed', {'caseId': '5', 'trader': TRADER_1, 'amount': str(2 * 10**18)})])
        eth.add_tx(MARKET_ADDR, [('market', 'Claimed', {'caseId': '5', 'trader': TRADER_2, 'amount': str(2 * 10**18)})])

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, 'config.json')
            self._write_config(cfg_path, INSTANCE)

            node1 = LedgerNode(cfg_path, RELAYER, eth_factory=lambda _rpc: eth, follow=True)
            node2 = LedgerNode(cfg_path, RELAYER_2, eth_factory=lambda _rpc: eth, follow=False)
            c1 = create_app(node1).test_client()
            c2 = create_app(node2).test_client()

            node1.follow_once()
            node1.mine_if_pending()

            # Archive transcripts for cases 1-5 and evidence for cases 2 and 4 on node 1.
            for cid, content in (('1', t1), ('2', f2['transcript_json']), ('3', t3), ('4', f4['transcript_json']), ('5', t5)):
                r = c1.post('/documents/new', json={'instance': INSTANCE, 'case_id': cid, 'kind': 'llm_transcript', 'content': content})
                self.assertEqual(r.status_code, 201)
            for cid, content in (('2', f2['evidence_b64']), ('4', f4['evidence_b64'])):
                r = c1.post('/documents/new', json={'instance': INSTANCE, 'case_id': cid, 'kind': 'dispute_evidence', 'content': content})
                self.assertEqual(r.status_code, 201)
            node1.mine_if_pending()

            # Register node 1 on node 2 and resolve consensus (patching requests.get to hit c1).
            r_reg = c2.post('/nodes/register', data={'nodes': '127.0.0.1:5001'})
            self.assertEqual(r_reg.status_code, 200)

            import node as node_mod
            orig_get = node_mod.requests.get
            try:
                def mock_get(url, timeout=5, stream=False):
                    self.assertEqual(url, 'http://127.0.0.1:5001/chain')
                    self.assertTrue(stream)
                    resp = c1.get('/chain')
                    class _Resp:
                        status_code = resp.status_code
                        headers = {'Content-Length': str(len(resp.data))}
                        def iter_content(self_inner, chunk_size=1):
                            for i in range(0, len(resp.data), chunk_size):
                                yield resp.data[i:i + chunk_size]
                        def close(self_inner):
                            pass
                    return _Resp()
                node_mod.requests.get = mock_get
                r_res = c2.get('/nodes/resolve')
            finally:
                node_mod.requests.get = orig_get

            self.assertEqual(r_res.status_code, 200)
            self.assertEqual(r_res.get_json()['message'], 'Our chain was replaced')
            self.assertEqual(c2.get('/chain').get_json()['chain'], c1.get('/chain').get_json()['chain'])
            self.assertEqual(c2.get('/cases').get_json(), c1.get('/cases').get_json())

            # Run check.py against node 2 and verify all 5 cases pass.
            def fake_get(url, timeout=5):
                path = url.split('http://127.0.0.1:5002', 1)[1]
                resp = c2.get(path)
                class _R:
                    status_code = resp.status_code
                    def json(self_inner):
                        return resp.get_json()
                    def raise_for_status(self_inner):
                        if self_inner.status_code >= 400:
                            raise RuntimeError(self_inner.status_code)
                return _R()

            buf = io.StringIO()
            rc = ledger_check.run_check('http://127.0.0.1:5002', wait_seconds=5, get=fake_get, sleeper=lambda _: None, out=buf)
            self.assertEqual(rc, 0)
            lines = buf.getvalue().strip().splitlines()
            self.assertEqual(len(lines), 5)
            for line in lines:
                self.assertNotIn('mismatch', line)


class InputAndFailureTests(unittest.TestCase):
    """Cases found in review: odd input must be refused cleanly, and an unreachable
    Ethereum node must never be reported as a disagreement with the contract."""

    def test_case_id_only_plain_ascii_digits(self):
        for good in ('1', '42'):
            self.assertTrue(is_case_id(good))
        for bad in ('0', '01', '\u00b2', '\u0661', '1' * 5000, '', ' 1', 1):
            self.assertFalse(is_case_id(bad))

    def test_unreachable_draw_block_is_pending_not_mismatch(self):
        eth = FakeEth()
        setup_jurors(eth)
        play_disputed_case(eth)
        bc = JuryChain(LINK, eth)
        mirror_all(bc, eth)

        class NoBlocks:
            def __getattr__(self, name):
                return getattr(eth, name)

            def get_block(self, number):
                raise EthError('connection refused')

        ev = bc.state().evaluate_case('1', NoBlocks())
        self.assertEqual(ev['checks']['draw']['status'], 'pending')
        self.assertTrue(ev['agrees'])

    def test_transcript_signer_must_match_the_event(self):
        eth = FakeEth()
        setup_jurors(eth)
        fixtures = play_disputed_case(eth)
        bc = JuryChain(LINK, eth)
        mirror_all(bc, eth)
        doc = json.loads(fixtures['transcript_json'])
        doc['signer'] = '0x' + '11' * 20      # outside the hash, so only this check can catch it
        with self.assertRaisesRegex(LedgerError, 'signer does not match'):
            bc.submit_transaction(make_tx(RELAYER, 'document', {
                'case_id': '1', 'kind': 'llm_transcript', 'content': json.dumps(doc),
            }))

    def test_canonical_json_unpaired_surrogate_like_javascript(self):
        # JSON.stringify('\ud800') is "\ud800" written as an escape; a paired emoji stays as text.
        self.assertEqual(canonical_json('\ud800'), '"\\ud800"')
        self.assertEqual(canonical_json({'\ud800': 1, 'a': 2}), '{"a":2,"\\ud800":1}')
        self.assertEqual(canonical_json('\U0001F600'), '"\U0001F600"')

    def test_node_refuses_odd_input_with_4xx(self):
        eth = FakeEth()
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, 'config.json')
            NodeApiAndCheckCliTests._write_config(None, cfg_path, INSTANCE)
            node = LedgerNode(cfg_path, RELAYER, eth_factory=lambda _rpc: eth, follow=False)
            client = create_app(node).test_client()
            r = client.post('/documents/new', json={'instance': INSTANCE, 'case_id': '\u00b2',
                                                     'kind': 'llm_transcript', 'content': '{}'})
            self.assertEqual(r.status_code, 406)
            r = client.post('/nodes/register', json={'nodes': [1, 2]})
            self.assertEqual(r.status_code, 400)
            r = client.post('/nodes/register', json={'nodes': ['http://a.example/x:1']})
            self.assertEqual(r.status_code, 400)
            nested = '[' * 200000 + ']' * 200000
            r = client.post('/documents/new', json={'instance': INSTANCE, 'case_id': '1',
                                                     'kind': 'llm_transcript', 'content': nested})
            self.assertEqual(r.status_code, 406)
            r = client.post('/transactions/new', data=nested, content_type='application/json')
            self.assertEqual(r.status_code, 400)
            r = client.post('/transactions/new', data=b' ' * (3 * 1024 * 1024), content_type='application/json')
            self.assertEqual(r.status_code, 413)


if __name__ == '__main__':
    unittest.main()
