"""Wallets for the jury ledger, adapted from the course's base wallet client
(blockchain_client/blockchain_client.py): RSA key pairs, keys stored as hex, and signed
transactions."""
import binascii
import json
import os
import secrets

import Crypto.Random
from Crypto.PublicKey import RSA

from ledger import commitment, sha256_hex, sign, tx_body


def new_wallet():
    key = RSA.generate(1024, Crypto.Random.new().read)
    return {'private_key': binascii.hexlify(key.exportKey(format='DER')).decode('ascii'),
            'public_key': binascii.hexlify(key.publickey().exportKey(format='DER')).decode('ascii')}


def load_keys(path):
    """Loads the demo wallets (verifier, organizer, 12 jurors) from path, creating them on
    the first run."""
    if not os.path.exists(path):
        keys = {'registrar': new_wallet(), 'organizer': new_wallet(), 'jurors': [new_wallet() for _ in range(12)]}
        temp = f'{path}.{os.getpid()}.tmp'
        with open(temp, 'w') as f:
            json.dump(keys, f, indent=1)
        try:
            os.link(temp, path)         # only the first process to finish wins; others reuse its file
        except FileExistsError:
            pass
        os.remove(temp)
    with open(path) as f:
        return json.load(f)


def make_tx(wallet, tx_type, data):
    body = tx_body(tx_type, wallet['public_key'], data)
    return {'body': body, 'signature': sign(body, wallet['private_key'])}


def identity_fingerprint(government_id, pepper):
    """Only this fingerprint goes on the chain, never the ID itself."""
    return sha256_hex(sha256_hex(government_id.strip().upper()) + pepper)


def sealed_vote(case_id, vote, wallet):
    """Returns (commit transaction, salt). Keep the salt secret until the reveal."""
    salt = secrets.token_hex(16)
    seal = commitment(case_id, vote, salt, wallet['public_key'])
    return make_tx(wallet, 'commit', {'case_id': case_id, 'commitment': seal}), salt


def reveal_tx(case_id, vote, salt, wallet):
    return make_tx(wallet, 'reveal', {'case_id': case_id, 'vote': vote, 'salt': salt})
