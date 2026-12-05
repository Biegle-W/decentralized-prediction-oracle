"""A jury ledger node (Flask), adapted from the course's base node (blockchain/blockchain.py).

Run two nodes to see consensus:
  python node.py --port 5001
  python node.py --port 5002
Open http://127.0.0.1:5001 for the block explorer. The demo wallets come from keys.json,
which is created on the first run (by node.py or demo.py).
"""
import os
import re
import threading
from argparse import ArgumentParser
from uuid import uuid4

import requests
from flask import Flask, jsonify, render_template, request

from ledger import Blockchain, LedgerError, sha256_hex
from wallet import load_keys

HERE = os.path.dirname(os.path.abspath(__file__))
KEYS = load_keys(os.path.join(HERE, 'keys.json'))
blockchain = Blockchain(KEYS['registrar']['public_key'], KEYS['organizer']['public_key'],
                        node_id=uuid4().hex)
lock = threading.Lock()                 # one change to the chain or pending pool at a time
NODE_ADDRESS = re.compile(r'^(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+):[0-9]{1,5}$')   # host:port, nothing else
app = Flask(__name__)


def short(key):
    """A short, readable name for a public key: the first 10 characters of its SHA-256 hash."""
    return sha256_hex(key)[:10]


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/chain')
def get_chain():
    with lock:
        return jsonify({'chain': blockchain.chain, 'length': len(blockchain.chain),
                    'hashes': [blockchain.hash(b) for b in blockchain.chain],
                        'valid': blockchain.valid_chain(blockchain.chain)}), 200


@app.route('/transactions/get')
def get_transactions():
    with lock:
        return jsonify({'transactions': list(blockchain.transactions)}), 200


@app.route('/transactions/new', methods=['POST'])
def new_transaction():
    tx = request.get_json(silent=True)
    if not isinstance(tx, dict):
        return jsonify({'message': 'Rejected: send the transaction as a JSON object'}), 400
    try:
        with lock:
            block = blockchain.submit_transaction(tx)
    except (LedgerError, KeyError, TypeError, ValueError, AttributeError) as error:
        return jsonify({'message': f'Rejected: {error}'}), 406
    return jsonify({'message': f'Transaction will be added to block {block}'}), 201


@app.route('/mine')
def mine():
    with lock:
        block = blockchain.mine()
    return jsonify({'message': 'New block created', 'block_number': block['block_number'],
                    'nonce': block['nonce'], 'previous_hash': block['previous_hash'],
                    'hash': blockchain.hash(block), 'transactions': len(block['transactions'])}), 200


@app.route('/cases')
def cases():
    with lock:
        st = blockchain.state()
        out = {}
        for case_id, case in st.cases.items():
            entry = {'question': case['question'], 'llm_answer': case['llm_answer'],
                     'panels': [[short(k) for k in p] for p in case['panels']] if case['panels'] else None,
                     'commits': len(case['commits']), 'reveals': len(case['reveals'])}
            if case['panels']:
                entry['result'] = blockchain.tally(case_id)
            out[case_id] = entry
        return jsonify({'cases': out, 'jurors': len(st.jurors)}), 200


@app.route('/nodes/register', methods=['POST'])
def register_nodes():
    nodes = [n.removeprefix('http://').rstrip('/') for n in request.form.get('nodes', '').replace(' ', '').split(',') if n]
    bad = [n for n in nodes if not NODE_ADDRESS.match(n) or not 0 < int(n.rsplit(':', 1)[1]) < 65536]
    if not nodes or bad:
        return jsonify({'message': 'Give nodes as host:port, separated by commas', 'rejected': bad}), 400
    with lock:
        blockchain.nodes.update(nodes)
        total = sorted(blockchain.nodes)
    return jsonify({'message': 'Nodes have been added', 'total_nodes': total}), 200


@app.route('/nodes/resolve')
def consensus():
    with lock:
        peers = sorted(blockchain.nodes)
    chains = []
    for node in peers:
        try:
            response = requests.get(f'http://{node}/chain', timeout=5)
            chain = response.json().get('chain') if response.status_code == 200 else None
        except (requests.RequestException, ValueError, AttributeError):
            chain = None                # unreachable node or not a ledger node: skip it
        if isinstance(chain, list):
            chains.append(chain)
    with lock:
        replaced = blockchain.resolve_conflicts(chains)
        length = len(blockchain.chain)
    return jsonify({'message': 'Our chain was replaced' if replaced else 'Our chain is authoritative',
                    'length': length}), 200


if __name__ == '__main__':
    parser = ArgumentParser()
    parser.add_argument('-p', '--port', default=5001, type=int)
    port = parser.parse_args().port
    app.run(host='127.0.0.1', port=port, debug=False)
