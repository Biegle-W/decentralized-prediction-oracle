"""Jury ledger: a small blockchain for Layer 2 (the juror panels).

Adapted from the course's base blockchain code (blockchain/blockchain.py): blocks with a
nonce and the previous block's hash, SHA-256 hashing, proof of work, RSA signatures on every
transaction, chain validation and longest valid chain consensus. The transactions are jury
records instead of coin transfers:

  register_juror  the identity verifier adds a juror (one identity fingerprint per person)
  open_case       the organizer opens a disputed case; the jury is drawn from the hash of the
                  block that holds this transaction, so nobody can pick the jurors
  commit          a drawn juror posts a sealed vote: sha256(case | vote | salt | juror key)
  reveal          the juror reveals vote and salt; the ledger checks them against the seal

Voting runs in rounds of one block, like the contract's commit and reveal windows: if the case
is in block h, sealed votes go in block h + 1 and reveals in block h + 2. Nobody can reveal
while others are still voting, and the result is final once block h + 2 is mined.

Every rule is checked when a transaction arrives AND again when a whole chain is validated,
so a node that receives a longer chain from a neighbour replays and checks every rule.
"""
import binascii
import hashlib
import json
from collections import OrderedDict
from time import time

from Crypto.Hash import SHA256
from Crypto.PublicKey import RSA
from Crypto.Signature import PKCS1_v1_5

MINING_SENDER = 'The Blockchain'
MINING_REWARD = 1
MINING_DIFFICULTY = 3          # leading zeros (hex) every block hash must have
PANEL_SIZE = 5
CERTIFY = 4                    # an answer needs at least 4 of 5 votes in BOTH panels
ANSWERS = ('Yes', 'No', 'Unresolved')
TX_FIELDS = {                  # the data fields each transaction type must have (all text)
    'register_juror': {'juror_public_key', 'identity_hash'},
    'open_case': {'case_id', 'question', 'llm_answer'},
    'commit': {'case_id', 'commitment'},
    'reveal': {'case_id', 'vote', 'salt'},
}
TX_TYPES = tuple(TX_FIELDS)
# Every node starts from this same first block, so a chain cannot swap in its own.
GENESIS = {'block_number': 1, 'timestamp': 0, 'transactions': [], 'nonce': 0, 'previous_hash': '00'}


def reward_tx(recipient):
    """The mining reward every block ends with (no signature: the protocol itself pays it)."""
    return {'body': {'type': 'reward', 'sender_public_key': MINING_SENDER,
                     'data': {'recipient': recipient, 'amount': MINING_REWARD}}, 'signature': ''}


def is_public_key(key_hex):
    try:
        return not RSA.importKey(binascii.unhexlify(key_hex)).has_private()
    except (ValueError, TypeError, IndexError, binascii.Error):
        return False


def sha256_hex(text):
    return hashlib.sha256(text.encode('utf8')).hexdigest()


def commitment(case_id, vote, salt, juror_public_key):
    """The sealed vote a juror commits: nobody can read the vote from it, and it cannot be
    changed later, because a different vote or salt gives a different fingerprint."""
    return sha256_hex(f'{case_id}|{vote}|{salt}|{juror_public_key}')


def tx_body(tx_type, sender_public_key, data):
    """The signed part of a transaction, in a fixed key order so every node hashes it the same."""
    return OrderedDict([('type', tx_type), ('sender_public_key', sender_public_key),
                        ('data', OrderedDict(sorted(data.items())))])


def sign(body, private_key_hex):
    key = RSA.importKey(binascii.unhexlify(private_key_hex))
    h = SHA256.new(json.dumps(body, sort_keys=True).encode('utf8'))
    return binascii.hexlify(PKCS1_v1_5.new(key).sign(h)).decode('ascii')


def verify_signature(body, signature):
    try:
        key = RSA.importKey(binascii.unhexlify(body['sender_public_key']))
        h = SHA256.new(json.dumps(body, sort_keys=True).encode('utf8'))
        return PKCS1_v1_5.new(key).verify(h, binascii.unhexlify(signature))
    except (ValueError, TypeError, binascii.Error):
        return False


class LedgerError(Exception):
    pass


