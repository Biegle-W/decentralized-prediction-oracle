"""Ethereum JSON-RPC client, ABI encoding/decoding and canonical JSON helpers.

Talks to a local Ethereum node (such as Anvil) over HTTP JSON-RPC using requests,
with an in-memory cache so chain replay does not repeat the same RPC calls. Also
holds the exact event and calldata tables for JurorRegistry, EventOracle and
PredictionMarket, plus canonical JSON matching resolver/harness.mjs.
"""
import json
import math
import re
import threading
from decimal import Decimal

import requests
from Crypto.Hash import keccak

ANSWERS = ('Unresolved', 'Yes', 'No')
REASONS = (
    'Pending',
    'NoProposal',
    'LLMUnchallenged',
    'PanelAgreement',
    'InsufficientReveals',
    'NoPanelAgreement',
)
ANSWER_TO_INT = {name: i for i, name in enumerate(ANSWERS)}
REASON_TO_INT = {name: i for i, name in enumerate(REASONS)}

HEX_ADDRESS_RE = re.compile(r'^0x[0-9a-f]{40}$')
HEX_BYTES32_RE = re.compile(r'^0x[0-9a-f]{64}$')


class EthError(Exception):
    """Raised when an Ethereum RPC call fails or returns unusable data."""


def keccak256(data):
    """Returns the 32-byte Keccak-256 digest of bytes."""
    h = keccak.new(digest_bits=256)
    h.update(data)
    return h.digest()


def keccak256_hex(data):
    """Returns '0x' + lowercase hex Keccak-256 digest."""
    return '0x' + keccak256(data).hex()


def is_address(value):
    return isinstance(value, str) and bool(HEX_ADDRESS_RE.match(value))


def is_bytes32(value):
    return isinstance(value, str) and bool(HEX_BYTES32_RE.match(value))


def norm_hex(value):
    if not isinstance(value, str):
        raise ValueError('Expected hex string')
    s = value.lower()
    if not s.startswith('0x'):
        raise ValueError('Hex string must start with 0x')
    return s


def hex_to_bytes(value):
    s = norm_hex(value)[2:]
    if len(s) % 2 != 0:
        raise ValueError('Odd-length hex string')
    return bytes.fromhex(s)


