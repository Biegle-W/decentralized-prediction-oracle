"""Jury ledger: a proof of work chain linked to the Ethereum oracle contracts.

The design follows the concepts taught with the course's base blockchain code (hash linked
blocks, proof of work, signed transactions, a mining reward and longest valid chain
consensus); the implementation here is our own. Proof of work uses difficulty 3, every
chain is validated by a full replay, and a longer chain is adopted only if it keeps every
record this node already holds.

Each chain is bound by its genesis block to one deployment (chain_id, instance and the
three contract addresses). It stores two transaction types:

  event     a mirrored log from JurorRegistry, EventOracle or PredictionMarket, verified
            against the Ethereum node over JSON-RPC (receipt, log, order, no gaps, calldata)
  document  an off-chain file the contract stores only as a hash (an LLM resolver transcript
            or a dispute evidence file), verified against the mirrored on-chain hash

While replaying the chain, the ledger independently recomputes each case's jury draw,
sealed vote commitments, final outcome and reason, dispute bond settlement, and market
payouts, and reports whether the contract and the ledger agree.
"""
import base64
import itertools
import json
import math
import re
import time
from functools import lru_cache
from hashlib import sha256

from Crypto.Hash import SHA256
from Crypto.PublicKey import RSA
from Crypto.Signature import pkcs1_15

from eth import (
    ANSWERS,
    ANSWER_TO_INT,
    EVENTS_BY_KEY,
    EthError,
    abi_encode,
    canonical_json,
    compute_attestation,
    decode_event_extra,
    decode_event_log,
    hex_to_int,
    is_address,
    is_bytes32,
    keccak256,
    keccak256_hex,
)

REWARD_SENDER = 'The Blockchain'   # sender name written into every reward record
BLOCK_REWARD = 1                   # paid to the node that seals a block
POW_DIFFICULTY = 3                 # leading hex zeros a block digest must have
PANEL_SIZE = 5
JURY_SIZE = 10
CERTIFY = 4
DISPUTE_BOND = 100_000_000_000_000_000   # 0.1 ETH in wei

MAX_TRANSCRIPT_BYTES = 512 * 1024
MAX_EVIDENCE_BYTES = 64 * 1024
# Keys added outside the hashed core of a resolver transcript (see resolver/harness.mjs).
TRANSCRIPT_NON_CORE_KEYS = frozenset({
    'transcriptHash', 'attestation', 'reportURI', 'recordedAt', 'signer', 'signature',
})

BLOCK_KEYS = frozenset({'block_number', 'timestamp', 'transactions', 'nonce', 'previous_hash'})
EVENT_DATA_KEYS = frozenset({
    'contract', 'event', 'eth_block', 'eth_block_hash', 'tx_hash', 'log_index', 'args', 'extra',
})
DOC_DATA_KEYS = frozenset({'case_id', 'kind', 'content'})
TX_TYPES = ('event', 'document')
DOC_KINDS = ('llm_transcript', 'dispute_evidence')


class LedgerError(Exception):
    """Raised when a transaction or chain breaks a ledger validation rule."""


def sha256_bytes_hex(raw):
    return sha256(raw).hexdigest()


def sha256_hex(text):
    return sha256_bytes_hex(text.encode('utf-8'))


def short_fingerprint(public_key_hex):
    """Short readable id for a node's RSA public key."""
    return sha256_hex(public_key_hex)[:10]


def make_link(chain_id, instance, registry, oracle, market):
    """Builds and validates the deployment link embedded in the genesis block."""
    if type(chain_id) is not int or chain_id <= 0:
        raise LedgerError('Invalid chain_id in link')
    if not isinstance(instance, str) or not instance:
        raise LedgerError('Invalid instance in link')
    addrs = {}
    for name, raw in (('registry', registry), ('oracle', oracle), ('market', market)):
        if not isinstance(raw, str):
            raise LedgerError(f'Invalid {name} address')
        addr = raw.lower()
        if not is_address(addr):
            raise LedgerError(f'Invalid {name} address: {raw}')
        addrs[name] = addr
    if len(set(addrs.values())) != 3:
        raise LedgerError('Contract addresses in link must be distinct')
    return {
        'chain_id': chain_id,
        'instance': instance,
        'registry': addrs['registry'],
        'oracle': addrs['oracle'],
        'market': addrs['market'],
    }


def link_from_config(config):
    """Extracts a validated deployment link from web/config.json."""
    try:
        contracts = config['contracts']
        return make_link(
            config['chainId'],
            config['instance'],
            contracts['registry']['address'],
            contracts['oracle']['address'],
            contracts['market']['address'],
        )
    except (KeyError, TypeError) as exc:
        raise LedgerError(f'Malformed config: {exc}') from exc


def make_genesis(link):
    """Builds the deployment-bound genesis block (block 1)."""
    validated = make_link(
        link['chain_id'], link['instance'], link['registry'], link['oracle'], link['market']
    )
    return {
        'block_number': 1,
        'timestamp': 0,
        'transactions': [],
        'nonce': 0,
        'previous_hash': '00',
        'link': validated,
    }


def reward_tx(recipient):
    """Standard unsigned mining reward at the end of every mined block."""
    return {
        'body': {
            'type': 'reward',
            'sender_public_key': REWARD_SENDER,
            'data': {'recipient': recipient, 'amount': BLOCK_REWARD},
        },
        'signature': '',
    }


