"""RSA wallet helper for a jury ledger node.

Each node generates its own RSA key pair (no shared secret file) to sign the
contract events and archived documents it relays to the Python chain.
"""
import json
import os

from Crypto.PublicKey import RSA

from ledger import sign, tx_body

KEY_BITS = 1024


def _der_hex(key):
    """Hex text of a key in DER form, the format used in wallet files and in records."""
    return key.export_key(format='DER').hex()


def create_wallet():
    """Generates a new 1024-bit RSA key pair encoded as DER hex strings."""
    pair = RSA.generate(KEY_BITS)
    return {'private_key': _der_hex(pair), 'public_key': _der_hex(pair.public_key())}


def _store_once(path, wallet):
    """Writes the wallet to path unless another process created the file first."""
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    draft = f'{path}.{os.getpid()}.tmp'
    with open(draft, 'w', encoding='utf-8') as out:
        json.dump(wallet, out, indent=2)
    try:
        os.chmod(draft, 0o600)
    except OSError:
        pass
    try:
        os.link(draft, path)   # fails if the file already exists, so the first writer wins
    except FileExistsError:
        pass
    os.remove(draft)


def load_node_wallet(path):
    """Loads this node's RSA wallet from path, creating it on first run."""
    if not os.path.exists(path):
        _store_once(path, create_wallet())
    with open(path, encoding='utf-8') as stored:
        return json.load(stored)


def make_tx(wallet, tx_type, data):
    """Builds and RSA-signs a ledger transaction body."""
    body = tx_body(tx_type, wallet['public_key'], data)
    return {'body': body, 'signature': sign(body, wallet['private_key'])}