def hex_to_int(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and value.startswith(('0x', '0X')):
        return int(value, 16)
    raise ValueError(f'Expected hex or int, got {value!r}')


def _abi_type_name(t):
    if t in ('Answer', 'Reason'):
        return 'uint8'
    return t


def _is_dynamic(t):
    return t in ('string', 'bytes')


def _head_size(t):
    if t == 'address[10]':
        return 10 * 32
    return 32


def _encode_static(t, value):
    if t in ('uint256', 'uint32', 'uint8', 'Answer', 'Reason'):
        if t == 'Answer' and isinstance(value, str):
            value = ANSWER_TO_INT[value]
        elif t == 'Reason' and isinstance(value, str):
            value = REASON_TO_INT[value]
        if type(value) is not int or value < 0:
            raise ValueError(f'Invalid {t}: {value!r}')
        bits = 256 if t == 'uint256' else 32 if t == 'uint32' else 8
        if value >= (1 << bits):
            raise ValueError(f'{t} out of range: {value}')
        return value.to_bytes(32, 'big')
    if t == 'address':
        raw = hex_to_bytes(value)
        if len(raw) != 20:
            raise ValueError(f'Invalid address: {value!r}')
        return b'\x00' * 12 + raw
    if t == 'bytes32':
        raw = hex_to_bytes(value) if isinstance(value, str) else bytes(value)
        if len(raw) != 32:
            raise ValueError('Invalid bytes32')
        return raw
    if t == 'address[10]':
        if not isinstance(value, (list, tuple)) or len(value) != 10:
            raise ValueError('address[10] needs 10 addresses')
        return b''.join(_encode_static('address', a) for a in value)
    raise ValueError(f'Unsupported ABI type: {t}')


def abi_encode(types, values):
    """Standard Solidity abi.encode for the types used by the three contracts."""
    if len(types) != len(values):
        raise ValueError('Type and value count mismatch')
    head_total = sum(_head_size(t) for t in types)
    head_parts = []
    tail_parts = []
    tail_offset = head_total
    for t, v in zip(types, values):
        if _is_dynamic(t):
            raw = v.encode('utf-8') if t == 'string' else bytes(v)
            pad = (-len(raw)) % 32
            chunk = len(raw).to_bytes(32, 'big') + raw + b'\x00' * pad
            head_parts.append(tail_offset.to_bytes(32, 'big'))
            tail_parts.append(chunk)
            tail_offset += len(chunk)
        else:
            head_parts.append(_encode_static(t, v))
    return b''.join(head_parts) + b''.join(tail_parts)


def _decode_static_word(t, word):
    if len(word) != 32:
        raise ValueError('Truncated ABI word')
    if t == 'uint256':
        return str(int.from_bytes(word, 'big'))
    if t == 'uint32':
        n = int.from_bytes(word, 'big')
        if n >= (1 << 32):
            raise ValueError('uint32 overflow')
        return str(n)
    if t == 'uint8':
        n = int.from_bytes(word, 'big')
        if n >= 256:
            raise ValueError('uint8 overflow')
        return str(n)
    if t == 'Answer':
        n = int.from_bytes(word, 'big')
        if n >= len(ANSWERS):
            raise ValueError(f'Invalid Answer enum: {n}')
        return ANSWERS[n]
    if t == 'Reason':
        n = int.from_bytes(word, 'big')
        if n >= len(REASONS):
            raise ValueError(f'Invalid Reason enum: {n}')
        return REASONS[n]
    if t == 'address':
        if any(word[:12]):
            raise ValueError('Dirty high bytes in address word')
        return '0x' + word[12:].hex()
    if t == 'bytes32':
        return '0x' + word.hex()
    raise ValueError(f'Unsupported static type: {t}')


def abi_decode(types, data):
    """Standard Solidity abi.decode returning JSON-friendly strings (or lists for address[10])."""
    head_total = sum(_head_size(t) for t in types)
    if len(data) < head_total:
        raise ValueError('ABI data shorter than head')
    pos = 0
    out = []
    for t in types:
        if _is_dynamic(t):
            offset = int.from_bytes(data[pos:pos + 32], 'big')
            pos += 32
            if offset + 32 > len(data):
                raise ValueError('Dynamic offset out of bounds')
            length = int.from_bytes(data[offset:offset + 32], 'big')
            start = offset + 32
            end = start + length
            if end > len(data):
                raise ValueError('Dynamic data out of bounds')
            raw = data[start:end]
            out.append(raw.decode('utf-8') if t == 'string' else '0x' + raw.hex())
        elif t == 'address[10]':
            items = [_decode_static_word('address', data[pos + 32 * i:pos + 32 * (i + 1)]) for i in range(10)]
            pos += 320
            out.append(items)
        else:
            out.append(_decode_static_word(t, data[pos:pos + 32]))
            pos += 32
    return out


# ---- Event definitions (exact names and argument names from src/*.sol) ----

_EVENT_SPECS = [
    ('registry', 'JurorRegistered',
     [('wallet', 'address'), ('identityCommitment', 'bytes32')],
     []),
    ('oracle', 'CaseCreated',
     [('id', 'uint256'), ('creator', 'address')],
     []),
    ('oracle', 'LLMProposed',
     [('id', 'uint256')],
     [('answer', 'Answer'), ('confidence', 'uint8'), ('attestation', 'bytes32'), ('signer', 'address')]),
    ('oracle', 'Escalated',
     [('id', 'uint256')],
     []),
    ('oracle', 'Disputed',
     [('id', 'uint256'), ('disputer', 'address')],
     [('evidenceHash', 'bytes32')]),
    ('oracle', 'JuryDrawPending',
     [('id', 'uint256')],
     [('drawBlock', 'uint256')]),
    ('oracle', 'JurorsDrawn',
     [('id', 'uint256')],
     [('jurors', 'address[10]')]),
    ('oracle', 'VoteCommitted',
     [('id', 'uint256'), ('voter', 'address')],
     [('panel', 'uint8')]),
    ('oracle', 'VoteRevealed',
     [('id', 'uint256'), ('voter', 'address')],
     [('panel', 'uint8'), ('answer', 'Answer')]),
    ('oracle', 'Resolved',
     [('id', 'uint256')],
     [('outcome', 'Answer'), ('reason', 'Reason')]),
    ('oracle', 'BondClaimed',
     [('id', 'uint256'), ('disputer', 'address')],
     [('amount', 'uint256')]),
    ('oracle', 'BondForfeited',
     [('id', 'uint256')],
     [('amount', 'uint256')]),
    ('market', 'Bought',
     [('caseId', 'uint256'), ('trader', 'address')],
     [('side', 'Answer'), ('amount', 'uint256')]),
    ('market', 'Claimed',
     [('caseId', 'uint256'), ('trader', 'address')],
     [('amount', 'uint256')]),
]

EVENTS_BY_KEY = {}          # (contract, event_name) -> spec dict
EVENTS_BY_CONTRACT_TOPIC = {}   # (contract, topic0) -> spec dict

for _contract, _name, _indexed, _non_indexed in _EVENT_SPECS:
    _all_types = [_abi_type_name(t) for _, t in _indexed + _non_indexed]
    _sig = f'{_name}({",".join(_all_types)})'
    _topic0 = keccak256_hex(_sig.encode('ascii'))
    _spec = {
        'contract': _contract,
        'event': _name,
        'signature': _sig,
        'topic0': _topic0,
        'indexed': _indexed,
        'data': _non_indexed,
    }
    EVENTS_BY_KEY[(_contract, _name)] = _spec
    EVENTS_BY_CONTRACT_TOPIC[(_contract, _topic0)] = _spec


def encode_event_log(contract, event_name, args):
    """Encodes a known event's args into {'topics': [...], 'data': '0x...'} (useful for tests)."""
    spec = EVENTS_BY_KEY[(contract, event_name)]
    topics = [spec['topic0']]
    for name, t in spec['indexed']:
        topics.append('0x' + _encode_static(t, _coerce_encode(t, args[name])).hex())
    data_types = [t for _, t in spec['data']]
    data_vals = [_coerce_encode(t, args[name]) for name, t in spec['data']]
    data_bytes = abi_encode(data_types, data_vals) if data_types else b''
    return {'topics': topics, 'data': '0x' + data_bytes.hex()}


def _coerce_encode(t, v):
    if t in ('uint256', 'uint32', 'uint8') and isinstance(v, str):
        return int(v)
    return v


def decode_event_log(log, link):
    """Decodes an Ethereum log if it is a known event from one of the three linked contracts.

    Returns (contract_name, event_name, args_dict), or None if the log is from another
    address or has an unknown topic 0. Raises ValueError if topic 0 matches a known event
    but the topic count or ABI payload is malformed.
    """
    addr = norm_hex(log.get('address', ''))
    contract = None
    for name in ('registry', 'oracle', 'market'):
        if link[name] == addr:
            contract = name
            break
    if contract is None:
        return None
    topics = log.get('topics') or []
    if not topics:
        return None
    topic0 = norm_hex(topics[0])
    spec = EVENTS_BY_CONTRACT_TOPIC.get((contract, topic0))
    if spec is None:
        return None
    if len(topics) != 1 + len(spec['indexed']):
        raise ValueError(f'Unexpected topic count for {spec["event"]}')
    args = {}
    for (arg_name, arg_type), topic_hex in zip(spec['indexed'], topics[1:]):
        args[arg_name] = _decode_static_word(arg_type, hex_to_bytes(topic_hex))
    data_bytes = hex_to_bytes(log.get('data', '0x'))
    expected_len = sum(_head_size(t) for _, t in spec['data'])
    if len(data_bytes) != expected_len:
        raise ValueError(f'Unexpected data length for {spec["event"]}')
    if spec['data']:
        decoded = abi_decode([t for _, t in spec['data']], data_bytes)
        for (arg_name, _), val in zip(spec['data'], decoded):
            args[arg_name] = val
    return contract, spec['event'], args


# ---- Calldata decoding for `extra` ----

def selector(signature):
    return keccak256(signature.encode('ascii'))[:4]


SEL_CREATE_CASE = selector('createCase(string,string,uint256,uint32)')
SEL_COMMIT_VOTE = selector('commitVote(uint256,bytes32)')
SEL_REVEAL_VOTE = selector('revealVote(uint256,uint8,bytes32)')


def encode_calldata(signature, types, values):
    """Encodes a contract call (4-byte selector + ABI args), used by tests."""
    return '0x' + (selector(signature) + abi_encode(types, values)).hex()


def decode_event_extra(event_name, eth_tx, oracle_address):
    """Decodes the extra fields from an oracle transaction's input, or returns {}."""
    if not isinstance(eth_tx, dict):
        return {}
    to_addr = eth_tx.get('to')
    if not isinstance(to_addr, str) or to_addr.lower() != oracle_address.lower():
        return {}
    raw_input = eth_tx.get('input')
    if raw_input is None:
        raw_input = eth_tx.get('data')
    if not isinstance(raw_input, str):
        return {}
    try:
        calldata = hex_to_bytes(raw_input)
    except ValueError:
        return {}
    if len(calldata) < 4:
        return {}
    sel, body = calldata[:4], calldata[4:]
    try:
        if event_name == 'CaseCreated' and sel == SEL_CREATE_CASE:
            question, rules, cutoff, window = abi_decode(['string', 'string', 'uint256', 'uint32'], body)
            return {'question': question, 'rules': rules, 'cutoff': cutoff, 'window': window}
        if event_name == 'VoteCommitted' and sel == SEL_COMMIT_VOTE:
            _, sealed = abi_decode(['uint256', 'bytes32'], body)
            return {'sealed': sealed}
        if event_name == 'VoteRevealed' and sel == SEL_REVEAL_VOTE:
            _, _, salt = abi_decode(['uint256', 'uint8', 'bytes32'], body)
            return {'salt': salt}
    except (ValueError, UnicodeDecodeError):
        return {}
    return {}


# ---- Canonical JSON (matches canonicalJson in resolver/harness.mjs) ----

def _format_js_float(value):
    if math.isnan(value) or math.isinf(value):
        return 'null'
    if value == 0:
        return '0'
    if value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    text = repr(value)
    if 'e' in text or 'E' in text:
        if 1e-6 <= abs(value) < 1e21:
            # JavaScript prints values in [1e-6, 1e21) without scientific notation.
            d = Decimal(text)
            plain = format(d, 'f')
            if '.' in plain:
                plain = plain.rstrip('0').rstrip('.')
            return plain
        mantissa, exp = text.lower().split('e')
        sign = exp[0] if exp[0] in '+-' else '+'
        digits = exp[1:] if exp[0] in '+-' else exp
        return f'{mantissa}e{sign}{int(digits)}'
    return text


def canonical_json(value):
    """Deterministic JSON matching canonicalJson() in resolver/harness.mjs byte for byte."""
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _format_js_float(value)
    if isinstance(value, str):
        return _js_string(value)
    if isinstance(value, (list, tuple)):
        return '[' + ','.join(canonical_json(item) for item in value) + ']'
    if isinstance(value, dict):
        keys = sorted(value.keys(), key=lambda k: k.encode('utf-16-be', 'surrogatepass'))
        parts = [f'{_js_string(k)}:{canonical_json(value[k])}' for k in keys]
        return '{' + ','.join(parts) + '}'
    raise TypeError(f'Not JSON serializable: {type(value).__name__}')


def _js_string(text):
    """A string as JavaScript's JSON.stringify writes it: like json.dumps without ASCII escaping,
    except that an unpaired surrogate is written as a \\uXXXX escape."""
    return re.sub('[\ud800-\udfff]', lambda m: '\\u%04x' % ord(m.group()), json.dumps(text, ensure_ascii=False))


def compute_attestation(model_id, prompt_hash, evidence_digest, transcript_hash):
    """Recomputes EventOracle's LLM attestation: keccak256(abi.encode(modelId, promptHash, evidenceDigest, transcriptHash))."""
    encoded = abi_encode(
        ['string', 'bytes32', 'bytes32', 'bytes32'],
        [model_id, prompt_hash, evidence_digest, transcript_hash],
    )
    return keccak256_hex(encoded)


# ---- Ethereum JSON-RPC client with in-memory caching ----

class EthClient:
    """Minimal JSON-RPC client for a local Ethereum node, with in-memory caching."""

    def __init__(self, rpc_url, timeout=10):
        self.rpc_url = rpc_url
        self.timeout = timeout
        self._lock = threading.Lock()
        self._req_id = 0
        self._chain_id = None
        self._max_seen_block = -1
        self._receipts = {}
        self._transactions = {}
        self._blocks = {}
        self._logs = {}

    def _rpc(self, method, params):
        with self._lock:
            self._req_id += 1
            req_id = self._req_id
        try:
            resp = requests.post(
                self.rpc_url,
                json={'jsonrpc': '2.0', 'id': req_id, 'method': method, 'params': params},
                timeout=self.timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise EthError(f'RPC {method} failed: {exc}') from exc
        if 'error' in payload and payload['error'] is not None:
            raise EthError(f'RPC {method} error: {payload["error"]}')
        return payload.get('result')

    def chain_id(self):
        with self._lock:
            if self._chain_id is not None:
                return self._chain_id
        cid = hex_to_int(self._rpc('eth_chainId', []))
        with self._lock:
            self._chain_id = cid
        return cid

    def block_number(self):
        head = hex_to_int(self._rpc('eth_blockNumber', []))
        with self._lock:
            if head > self._max_seen_block:
                self._max_seen_block = head
        return head

    def get_block(self, block_number):
        with self._lock:
            cached = self._blocks.get(block_number)
        if cached is not None:
            return cached
        block = self._rpc('eth_getBlockByNumber', [hex(block_number), False])
        if block is not None:
            with self._lock:
                self._blocks[block_number] = block
                if block_number > self._max_seen_block:
                    self._max_seen_block = block_number
        return block

    def get_receipt(self, tx_hash):
        key = tx_hash.lower()
        with self._lock:
            cached = self._receipts.get(key)
        if cached is not None:
            return cached
        receipt = self._rpc('eth_getTransactionReceipt', [key])
        if receipt is not None:
            bn = hex_to_int(receipt['blockNumber'])
            with self._lock:
                self._receipts[key] = receipt
                if bn > self._max_seen_block:
                    self._max_seen_block = bn
        return receipt

    def get_transaction(self, tx_hash):
        key = tx_hash.lower()
        with self._lock:
            cached = self._transactions.get(key)
        if cached is not None:
            return cached
        tx = self._rpc('eth_getTransactionByHash', [key])
        if tx is not None:
            with self._lock:
                self._transactions[key] = tx
        return tx

    def get_logs(self, addresses, from_block, to_block):
        if to_block < from_block:
            return []
        norm_addrs = tuple(sorted(a.lower() for a in addresses))
        cache_key = (norm_addrs, from_block, to_block)
        with self._lock:
            cached = self._logs.get(cache_key)
            if cached is None:
                for (c_addrs, c_from, c_to), c_logs in self._logs.items():
                    if c_addrs == norm_addrs and c_from <= from_block and to_block <= c_to:
                        cached = [
                            lg for lg in c_logs
                            if from_block <= hex_to_int(lg['blockNumber']) <= to_block
                        ]
                        break
        if cached is not None:
            return cached
        logs = self._rpc('eth_getLogs', [{
            'address': list(norm_addrs),
            'fromBlock': hex(from_block),
            'toBlock': hex(to_block),
        }])
        if logs is None:
            logs = []
        with self._lock:
            if to_block <= self._max_seen_block:
                self._logs[cache_key] = logs
        return logs