HEX_PAIRS = re.compile(r'(?:[0-9A-Fa-f]{2})*')


def _hex_to_bytes(text):
    """Strict hex decoding: whole byte pairs only, no spaces or prefixes."""
    if not HEX_PAIRS.fullmatch(text):
        raise ValueError('Not a hex string')
    return bytes.fromhex(text)


@lru_cache(maxsize=128)
def _sender_key(key_hex):
    """Loads a sender's public key from hex encoded DER. Private keys are refused."""
    key = RSA.import_key(_hex_to_bytes(key_hex))
    if key.has_private():
        raise ValueError('Private key not allowed as sender')
    return key


def tx_body(tx_type, sender_key_hex, data):
    """The signed part of a transaction, in deterministic key order."""
    return {
        'type': tx_type,
        'sender_public_key': sender_key_hex,
        'data': dict(sorted(data.items())),
    }


def sorted_json(value):
    """JSON text with object keys in sorted order, so equal values always give equal text."""
    return json.dumps(value, sort_keys=True)


def _body_digest(body):
    """SHA-256 object over the sorted key JSON of a transaction body."""
    return SHA256.new(sorted_json(body).encode('utf-8'))


def sign(body, private_key_hex):
    """Signs a transaction body with an RSA private key and returns the signature as hex."""
    signer = pkcs1_15.new(RSA.import_key(_hex_to_bytes(private_key_hex)))
    return signer.sign(_body_digest(body)).hex()


def verify_signature(body, signature):
    """True if signature is the sender's RSA signature over the body."""
    try:
        sender = body.get('sender_public_key')
        if not isinstance(signature, str) or not isinstance(sender, str):
            return False
        pkcs1_15.new(_sender_key(sender)).verify(_body_digest(body), _hex_to_bytes(signature))
    except (ValueError, TypeError):
        return False
    return True


def is_case_id(value):
    return isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,77}', value) is not None


def _reject_json_constant(token):
    raise ValueError(f'Unsupported JSON constant: {token}')


def validate_document_static(case_id, kind, content):
    """Checks format, size and self-consistency of a document before comparing to on-chain hashes.

    Returns a summary dict:
      llm_transcript:   {'sha256': '0x...', 'attestation': '0x...'}
      dispute_evidence: {'sha256': '0x...', 'raw_length': int}
    Raises LedgerError if the document can never be valid.
    """
    if not is_case_id(case_id):
        raise LedgerError('Invalid case_id')
    if kind not in DOC_KINDS:
        raise LedgerError('Unknown document kind')
    if not isinstance(content, str):
        raise LedgerError('Document content must be a string')

    if kind == 'llm_transcript':
        raw = content.encode('utf-8')
        if len(raw) > MAX_TRANSCRIPT_BYTES:
            raise LedgerError('Transcript exceeds 512 KiB limit')
        try:
            doc = json.loads(content, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError) as exc:
            raise LedgerError(f'Transcript is not valid JSON: {exc}') from exc
        if not isinstance(doc, dict):
            raise LedgerError('Transcript JSON must be an object')
        doc_case_id = doc.get('caseId')
        if type(doc_case_id) is not int or str(doc_case_id) != case_id:
            raise LedgerError('Transcript caseId does not match case_id')
        model_id = doc.get('modelId')
        prompt_hash = doc.get('promptHash')
        evidence_digest = doc.get('evidenceDigest')
        transcript_hash = doc.get('transcriptHash')
        if not isinstance(model_id, str) or not model_id:
            raise LedgerError('Transcript missing valid modelId')
        if not (is_bytes32(prompt_hash) and is_bytes32(evidence_digest) and is_bytes32(transcript_hash)):
            raise LedgerError('Transcript missing valid hashes')
        core = {k: v for k, v in doc.items() if k not in TRANSCRIPT_NON_CORE_KEYS}
        recomputed_hash = '0x' + sha256_bytes_hex(canonical_json(core).encode('utf-8'))
        if recomputed_hash != transcript_hash:
            raise LedgerError('Transcript hash does not match content')
        attestation = compute_attestation(model_id, prompt_hash, evidence_digest, transcript_hash)
        if 'attestation' in doc:
            if not isinstance(doc['attestation'], str) or doc['attestation'].lower() != attestation:
                raise LedgerError('Transcript attestation field is inconsistent')
        signer = doc.get('signer')
        if signer is not None and not (isinstance(signer, str) and re.fullmatch(r'0x[0-9a-fA-F]{40}', signer)):
            raise LedgerError('Transcript signer is not an address')
        return {'sha256': '0x' + sha256_bytes_hex(raw), 'attestation': attestation,
                'signer': signer.lower() if signer else None}

    # dispute_evidence
    if len(content) > 100 * 1024:
        raise LedgerError('Dispute evidence exceeds 64 KiB limit')
    try:
        raw = base64.b64decode(content.encode('ascii'), validate=True)
    except (ValueError, UnicodeEncodeError) as exc:
        raise LedgerError(f'Dispute evidence is not valid base64: {exc}') from exc
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise LedgerError('Dispute evidence exceeds 64 KiB limit')
    return {'sha256': '0x' + sha256_bytes_hex(raw), 'raw_length': len(raw)}