class State:
    """What the chain says so far: jurors, cases, sealed and revealed votes."""

    def __init__(self, registrar_key, organizer_key):
        self.registrar_key = registrar_key
        self.organizer_key = organizer_key
        self.jurors = []               # juror public keys, in registration order
        self.identities = set()        # identity fingerprints already used
        self.cases = {}                # case_id -> {question, llm_answer, panels, commits, reveals}

    def apply(self, tx, height, block_hash=None):
        """Checks one transaction against the rules and applies it. height is the number of
        the block that holds it (or will hold it, while pending); block_hash is that block's
        hash (None while pending)."""
        if not isinstance(tx, dict) or set(tx) != {'body', 'signature'} or not isinstance(tx.get('body'), dict) \
                or not isinstance(tx['body'].get('data'), dict):
            raise LedgerError('Malformed transaction')
        body, d = tx['body'], tx['body']['data']
        kind, sender = body.get('type'), body.get('sender_public_key')
        if kind not in TX_TYPES:
            raise LedgerError('Unknown transaction type')
        if set(body) != {'type', 'sender_public_key', 'data'} or not isinstance(sender, str) \
                or not isinstance(tx.get('signature'), str) or set(d) != TX_FIELDS[kind] \
                or not all(isinstance(v, str) for v in d.values()):
            raise LedgerError('Malformed transaction')
        if not verify_signature(body, tx['signature']):
            raise LedgerError('Invalid signature')
        if kind == 'register_juror':
            if sender != self.registrar_key:
                raise LedgerError('Only the identity verifier can register jurors')
            if not is_public_key(d['juror_public_key']):
                raise LedgerError('Not a valid RSA public key')
            if d['juror_public_key'] in self.jurors:
                raise LedgerError('Wallet already registered')
            if d['identity_hash'] in self.identities:
                raise LedgerError('This person is already registered')
            if d['juror_public_key'] in (self.registrar_key, self.organizer_key):
                raise LedgerError('Role wallets cannot be jurors')
            self.jurors.append(d['juror_public_key'])
            self.identities.add(d['identity_hash'])
        elif kind == 'open_case':
            if sender != self.organizer_key:
                raise LedgerError('Only the organizer can open a case')
            if d['case_id'] in self.cases:
                raise LedgerError('Case already open')
            if d['llm_answer'] not in ANSWERS:
                raise LedgerError('Invalid LLM answer')
            if len(self.jurors) < 2 * PANEL_SIZE:
                raise LedgerError('Not enough jurors')
            self.cases[d['case_id']] = {'question': d['question'], 'llm_answer': d['llm_answer'],
                                        'opened_in': height, 'panels': None,
                                        'commits': {}, 'reveals': {}}
            if block_hash:
                self.cases[d['case_id']]['panels'] = draw_panels(self.jurors, block_hash, d['case_id'])
        elif kind in ('commit', 'reveal'):
            case = self.cases.get(d['case_id'])
            if case is None:
                raise LedgerError('Unknown case')
            if case['panels'] is None:
                raise LedgerError('Jury not drawn yet (mine the case first)')
            if sender not in case['panels'][0] + case['panels'][1]:
                raise LedgerError('Only the 10 drawn jurors can vote')
            if kind == 'commit':
                if height != case['opened_in'] + 1:
                    raise LedgerError('Sealed votes go in the block right after the case')
                if sender in case['commits']:
                    raise LedgerError('Already committed')
                case['commits'][sender] = d['commitment']
            else:
                if height != case['opened_in'] + 2:
                    raise LedgerError('Reveals go in the second block after the case')
                if d['vote'] not in ANSWERS:
                    raise LedgerError('Invalid vote')
                if sender in case['reveals']:
                    raise LedgerError('Already revealed')
                sealed = case['commits'].get(sender)
                if sealed is None:
                    raise LedgerError('No sealed vote to reveal')
                if sealed != commitment(d['case_id'], d['vote'], d['salt'], sender):
                    raise LedgerError('Vote does not match the sealed vote')
                case['reveals'][sender] = d['vote']


def draw_panels(jurors, block_hash, case_id):
    """Draws 10 different jurors (5 + 5) using the block hash as the random seed. The hash
    is only known once the block is mined, so the organizer cannot choose the jury."""
    pool = list(jurors)
    chosen = []
    seed = sha256_hex(f'{block_hash}|{case_id}')
    while len(chosen) < 2 * PANEL_SIZE:
        index = int(seed, 16) % len(pool)
        chosen.append(pool.pop(index))
        seed = sha256_hex(seed)
    return [chosen[:PANEL_SIZE], chosen[PANEL_SIZE:]]


