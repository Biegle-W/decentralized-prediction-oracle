"""RSA wallet helper for a jury ledger node.

Each node generates its own RSA key pair (no shared secret file) to sign the
contract events and archived documents it relays to the Python chain.
"""
import binascii
import json
import os

import Crypto.Random
from Crypto.PublicKey import RSA

from ledger import sign, tx_body


def new_wallet():
    """Generates a new 1024-bit RSA key pair encoded as DER hex strings."""
    key = RSA.generate(1024, Crypto.Random.new().read)
    return {
        'private_key': binascii.hexlify(key.exportKey(format='DER')).decode('ascii'),
        'public_key': binascii.hexlify(key.publickey().exportKey(format='DER')).decode('ascii'),
    }


def load_node_wallet(path):
    """Loads this node's RSA wallet from path, creating it on first run."""
    if not os.path.exists(path):
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        wallet = new_wallet()
        temp = f'{path}.{os.getpid()}.tmp'
        with open(temp, 'w', encoding='utf-8') as f:
            json.dump(wallet, f, indent=2)
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        try:
            os.link(temp, path)
        except FileExistsError:
            pass
        os.remove(temp)
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def make_tx(wallet, tx_type, data):
    """Builds and RSA-signs a ledger transaction body."""
    body = tx_body(tx_type, wallet['public_key'], data)
    return {'body': body, 'signature': sign(body, wallet['private_key'])}