# ---- Independent recomputation helpers (matching src/*.sol) ----

def compute_jury_draw(juror_wallets, pool_size, block_hash, case_id):
    """Recomputes EventOracle._drawJurors in Python from the draw block hash and case id."""
    if pool_size < JURY_SIZE or len(juror_wallets) < pool_size:
        raise ValueError('Insufficient juror pool')
    seed = keccak256(abi_encode(['bytes32', 'uint256'], [block_hash, int(case_id)]))
    deck = {}
    drawn = []
    for i in range(JURY_SIZE):
        seed = keccak256(abi_encode(['bytes32', 'uint256'], [seed, i]))
        j = i + int.from_bytes(seed, 'big') % (pool_size - i)
        picked = deck.get(j, j)
        card_at_i = deck.get(i, i)
        deck[j] = card_at_i
        drawn.append(juror_wallets[picked])
    return drawn


def compute_vote_commitment(chain_id, oracle_address, case_id, panel, voter, answer, salt):
    """Recomputes EventOracle.computeCommitment in Python."""
    answer_code = ANSWER_TO_INT[answer] if isinstance(answer, str) else answer
    encoded = abi_encode(
        ['uint256', 'address', 'uint256', 'uint8', 'address', 'uint8', 'bytes32'],
        [int(chain_id), oracle_address, int(case_id), int(panel), voter, answer_code, salt],
    )
    return keccak256_hex(encoded)


def compute_expected_result(case):
    """Recomputes EventOracle.finalize / _decideByPanels for a case."""
    counts = [{a: 0 for a in ANSWERS}, {a: 0 for a in ANSWERS}]
    for rev in case['reveals']:
        p = int(rev['panel'])
        if p in (1, 2) and rev['answer'] in counts[p - 1]:
            counts[p - 1][rev['answer']] += 1

    if case['llm'] is None:
        return {'outcome': 'Unresolved', 'reason': 'NoProposal', 'panels': counts}
    if not case['escalated'] and case['dispute'] is None:
        return {'outcome': case['llm']['answer'], 'reason': 'LLMUnchallenged', 'panels': counts}

    for answer in ('Yes', 'No', 'Unresolved'):
        if counts[0][answer] >= CERTIFY and counts[1][answer] >= CERTIFY:
            return {'outcome': answer, 'reason': 'PanelAgreement', 'panels': counts}

    total1 = sum(counts[0].values())
    total2 = sum(counts[1].values())
    reason = 'InsufficientReveals' if (total1 < CERTIFY or total2 < CERTIFY) else 'NoPanelAgreement'
    return {'outcome': case['llm']['answer'], 'reason': reason, 'panels': counts}


def _validate_event_data_shape(d):
    if set(d) != EVENT_DATA_KEYS:
        raise LedgerError('Malformed event data keys')
    contract, event = d['contract'], d['event']
    if not isinstance(contract, str) or not isinstance(event, str):
        raise LedgerError('Malformed contract or event name')
    if (contract, event) not in EVENTS_BY_KEY:
        raise LedgerError('Unknown contract event')
    if type(d['eth_block']) is not int or d['eth_block'] < 0:
        raise LedgerError('Invalid eth_block')
    if type(d['log_index']) is not int or d['log_index'] < 0:
        raise LedgerError('Invalid log_index')
    if not is_bytes32(d['eth_block_hash']) or not is_bytes32(d['tx_hash']):
        raise LedgerError('Invalid block hash or tx hash')
    args = d['args']
    if not isinstance(args, dict):
        raise LedgerError('Event args must be an object')
    for k, v in args.items():
        if not isinstance(k, str):
            raise LedgerError('Event arg key must be string')
        if k == 'jurors' and event == 'JurorsDrawn':
            if not isinstance(v, list) or len(v) != JURY_SIZE or not all(isinstance(a, str) for a in v):
                raise LedgerError('JurorsDrawn jurors must be 10 address strings')
        elif not isinstance(v, str):
            raise LedgerError(f'Event arg {k} must be a string')
    extra = d['extra']
    if not isinstance(extra, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in extra.items()):
        raise LedgerError('Event extra must be a string map')