class Blockchain:

    def __init__(self, registrar_key, organizer_key, node_id='node'):
        self.registrar_key = registrar_key
        self.organizer_key = organizer_key
        self.node_id = node_id
        self.transactions = []
        self.chain = []
        self.nodes = set()
        self.chain.append(json.loads(json.dumps(GENESIS)))

    # ---- blocks and proof of work (as in the base code) ----

    @staticmethod
    def hash(block):
        """SHA-256 of the whole block: number, time, transactions, nonce and previous hash."""
        return sha256_hex(json.dumps(block, sort_keys=True))

    @classmethod
    def valid_proof(cls, block, difficulty=MINING_DIFFICULTY):
        """Proof of work: the block's own hash must start with `difficulty` zeros. Because
        the hash covers every field, changing anything in the block (even its time) means
        doing the work again."""
        return cls.hash(block)[:difficulty] == '0' * difficulty

    def proof_of_work(self, block):
        block['nonce'] = 0
        while not self.valid_proof(block):
            block['nonce'] += 1
        return block['nonce']

    def mine(self):
        block = {'block_number': len(self.chain) + 1, 'timestamp': time(),
                 'transactions': self.transactions + [reward_tx(self.node_id)], 'nonce': 0,
                 'previous_hash': self.hash(self.chain[-1])}
        self.proof_of_work(block)
        self.transactions = []
        self.chain.append(block)
        return block

    # ---- state and rules ----

    def state(self, chain=None, include_pending=False):
        """Replays the chain (and optionally the pending pool) and returns the resulting state.
        Raises LedgerError if any transaction breaks a rule."""
        st = State(self.registrar_key, self.organizer_key)
        chain = self.chain if chain is None else chain
        for block in chain[1:]:
            block_hash = self.hash(block)   # a case opened in this block draws its jury from this hash
            for tx in block['transactions'][:-1]:   # the last one is the mining reward
                st.apply(tx, block['block_number'], block_hash)
        if include_pending:
            for tx in self.transactions:
                st.apply(tx, len(chain) + 1)
        return st

    def submit_transaction(self, tx):
        """Adds a signed transaction to the pending pool if it passes every rule."""
        st = self.state(include_pending=True)
        st.apply(tx, len(self.chain) + 1)   # raises LedgerError if it breaks a rule
        self.transactions.append(tx)
        return len(self.chain) + 1

    def valid_chain(self, chain):
        """A chain is valid if it starts from the shared first block, every block is numbered
        in order and points to the hash of the one before, every proof of work holds, each
        block ends with exactly one standard mining reward, and replaying every transaction
        breaks no rule (signatures included). Anything malformed makes it invalid."""
        try:
            if not isinstance(chain, list) or not chain or self.hash(chain[0]) != self.hash(GENESIS):
                return False
            for i in range(1, len(chain)):
                block, last = chain[i], chain[i - 1]
                if set(block) != set(GENESIS) or type(block['block_number']) is not int or block['block_number'] != i + 1:
                    return False
                if not isinstance(block['timestamp'], (int, float)) or isinstance(block['timestamp'], bool) \
                        or type(block['nonce']) is not int or not isinstance(block['transactions'], list):
                    return False
                if block['previous_hash'] != self.hash(last) or not self.valid_proof(block):
                    return False
                txs = block['transactions']
                recipient = txs[-1]['body']['data']['recipient']
                if not isinstance(recipient, str) or txs[-1] != reward_tx(recipient) \
                        or type(txs[-1]['body']['data']['amount']) is not int:
                    return False
                if any(tx['body']['type'] == 'reward' for tx in txs[:-1]):
                    return False
            self.state(chain)
        except (LedgerError, KeyError, TypeError, ValueError, AttributeError, IndexError):
            return False
        return True

    def resolve_conflicts(self, neighbour_chains):
        """Consensus: adopt the longest chain among the neighbours' that is valid. Pending
        transactions that still fit the new chain are kept; the rest are dropped."""
        new_chain = None
        max_length = len(self.chain)
        for chain in neighbour_chains:
            if isinstance(chain, list) and len(chain) > max_length and self.valid_chain(chain):
                max_length, new_chain = len(chain), chain
        if new_chain:
            pending, self.chain, self.transactions = self.transactions, new_chain, []
            st = self.state()               # replay the adopted chain once
            for tx in pending:
                try:
                    st.apply(tx, len(self.chain) + 1)
                    self.transactions.append(tx)
                except LedgerError:
                    pass                    # already in the new chain or no longer valid
            return True
        return False

    # ---- results ----

    def tally(self, case_id):
        """Counts revealed votes per panel and applies the two panel rule and the burden of
        proof: without 4 of 5 in both panels, the LLM answer stands. The result is final only
        once the reveal block is mined; before that it says voting is still open."""
        case = self.state().cases.get(case_id)
        if case is None or case['panels'] is None:
            raise LedgerError('Unknown case or jury not drawn')
        if len(self.chain) < case['opened_in'] + 2:
            return {'outcome': None, 'reason': 'Voting still open', 'final': False,
                    'panels': None}
        counts = []
        for panel in case['panels']:
            c = {a: 0 for a in ANSWERS}
            for juror in panel:
                if juror in case['reveals']:
                    c[case['reveals'][juror]] += 1
            counts.append(c)
        for answer in ANSWERS:
            if counts[0][answer] >= CERTIFY and counts[1][answer] >= CERTIFY:
                return {'outcome': answer, 'reason': 'Both panels agreed', 'final': True,
                        'panels': counts}
        if case['llm_answer'] == 'Unresolved':     # an escalated case the panels could not settle
            return {'outcome': 'Unresolved', 'reason': 'No panel agreement on an escalated case: Unresolved (refund)',
                    'final': True, 'panels': counts}
        return {'outcome': case['llm_answer'], 'reason': 'No panel agreement: the LLM answer stands',
                'final': True, 'panels': counts}
