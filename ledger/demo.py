"""Plays one disputed case on the jury ledger and checks the result.

  python demo.py                       # in this process only
  python demo.py --node http://127.0.0.1:5001   # through a running node (see node.py)

It creates keys.json (verifier, organizer and 12 juror wallets) if it does not exist yet.
"""
import os
from argparse import ArgumentParser

import requests

from ledger import Blockchain, LedgerError, sha256_hex
from wallet import identity_fingerprint, load_keys, make_tx, new_wallet, reveal_tx, sealed_vote

HERE = os.path.dirname(os.path.abspath(__file__))
KEYS_FILE = os.path.join(HERE, 'keys.json')
PEPPER = 'demo pepper (a real verifier keeps this secret)'
CASE = 'case-6'


class Local:
    def __init__(self, keys):
        self.bc = Blockchain(keys['registrar']['public_key'], keys['organizer']['public_key'], 'local')

    def send(self, tx):
        try:
            self.bc.submit_transaction(tx)
            return True, 'accepted'
        except LedgerError as error:
            return False, str(error)

    def mine(self):
        b = self.bc.mine()
        return b['block_number'], b['nonce']

    def panels(self):
        return self.bc.state().cases[CASE]['panels']

    def result(self):
        return self.bc.tally(CASE)

    def valid(self):
        return self.bc.valid_chain(self.bc.chain)


class Remote:
    def __init__(self, url):
        self.url = url.rstrip('/')

    def send(self, tx):
        r = requests.post(self.url + '/transactions/new', json=tx, timeout=10)
        return r.status_code == 201, r.json()['message']

    def mine(self):
        r = requests.get(self.url + '/mine', timeout=60).json()
        return r['block_number'], r['nonce']

    def panels(self):
        raise NotImplementedError

    def result(self):
        return requests.get(self.url + '/cases', timeout=10).json()['cases'][CASE]['result']

    def valid(self):
        return requests.get(self.url + '/chain', timeout=10).json()['valid']


def main():
    parser = ArgumentParser()
    parser.add_argument('--node')
    args = parser.parse_args()
    keys = load_keys(KEYS_FILE)
    ledger = Remote(args.node) if args.node else Local(keys)
    registrar, organizer, jurors = keys['registrar'], keys['organizer'], keys['jurors']

    print('1. The identity verifier registers 12 jurors (only ID fingerprints go on the chain).')
    for i, j in enumerate(jurors):
        ok, msg = ledger.send(make_tx(registrar, 'register_juror', {
            'juror_public_key': j['public_key'], 'identity_hash': identity_fingerprint(f'GOV-ID-{i:03}', PEPPER)}))
        assert ok, msg
    ok, msg = ledger.send(make_tx(registrar, 'register_juror', {
        'juror_public_key': new_wallet()['public_key'], 'identity_hash': identity_fingerprint('gov-id-000', PEPPER)}))
    print(f'   Same person, second wallet: {msg}')
    print('   Mined block %d (nonce %d)' % ledger.mine())

    print('2. The organizer opens the disputed case; the jury is drawn from the next block hash.')
    ok, msg = ledger.send(make_tx(organizer, 'open_case', {
        'case_id': CASE, 'question': 'Did Station North record at least 25 mm of rain on 20 November 2026?',
        'llm_answer': 'Yes'}))
    assert ok, msg
    print('   Mined block %d (nonce %d)' % ledger.mine())

    if args.node:
        cases = requests.get(args.node.rstrip('/') + '/cases', timeout=10).json()['cases'][CASE]
        tails = cases['panels']
        drawn = [[j for j in jurors if sha256_hex(j['public_key'])[:10] == t][0] for p in tails for t in p]
    else:
        drawn = [[j for j in jurors if j['public_key'] == k][0] for p in ledger.panels() for k in p]

    print('3. Eight drawn jurors commit sealed Yes votes (4 per panel).')
    voters = drawn[0:4] + drawn[5:9]
    salts = []
    for w in voters:
        tx, salt = sealed_vote(CASE, 'Yes', w)
        ok, msg = ledger.send(tx)
        assert ok, msg
        salts.append(salt)
    outsider = [j for j in jurors if j not in drawn][0]
    print(f'   A registered juror who was not drawn tries to vote: {ledger.send(sealed_vote(CASE, "No", outsider)[0])[1]}')
    print('   Mined block %d (nonce %d)' % ledger.mine())

    print('4. The jurors reveal their votes; each reveal must match its sealed vote.')
    print(f'   A juror tries to reveal a different vote: {ledger.send(reveal_tx(CASE, "No", salts[0], voters[0]))[1]}')
    for w, salt in zip(voters, salts):
        ok, msg = ledger.send(reveal_tx(CASE, 'Yes', salt, w))
        assert ok, msg
    print('   Mined block %d (nonce %d)' % ledger.mine())

    result = ledger.result()
    print(f'5. Result: {result["outcome"]} ({result["reason"]}); panels {result["panels"]}')
    print(f'   Whole chain valid (hashes, proof of work, signatures, rules): {ledger.valid()}')
    assert result['outcome'] == 'Yes' and ledger.valid()

    if not args.node:
        ledger.bc.chain[2]['transactions'][0]['body']['data']['llm_answer'] = 'No'
        print(f'6. Someone edits an old block (the LLM answer): chain valid = {ledger.valid()}')
        assert not ledger.valid()
    print('PASS')


if __name__ == '__main__':
    main()