class State:
    """Replayed state of the linked contracts and archived off-chain documents."""

    def __init__(self, link):
        self.link = link
        self.jurors = []           # [{'wallet', 'identity_commitment', 'eth_block', 'ledger_block'}]
        self.cases = {}            # case_id (str) -> case dict
        self.last_pos = None       # (eth_block, log_index) of last mirrored event
        self.event_count = 0

    def _case(self, case_id):
        case = self.cases.get(case_id)
        if case is None:
            case = {
                'id': case_id,
                'creator': None,
                'question': None,
                'rules': None,
                'cutoff': None,
                'window': None,
                'llm': None,
                'escalated': False,
                'dispute': None,
                'jury_pool_size': None,
                'draw_block': None,
                'jurors': None,
                'panels': None,
                'commits': [],
                'reveals': [],
                'contract_result': None,
                'bond_claimed': [],
                'bond_forfeited': [],
                'buys': [],
                'claims': [],
                'documents': {},
                'steps': [],
            }
            self.cases[case_id] = case
        return case

    def apply(self, tx, height, eth):
        """Checks one transaction against every signature, Ethereum and document rule and applies it."""
        if not isinstance(tx, dict) or set(tx) != {'body', 'signature'} \
                or not isinstance(tx.get('body'), dict) or not isinstance(tx['body'].get('data'), dict):
            raise LedgerError('Malformed transaction')
        body, d = tx['body'], tx['body']['data']
        if set(body) != {'type', 'sender_public_key', 'data'}:
            raise LedgerError('Malformed transaction body')
        kind, sender = body['type'], body['sender_public_key']
        if kind not in TX_TYPES:
            raise LedgerError('Unknown transaction type')
        if not isinstance(sender, str) or not isinstance(tx.get('signature'), str):
            raise LedgerError('Malformed sender or signature')
        if not verify_signature(body, tx['signature']):
            raise LedgerError('Invalid signature')

        if kind == 'event':
            self._apply_event(d, height, eth)
        else:
            self._apply_document(d, height)

    def _apply_event(self, d, height, eth):
        _validate_event_data_shape(d)
        contract = d['contract']
        event = d['event']
        eth_block = d['eth_block']
        eth_block_hash = d['eth_block_hash']
        tx_hash = d['tx_hash']
        log_index = d['log_index']
        args = d['args']
        extra = d['extra']
        pos = (eth_block, log_index)

        if self.last_pos is not None and pos <= self.last_pos:
            raise LedgerError('Event is out of order or duplicate')

        # 3. Verify against the Ethereum receipt and canonical block.
        try:
            receipt = eth.get_receipt(tx_hash)
        except EthError as exc:
            raise LedgerError(f'Ethereum RPC error reading receipt: {exc}') from exc
        if not isinstance(receipt, dict):
            raise LedgerError('Transaction receipt not found on Ethereum')
        try:
            status = hex_to_int(receipt['status'])
            rec_block = hex_to_int(receipt['blockNumber'])
            rec_hash = receipt['blockHash'].lower()
        except (KeyError, ValueError, AttributeError) as exc:
            raise LedgerError(f'Malformed Ethereum receipt: {exc}') from exc
        if status != 1:
            raise LedgerError('Ethereum transaction failed (status != 1)')
        if rec_block != eth_block or rec_hash != eth_block_hash:
            raise LedgerError('Block number or block hash does not match receipt')

        try:
            block = eth.get_block(eth_block)
        except EthError as exc:
            raise LedgerError(f'Ethereum RPC error reading block: {exc}') from exc
        if not isinstance(block, dict) or str(block.get('hash', '')).lower() != eth_block_hash:
            raise LedgerError('Block hash does not match canonical Ethereum block')

        matched_log = None
        for log in receipt.get('logs') or []:
            try:
                if hex_to_int(log['logIndex']) == log_index:
                    matched_log = log
                    break
            except (KeyError, ValueError):
                continue
        if matched_log is None or matched_log.get('removed', False):
            raise LedgerError('Matching log not found in receipt')
        try:
            decoded = decode_event_log(matched_log, self.link)
        except ValueError as exc:
            raise LedgerError(f'Failed to decode Ethereum log: {exc}') from exc
        if decoded is None:
            raise LedgerError('Log address or topic 0 does not match a linked contract event')
        dec_contract, dec_event, dec_args = decoded
        if dec_contract != contract or dec_event != event or dec_args != args:
            raise LedgerError('Event contract, name or args do not match Ethereum log')

        # 4. No gap: no known-event log from the three contracts strictly between last_pos and pos.
        from_block = 0 if self.last_pos is None else self.last_pos[0]
        addrs = [self.link['registry'], self.link['oracle'], self.link['market']]
        try:
            range_logs = eth.get_logs(addrs, from_block, eth_block)
        except EthError as exc:
            raise LedgerError(f'Ethereum RPC error reading logs: {exc}') from exc
        for log in range_logs:
            if log.get('removed', False):
                continue
            try:
                if decode_event_log(log, self.link) is None:
                    continue
                other_pos = (hex_to_int(log['blockNumber']), hex_to_int(log['logIndex']))
            except (KeyError, ValueError):
                continue
            if self.last_pos is None:
                if other_pos < pos:
                    raise LedgerError('Skipped an earlier Ethereum event')
            elif self.last_pos < other_pos < pos:
                raise LedgerError('Skipped an Ethereum event (gap)')

        # 5. Verify extra against the transaction input.
        try:
            eth_tx = eth.get_transaction(tx_hash)
        except EthError as exc:
            raise LedgerError(f'Ethereum RPC error reading transaction: {exc}') from exc
        if not isinstance(eth_tx, dict):
            raise LedgerError('Ethereum transaction not found')
        expected_extra = decode_event_extra(event, eth_tx, self.link['oracle'])
        if extra != expected_extra:
            raise LedgerError('Extra fields do not match transaction calldata')

        self.last_pos = pos
        self.event_count += 1
        self._record_event(contract, event, eth_block, tx_hash, log_index, height, args, extra)

    def _record_event(self, contract, event, eth_block, tx_hash, log_index, height, args, extra):
        if contract == 'registry' and event == 'JurorRegistered':
            self.jurors.append({
                'wallet': args['wallet'],
                'identity_commitment': args['identityCommitment'],
                'eth_block': eth_block,
                'ledger_block': height,
            })
            return

        case_id = args.get('id') if 'id' in args else args.get('caseId')
        case = self._case(case_id)
        case['steps'].append({
            'contract': contract,
            'event': event,
            'eth_block': eth_block,
            'tx_hash': tx_hash,
            'log_index': log_index,
            'ledger_block': height,
            'args': args,
            'extra': extra,
        })

        if event == 'CaseCreated':
            case['creator'] = args['creator']
            if extra:
                case['question'] = extra.get('question')
                case['rules'] = extra.get('rules')
                case['cutoff'] = extra.get('cutoff')
                case['window'] = extra.get('window')
        elif event == 'LLMProposed':
            case['llm'] = {
                'answer': args['answer'],
                'confidence': int(args['confidence']),
                'attestation': args['attestation'],
                'signer': args['signer'],
                'eth_block': eth_block,
                'tx_hash': tx_hash,
                'ledger_block': height,
            }
        elif event == 'Escalated':
            case['escalated'] = True
        elif event == 'Disputed':
            case['dispute'] = {
                'disputer': args['disputer'],
                'evidence_hash': args['evidenceHash'],
                'eth_block': eth_block,
                'tx_hash': tx_hash,
                'ledger_block': height,
            }
        elif event == 'JuryDrawPending':
            if case['jury_pool_size'] is None:
                case['jury_pool_size'] = len(self.jurors)
            case['draw_block'] = int(args['drawBlock'])
        elif event == 'JurorsDrawn':
            jurors = list(args['jurors'])
            case['jurors'] = jurors
            case['panels'] = [jurors[:PANEL_SIZE], jurors[PANEL_SIZE:]]
        elif event == 'VoteCommitted':
            case['commits'].append({
                'voter': args['voter'],
                'panel': int(args['panel']),
                'sealed': extra.get('sealed'),
                'eth_block': eth_block,
                'tx_hash': tx_hash,
                'ledger_block': height,
            })
        elif event == 'VoteRevealed':
            case['reveals'].append({
                'voter': args['voter'],
                'panel': int(args['panel']),
                'answer': args['answer'],
                'salt': extra.get('salt'),
                'eth_block': eth_block,
                'tx_hash': tx_hash,
                'ledger_block': height,
            })
        elif event == 'Resolved':
            case['contract_result'] = {
                'outcome': args['outcome'],
                'reason': args['reason'],
                'eth_block': eth_block,
                'tx_hash': tx_hash,
                'ledger_block': height,
            }
        elif event == 'BondClaimed':
            case['bond_claimed'].append({
                'disputer': args['disputer'],
                'amount': args['amount'],
                'eth_block': eth_block,
                'tx_hash': tx_hash,
                'ledger_block': height,
            })
        elif event == 'BondForfeited':
            case['bond_forfeited'].append({
                'amount': args['amount'],
                'eth_block': eth_block,
                'tx_hash': tx_hash,
                'ledger_block': height,
            })
        elif event == 'Bought':
            case['buys'].append({
                'trader': args['trader'],
                'side': args['side'],
                'amount': args['amount'],
                'eth_block': eth_block,
                'tx_hash': tx_hash,
                'ledger_block': height,
            })
        elif event == 'Claimed':
            case['claims'].append({
                'trader': args['trader'],
                'amount': args['amount'],
                'eth_block': eth_block,
                'tx_hash': tx_hash,
                'ledger_block': height,
            })

    def _apply_document(self, d, height):
        if set(d) != DOC_DATA_KEYS:
            raise LedgerError('Malformed document data keys')
        case_id, kind, content = d['case_id'], d['kind'], d['content']
        info = validate_document_static(case_id, kind, content)
        case = self.cases.get(case_id)
        if case is None:
            raise LedgerError('Case has not been mirrored yet')
        if kind in case['documents']:
            raise LedgerError(f'Document {kind} already archived for case {case_id}')

        if kind == 'llm_transcript':
            if case['llm'] is None:
                raise LedgerError('LLMProposed has not been mirrored for this case yet')
            if info['attestation'] != case['llm']['attestation']:
                raise LedgerError('Transcript attestation does not match on-chain LLMProposed')
            signer = info.get('signer')
            if signer is not None and signer != case['llm']['signer']:
                raise LedgerError('Transcript signer does not match the signer in LLMProposed')
        else:
            if case['dispute'] is None:
                raise LedgerError('Disputed has not been mirrored for this case yet')
            if info['sha256'] != case['dispute']['evidence_hash']:
                raise LedgerError('Dispute evidence SHA-256 does not match on-chain evidenceHash')

        case['documents'][kind] = {
            'content': content,
            'ledger_block': height,
            'sha256': info['sha256'],
        }

    # ---- Independent checks (never reject records; report agreement or mismatch) ----

    def evaluate_case(self, case_id, eth):
        """Recomputes draw, votes, result, bond and payouts for one case."""
        case = self.cases[case_id]
        ledger_result = compute_expected_result(case)
        checks = {
            'draw': self._check_draw(case, eth),
            'votes': self._check_votes(case),
            'result': self._check_result(case, ledger_result),
            'bond': self._check_bond(case),
            'payouts': self._check_payouts(case),
        }
        agrees = all(c['status'] != 'mismatch' for c in checks.values())
        return {'checks': checks, 'agrees': agrees, 'ledger_result': ledger_result}

    def _check_draw(self, case, eth):
        if case['jurors'] is None:
            if case['contract_result'] is not None:
                if case['dispute'] is None and not case['escalated']:
                    return {'status': 'not checked', 'reason': 'No jury draw needed'}
                return {'status': 'not checked', 'reason': 'Finalized without a jury draw'}
            if case['draw_block'] is not None:
                return {'status': 'pending', 'reason': f'Draw booked for block {case["draw_block"]}'}
            return {'status': 'not checked', 'reason': 'No jury draw'}

        if case['draw_block'] is None or case['jury_pool_size'] is None or case['jury_pool_size'] < JURY_SIZE:
            return {'status': 'mismatch', 'reason': 'Missing draw block or juror pool too small'}
        try:
            block = eth.get_block(case['draw_block'])
        except EthError:
            return {'status': 'pending', 'reason': 'Could not read the draw block from Ethereum yet'}
        if not isinstance(block, dict) or not isinstance(block.get('hash'), str):
            return {'status': 'pending', 'reason': 'Draw block not available from Ethereum yet'}
        wallets = [j['wallet'] for j in self.jurors]
        try:
            expected = compute_jury_draw(wallets, case['jury_pool_size'], block['hash'].lower(), case['id'])
        except ValueError as exc:
            return {'status': 'mismatch', 'reason': str(exc)}
        if expected != case['jurors']:
            return {'status': 'mismatch', 'reason': 'Drawn jurors do not match block hash seed'}
        return {'status': 'ok', 'reason': f'10 jurors match block {case["draw_block"]} hash'}

    def _check_votes(self, case):
        if not case['commits'] and not case['reveals']:
            if case['jurors'] is not None and case['contract_result'] is None:
                return {'status': 'pending', 'reason': 'Waiting for juror votes'}
            return {'status': 'not checked', 'reason': 'No votes cast'}

        if case['jurors'] is None:
            return {'status': 'mismatch', 'reason': 'Votes recorded without a drawn jury'}

        panel_by_juror = {addr: (1 if i < PANEL_SIZE else 2) for i, addr in enumerate(case['jurors'])}
        committed = {}
        revealed = set()
        seals_checked = 0

        for step in case['steps']:
            ev = step['event']
            if ev == 'VoteCommitted':
                voter = step['args']['voter']
                panel = int(step['args']['panel'])
                if voter not in panel_by_juror:
                    return {'status': 'mismatch', 'reason': f'Commit from non-drawn voter {voter[:10]}'}
                if panel_by_juror[voter] != panel:
                    return {'status': 'mismatch', 'reason': f'Commit panel mismatch for {voter[:10]}'}
                if voter in committed:
                    return {'status': 'mismatch', 'reason': f'Duplicate commit by {voter[:10]}'}
                committed[voter] = {'panel': panel, 'sealed': step['extra'].get('sealed')}
            elif ev == 'VoteRevealed':
                voter = step['args']['voter']
                panel = int(step['args']['panel'])
                answer = step['args']['answer']
                salt = step['extra'].get('salt')
                if voter not in committed:
                    return {'status': 'mismatch', 'reason': f'Reveal without prior commit by {voter[:10]}'}
                if voter in revealed:
                    return {'status': 'mismatch', 'reason': f'Duplicate reveal by {voter[:10]}'}
                if committed[voter]['panel'] != panel:
                    return {'status': 'mismatch', 'reason': f'Reveal panel mismatch for {voter[:10]}'}
                sealed = committed[voter]['sealed']
                if sealed is not None and salt is not None:
                    expected_seal = compute_vote_commitment(
                        self.link['chain_id'], self.link['oracle'], case['id'], panel, voter, answer, salt
                    )
                    if expected_seal != sealed:
                        return {'status': 'mismatch', 'reason': f'Reveal does not match sealed vote for {voter[:10]}'}
                    seals_checked += 1
                revealed.add(voter)

        if case['contract_result'] is None and len(revealed) < len(committed):
            return {'status': 'pending', 'reason': f'{len(revealed)} of {len(committed)} commits revealed'}
        if seals_checked < len(revealed):
            # A vote sent through another contract leaves no sealed vote or salt in the
            # transaction data, so the seal cannot be recomputed here.
            missing = len(revealed) - seals_checked
            return {
                'status': 'not checked',
                'reason': f'{missing} of {len(revealed)} reveals lack the sealed vote or salt needed to verify them',
            }
        return {
            'status': 'ok',
            'reason': f'{len(revealed)} reveals checked ({seals_checked} seals verified)',
        }

    def _check_result(self, case, ledger_result):
        cr = case['contract_result']
        if cr is None:
            return {'status': 'pending', 'reason': 'Not finalized yet'}
        if cr['outcome'] == ledger_result['outcome'] and cr['reason'] == ledger_result['reason']:
            return {'status': 'ok', 'reason': f'{cr["outcome"]} ({cr["reason"]})'}
        return {
            'status': 'mismatch',
            'reason': (
                f'Expected {ledger_result["outcome"]} ({ledger_result["reason"]}), '
                f'contract gave {cr["outcome"]} ({cr["reason"]})'
            ),
        }

    def _check_bond(self, case):
        if case['dispute'] is None:
            if case['bond_claimed'] or case['bond_forfeited']:
                return {'status': 'mismatch', 'reason': 'Bond event on non-disputed case'}
            return {'status': 'not checked', 'reason': 'No dispute bond'}

        cr = case['contract_result']
        if cr is None:
            if case['bond_claimed'] or case['bond_forfeited']:
                return {'status': 'mismatch', 'reason': 'Bond settled before finalization'}
            return {'status': 'pending', 'reason': 'Bond pending finalization'}

        llm_answer = case['llm']['answer'] if case['llm'] else None
        refundable = (cr['reason'] == 'PanelAgreement' and cr['outcome'] != llm_answer)

        if refundable:
            if case['bond_forfeited']:
                return {'status': 'mismatch', 'reason': 'Bond forfeited despite winning dispute'}
            if not case['bond_claimed']:
                return {'status': 'pending', 'reason': 'Bond refundable, not claimed yet'}
            if len(case['bond_claimed']) != 1:
                return {'status': 'mismatch', 'reason': 'Bond claimed more than once'}
            bc = case['bond_claimed'][0]
            if bc['disputer'] != case['dispute']['disputer'] or int(bc['amount']) != DISPUTE_BOND:
                return {'status': 'mismatch', 'reason': 'Bond claim amount or disputer mismatch'}
            return {'status': 'ok', 'reason': 'Bond refunded to disputer (0.1 ETH)'}

        # Failed dispute: bond must be forfeited in the same transaction as Resolved.
        if case['bond_claimed']:
            return {'status': 'mismatch', 'reason': 'Bond claimed on failed dispute'}
        if len(case['bond_forfeited']) != 1:
            return {'status': 'mismatch', 'reason': 'Expected one BondForfeited event'}
        bf = case['bond_forfeited'][0]
        if int(bf['amount']) != DISPUTE_BOND or bf['tx_hash'] != cr['tx_hash']:
            return {'status': 'mismatch', 'reason': 'BondForfeited amount or finalize tx mismatch'}
        return {'status': 'ok', 'reason': 'Bond forfeited to juror fund (0.1 ETH)'}

    def _check_payouts(self, case):
        if not case['buys'] and not case['claims']:
            return {'status': 'not checked', 'reason': 'No market trades'}

        pools = {'Yes': 0, 'No': 0}
        stakes = {}
        resolved_outcome = None
        claims_checked = 0

        for step in case['steps']:
            ev = step['event']
            if ev == 'Bought':
                trader = step['args']['trader']
                side = step['args']['side']
                amount = int(step['args']['amount'])
                if side not in pools:
                    return {'status': 'mismatch', 'reason': f'Invalid trade side {side}'}
                pools[side] += amount
                pos = stakes.setdefault(trader, {'Yes': 0, 'No': 0})
                pos[side] += amount
            elif ev == 'Resolved':
                resolved_outcome = step['args']['outcome']
            elif ev == 'Claimed':
                if resolved_outcome is None:
                    return {'status': 'mismatch', 'reason': 'Market claim before case finalized'}
                trader = step['args']['trader']
                amount = int(step['args']['amount'])
                pos = stakes.get(trader, {'Yes': 0, 'No': 0})
                yes, no = pos['Yes'], pos['No']
                if resolved_outcome == 'Unresolved':
                    expected = yes + no
                else:
                    winning_pool = pools[resolved_outcome]
                    if winning_pool == 0:
                        expected = yes + no
                    else:
                        total = pools['Yes'] + pools['No']
                        stake = yes if resolved_outcome == 'Yes' else no
                        expected = (stake * total) // winning_pool
                if expected <= 0 or amount != expected:
                    return {
                        'status': 'mismatch',
                        'reason': f'Payout for {trader[:10]} was {amount}, expected {expected}',
                    }
                pos['Yes'] = 0
                pos['No'] = 0
                claims_checked += 1

        if claims_checked == 0:
            if case['contract_result'] is None:
                return {'status': 'pending', 'reason': 'Market not finalized yet'}
            return {'status': 'pending', 'reason': 'No payouts claimed yet'}
        return {'status': 'ok', 'reason': f'{claims_checked} payout(s) match market rules'}


def block_digest(block):
    """SHA-256 of the whole block, taken over its JSON text with sorted keys."""
    return sha256_hex(sorted_json(block))


def meets_target(block, difficulty=POW_DIFFICULTY):
    """Proof of work rule: the block digest must begin with `difficulty` hex zeros."""
    return block_digest(block).startswith('0' * difficulty)


def _is_plain_int(value):
    return type(value) is int


def _block_fields_ok(block, number):
    """Checks the keys and field types of one block that claims position `number`."""
    if not isinstance(block, dict) or set(block) != BLOCK_KEYS:
        return False
    if not _is_plain_int(block['block_number']) or block['block_number'] != number:
        return False
    stamp = block['timestamp']
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp):
        return False
    records = block['transactions']
    return _is_plain_int(block['nonce']) and isinstance(records, list) and len(records) > 0


def _records_ok(records):
    """A block holds signed records followed by exactly one standard reward record."""
    *signed, reward = records
    payout = reward['body']['data']
    if not isinstance(payout['recipient'], str) or not _is_plain_int(payout['amount']):
        return False
    if reward != reward_tx(payout['recipient']):
        return False
    return all(isinstance(tx, dict) and tx['body']['type'] != 'reward' for tx in signed)


class JuryChain:
    """The jury ledger chain: sealed blocks, a pending pool, full replay checks and consensus."""

    # Errors that mean a chain received from a peer is malformed or fails replay.
    BAD_CHAIN_ERRORS = (LedgerError, EthError, KeyError, TypeError, ValueError, AttributeError,
                        IndexError, RecursionError)

    block_digest = staticmethod(block_digest)
    meets_target = staticmethod(meets_target)

    def __init__(self, link, eth, node_id='node'):
        self.genesis = make_genesis(link)
        self.link = self.genesis['link']
        self.eth = eth
        self.node_id = node_id
        self.chain = [json.loads(json.dumps(self.genesis))]
        self.pending = []      # verified records waiting for the next block
        self.peers = set()     # host:port of other ledger nodes

    @property
    def next_height(self):
        """Number the next sealed block will carry (the genesis block is number 1)."""
        return 1 + len(self.chain)

    # ---- sealing blocks ----

    def seal_block(self, block):
        """Searches nonces from zero until the block meets the proof of work target."""
        for nonce in itertools.count():
            block['nonce'] = nonce
            if meets_target(block):
                return nonce

    def mine(self):
        """Seals every pending record plus this node's reward into a new block on the tip."""
        tip = self.chain[-1]
        sealed = {
            'block_number': self.next_height,
            'timestamp': time.time(),
            'transactions': [*self.pending, reward_tx(self.node_id)],
            'nonce': 0,
            'previous_hash': block_digest(tip),
        }
        self.seal_block(sealed)
        self.chain.append(sealed)
        self.pending = []
        return sealed

    # ---- replay ----

    def state(self, chain=None, include_pending=False):
        """Replays the chain (and optionally the pending pool) against Ethereum and returns State."""
        blocks = self.chain if chain is None else chain
        replay = State(self.link)
        for block in blocks[1:]:
            *signed, _reward = block['transactions']   # the last record is the reward
            for tx in signed:
                replay.apply(tx, block['block_number'], self.eth)
        if include_pending:
            for tx in self.pending:
                replay.apply(tx, len(blocks) + 1, self.eth)
        return replay

    def submit_transaction(self, tx):
        """Checks a signed event or document record on top of the pending pool and queues it."""
        height = self.next_height
        self.state(include_pending=True).apply(tx, height, self.eth)
        self.pending.append(tx)
        return height

    # ---- validation and consensus ----

    def verify_chain(self, chain):
        """Checks genesis, block fields, hash links, proof of work, rewards and every replayed record."""
        try:
            if not isinstance(chain, list) or not chain:
                return False
            if block_digest(chain[0]) != block_digest(self.genesis):
                return False
            for number, (parent, block) in enumerate(zip(chain, chain[1:]), start=2):
                if not _block_fields_ok(block, number):
                    return False
                if block['previous_hash'] != block_digest(parent) or not meets_target(block):
                    return False
                if not _records_ok(block['transactions']):
                    return False
            self.state(chain)
        except self.BAD_CHAIN_ERRORS:
            return False
        return True

    @staticmethod
    def keeps_records(ours, theirs):
        """True if state `theirs` holds every mirrored event and archived document of state `ours`.

        Events are mirrored in Ethereum log order with no gaps, so a chain that has reached the
        same or a later log position holds every event we hold.
        """
        if ours.last_pos is not None and (theirs.last_pos is None or theirs.last_pos < ours.last_pos):
            return False
        for case_id, case in ours.cases.items():
            other = theirs.cases.get(case_id)
            for kind, doc in case['documents'].items():
                if other is None or other['documents'].get(kind, {}).get('sha256') != doc['sha256']:
                    return False
        return True

    def _replayed_if_acceptable(self, candidate, longer_than):
        """Returns the replayed state of a peer chain that is long enough and valid, else None."""
        if not isinstance(candidate, list) or len(candidate) <= longer_than:
            return None
        if not self.verify_chain(candidate):
            return None
        try:
            return self.state(candidate)
        except (LedgerError, EthError):
            return None

    def _switch_to(self, chain):
        """Makes `chain` our chain and carries over the pending records that still apply."""
        carried, self.pending = self.pending, []
        self.chain = chain
        replay = self.state()
        for tx in carried:
            try:
                replay.apply(tx, self.next_height, self.eth)
            except LedgerError:
                continue
            self.pending.append(tx)

    def adopt_better_chain(self, peer_chains):
        """Consensus: take the longest valid peer chain that keeps every record we hold.

        A longer chain that leaves out a mirrored event or an archived document is refused.
        Returns True if our chain was swapped for a peer's chain.
        """
        ours = self.state()
        best = None
        for candidate in peer_chains:
            bar = len(self.chain if best is None else best)
            theirs = self._replayed_if_acceptable(candidate, bar)
            if theirs is not None and self.keeps_records(ours, theirs):
                best = candidate
        if best is None:
            return False
        self._switch_to(best)
        return True
