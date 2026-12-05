"""A linked jury ledger node (Flask).

Run from the repository root:
  python ledger/node.py --port 5001 --config web/config.json

Run a second node for consensus:
  python ledger/node.py --port 5002 --config web/config.json --no-follow

Open http://127.0.0.1:5001 for the block explorer. Each node keeps its own RSA
wallet in ledger/data/node-<port>.json to sign records it relays.
"""
import base64
import json
import os
import re
import threading
from argparse import ArgumentParser
from time import sleep, time

import requests
from flask import Flask, Response, jsonify, render_template, request

from eth import EthClient, EthError, decode_event_extra, decode_event_log, hex_to_int
from ledger import (
    Blockchain,
    LedgerError,
    is_case_id,
    link_from_config,
    short_fingerprint,
    validate_document_static,
)
from wallet import load_node_wallet, make_tx, new_wallet

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.normpath(os.path.join(HERE, '..', 'web', 'config.json'))
NODE_ADDRESS = re.compile(r'^(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+):[0-9]{1,5}$')
ALLOWED_ORIGINS = frozenset({'http://127.0.0.1:8000', 'http://localhost:8000'})
STATE_CHANGING_PATHS = frozenset({'/mine', '/nodes/register', '/nodes/resolve', '/transactions/new', '/documents/new'})
MAX_REQUEST_BYTES = 2 * 1024 * 1024        # a 512 KiB transcript can double in size once escaped as a JSON string
MAX_PEER_CHAIN_BYTES = 64 * 1024 * 1024    # largest peer /chain response read during consensus
MAX_WAITING_DOCS = 100          # documents kept while their contract event is not mirrored yet
WAITING_DOC_TTL = 600   # retry waiting documents for up to 10 minutes


def _doc_meta(documents):
    return {
        kind: {'ledger_block': doc['ledger_block'], 'sha256': doc['sha256']}
        for kind, doc in documents.items()
    }


def _known_logs_after(logs, link, after_pos):
    found = []
    for log in logs:
        if log.get('removed', False):
            continue
        try:
            decoded = decode_event_log(log, link)
            if decoded is None:
                continue
            pos = (hex_to_int(log['blockNumber']), hex_to_int(log['logIndex']))
        except (KeyError, ValueError):
            continue
        if after_pos is None or pos > after_pos:
            found.append((pos, log, decoded))
    found.sort(key=lambda item: item[0])
    return found


def fetch_peer_chain(peer):
    """Downloads a peer's chain, stopping once the response grows past MAX_PEER_CHAIN_BYTES."""
    try:
        response = requests.get(f'http://{peer}/chain', timeout=5, stream=True)
        try:
            if response.status_code != 200:
                return None
            declared = response.headers.get('Content-Length')
            if declared is not None and declared.isdigit() and int(declared) > MAX_PEER_CHAIN_BYTES:
                return None
            body = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                body.extend(chunk)
                if len(body) > MAX_PEER_CHAIN_BYTES:
                    return None
        finally:
            response.close()
        chain = json.loads(body).get('chain')
    except (requests.RequestException, ValueError, AttributeError, RecursionError):
        return None
    return chain if isinstance(chain, list) else None


class LedgerNode:
    """Holds one node's blockchain, Ethereum client, wallet, follower and miner state."""

    def __init__(self, config_path, wallet, eth_factory=EthClient, follow=True, mine_interval=1.0):
        self.config_path = config_path
        self.wallet = wallet
        self.node_id = short_fingerprint(wallet['public_key'])
        self.eth_factory = eth_factory
        self.follow = follow
        self.mine_interval = mine_interval
        self.lock = threading.Lock()
        self.blockchain = None
        self.eth = None
        self.instance = None
        self.waiting_documents = {}   # (case_id, kind) -> {case_id, kind, content, added_at}
        self._stop = threading.Event()
        self._threads = []
        self.reload_config_if_needed()

    def reload_config_if_needed(self):
        """Reads config_path; starts a fresh chain whenever the deployment instance changes."""
        if not self.config_path or not os.path.exists(self.config_path):
            return False
        try:
            with open(self.config_path, encoding='utf-8') as f:
                cfg = json.load(f)
            link = link_from_config(cfg)
            rpc_url = cfg.get('rpc')
            if not isinstance(rpc_url, str) or not rpc_url:
                return False
        except (OSError, ValueError, LedgerError):
            return False

        with self.lock:
            if self.instance == link['instance'] and self.blockchain is not None:
                return False
            peers = set(self.blockchain.nodes) if self.blockchain is not None else set()
            eth = self.eth_factory(rpc_url)
            bc = Blockchain(link, eth, node_id=self.node_id)
            bc.nodes = peers
            self.eth = eth
            self.blockchain = bc
            self.instance = link['instance']
            self.waiting_documents = {}
            return True

    def follow_once(self):
        """Mirrors any new Ethereum contract logs after the last mirrored position, then retries waiting docs."""
        self.reload_config_if_needed()
        if not self.follow:
            self.retry_waiting_documents()   # documents still wait for events that arrive through consensus
            return 0
        with self.lock:
            bc = self.blockchain
            eth = self.eth
            instance = self.instance
            if bc is None or eth is None:
                return 0
            try:
                last_pos = bc.state(include_pending=True).last_pos
            except (LedgerError, EthError):
                return 0

        try:
            eth_head = eth.block_number()
            from_block = 0 if last_pos is None else last_pos[0]
            if from_block <= eth_head:
                addrs = [bc.link['registry'], bc.link['oracle'], bc.link['market']]
                logs = eth.get_logs(addrs, from_block, eth_head)
                new_items = _known_logs_after(logs, bc.link, last_pos)
            else:
                new_items = []
        except EthError:
            return 0

        added = 0
        for pos, log, (contract, event, args) in new_items:
            tx_hash = log['transactionHash'].lower()
            block_hash = log['blockHash'].lower()
            try:
                eth_tx = eth.get_transaction(tx_hash)
                eth.get_receipt(tx_hash)
                eth.get_block(pos[0])
            except EthError:
                break
            extra = decode_event_extra(event, eth_tx, bc.link['oracle'])
            data = {
                'contract': contract,
                'event': event,
                'eth_block': pos[0],
                'eth_block_hash': block_hash,
                'tx_hash': tx_hash,
                'log_index': pos[1],
                'args': args,
                'extra': extra,
            }
            tx = make_tx(self.wallet, 'event', data)
            with self.lock:
                if self.instance != instance or self.blockchain is None:
                    return added
                try:
                    self.blockchain.submit_transaction(tx)
                    added += 1
                except LedgerError:
                    pass

        self.retry_waiting_documents()
        return added

    def retry_waiting_documents(self):
        """Submits waiting documents whose required contract event has now been mirrored."""
        now = time()
        submitted = 0
        with self.lock:
            if self.blockchain is None or not self.waiting_documents:
                return 0
            expired = [k for k, v in self.waiting_documents.items() if now - v['added_at'] > WAITING_DOC_TTL]
            for k in expired:
                del self.waiting_documents[k]
            if not self.waiting_documents:
                return 0
            try:
                st = self.blockchain.state(include_pending=True)
            except (LedgerError, EthError):
                return 0
            for key, item in list(self.waiting_documents.items()):
                case = st.cases.get(item['case_id'])
                if not self._doc_event_ready(case, item['kind']):
                    continue
                tx = make_tx(self.wallet, 'document', {
                    'case_id': item['case_id'],
                    'kind': item['kind'],
                    'content': item['content'],
                })
                try:
                    self.blockchain.submit_transaction(tx)
                    submitted += 1
                except LedgerError:
                    pass
                del self.waiting_documents[key]
        return submitted

    @staticmethod
    def _doc_event_ready(case, kind):
        if case is None:
            return False
        if kind == 'llm_transcript':
            return case['llm'] is not None
        return case['dispute'] is not None

    def mine_if_pending(self):
        with self.lock:
            if self.blockchain is None or not self.blockchain.transactions:
                return None
            return self.blockchain.mine()

    def start_background(self):
        def _follow_loop():
            while not self._stop.is_set():
                try:
                    self.follow_once()
                except Exception:
                    pass
                self._stop.wait(1.0)

        def _mine_loop():
            while not self._stop.is_set():
                try:
                    self.mine_if_pending()
                except Exception:
                    pass
                self._stop.wait(max(0.1, self.mine_interval))

        t1 = threading.Thread(target=_follow_loop, name='ledger-follower', daemon=True)
        t2 = threading.Thread(target=_mine_loop, name='ledger-miner', daemon=True)
        t1.start()
        t2.start()
        self._threads = [t1, t2]

    def stop_background(self):
        self._stop.set()


def create_app(node):
    """Builds the Flask application bound to a LedgerNode."""
    app = Flask(__name__, template_folder=os.path.join(HERE, 'templates'))
    app.config['MAX_CONTENT_LENGTH'] = MAX_REQUEST_BYTES

    @app.before_request
    def _refuse_cross_site():
        """Refuses browser requests from other sites on routes that change the node.

        Peers and command line tools send no Origin header and pass. A browser page may call
        these routes only from the web app origins or from this node's own explorer.
        """
        if request.path not in STATE_CHANGING_PATHS or request.method == 'OPTIONS':
            return None
        origin = request.headers.get('Origin')
        if origin is not None:
            if origin in ALLOWED_ORIGINS or origin == f'{request.scheme}://{request.host}':
                return None
            return jsonify({'message': 'Rejected: cross-site request'}), 403
        if request.headers.get('Sec-Fetch-Site', 'none') not in ('same-origin', 'none'):
            return jsonify({'message': 'Rejected: cross-site request'}), 403
        return None

    @app.errorhandler(413)
    def _too_large(_error):
        return jsonify({'message': f'Rejected: request body is larger than {MAX_REQUEST_BYTES} bytes'}), 413

    @app.errorhandler(RecursionError)
    def _too_deep(_error):
        return jsonify({'message': 'Rejected: JSON is nested too deeply'}), 400

    @app.after_request
    def _add_cors(response):
        origin = request.headers.get('Origin')
        if origin in ALLOWED_ORIGINS:
            if request.method == 'GET' or (request.path == '/documents/new' and request.method in ('POST', 'OPTIONS')):
                response.headers['Access-Control-Allow-Origin'] = origin
                response.headers['Vary'] = 'Origin'
                if request.path == '/documents/new' and request.method == 'OPTIONS':
                    response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
                    response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
        return response

    @app.route('/')
    def index():
        return render_template('index.html')

    @app.route('/status')
    def status():
        node.reload_config_if_needed()
        with node.lock:
            bc = node.blockchain
            eth = node.eth
            instance = node.instance
            waiting = len(node.waiting_documents)
            if bc is None:
                return jsonify({
                    'link': None,
                    'instance': None,
                    'length': 0,
                    'pending': 0,
                    'mirrored': None,
                    'eth_head': None,
                    'synced': False,
                    'waiting_documents': waiting,
                }), 200
            length = len(bc.chain)
            pending = len(bc.transactions)
            link = dict(bc.link)
            try:
                mined_pos = bc.state(include_pending=False).last_pos
            except (LedgerError, EthError):
                mined_pos = None

        eth_head = None
        synced = False
        if eth is not None:
            try:
                eth_head = eth.block_number()
                if pending == 0:
                    from_block = 0 if mined_pos is None else mined_pos[0]
                    if from_block <= eth_head:
                        addrs = [link['registry'], link['oracle'], link['market']]
                        logs = eth.get_logs(addrs, from_block, eth_head)
                        synced = len(_known_logs_after(logs, link, mined_pos)) == 0
                    else:
                        synced = True
            except EthError:
                eth_head = None
                synced = False

        mirrored = {'eth_block': mined_pos[0], 'log_index': mined_pos[1]} if mined_pos is not None else None
        return jsonify({
            'link': link,
            'instance': instance,
            'length': length,
            'pending': pending,
            'mirrored': mirrored,
            'eth_head': eth_head,
            'synced': synced,
            'waiting_documents': waiting,
        }), 200

    @app.route('/chain')
    def get_chain():
        with node.lock:
            bc = node.blockchain
            if bc is None:
                return jsonify({'chain': [], 'length': 0, 'hashes': [], 'valid': False}), 200
            return jsonify({
                'chain': bc.chain,
                'length': len(bc.chain),
                'hashes': [bc.hash(b) for b in bc.chain],
                'valid': bc.valid_chain(bc.chain),
            }), 200

    @app.route('/transactions/get')
    def get_transactions():
        with node.lock:
            txs = list(node.blockchain.transactions) if node.blockchain is not None else []
            return jsonify({'transactions': txs}), 200

    @app.route('/transactions/new', methods=['POST'])
    def new_transaction():
        tx = request.get_json(silent=True)
        if not isinstance(tx, dict):
            return jsonify({'message': 'Rejected: send the transaction as a JSON object'}), 400
        with node.lock:
            if node.blockchain is None:
                return jsonify({'message': 'Rejected: node is waiting for deployment config'}), 503
            try:
                block = node.blockchain.submit_transaction(tx)
            except (LedgerError, KeyError, TypeError, ValueError, AttributeError) as error:
                return jsonify({'message': f'Rejected: {error}'}), 406
        return jsonify({'message': f'Transaction will be added to block {block}'}), 201

    @app.route('/mine')
    def mine():
        with node.lock:
            if node.blockchain is None:
                return jsonify({'message': 'Node is waiting for deployment config'}), 503
            block = node.blockchain.mine()
            block_hash = node.blockchain.hash(block)
        return jsonify({
            'message': 'New block created',
            'block_number': block['block_number'],
            'nonce': block['nonce'],
            'previous_hash': block['previous_hash'],
            'hash': block_hash,
            'transactions': len(block['transactions']),
        }), 200

    @app.route('/cases')
    def cases():
        with node.lock:
            bc = node.blockchain
            if bc is None:
                return jsonify({'cases': {}, 'jurors': 0}), 200
            st = bc.state()
            out = {}
            for case_id in sorted(st.cases, key=lambda cid: int(cid)):
                c = st.cases[case_id]
                ev = st.evaluate_case(case_id, bc.eth)
                out[case_id] = {
                    'id': case_id,
                    'question': c['question'],
                    'steps': len(c['steps']),
                    'checks': ev['checks'],
                    'agrees': ev['agrees'],
                    'contract_result': c['contract_result'],
                    'ledger_result': ev['ledger_result'],
                    'documents': _doc_meta(c['documents']),
                }
            return jsonify({'cases': out, 'jurors': len(st.jurors)}), 200

    @app.route('/cases/<case_id>')
    def case_detail(case_id):
        with node.lock:
            bc = node.blockchain
            if bc is None:
                return jsonify({'message': 'Case not found'}), 404
            st = bc.state()
            c = st.cases.get(case_id)
            if c is None:
                return jsonify({'message': 'Case not found'}), 404
            ev = st.evaluate_case(case_id, bc.eth)
            return jsonify({
                'id': case_id,
                'creator': c['creator'],
                'question': c['question'],
                'rules': c['rules'],
                'cutoff': c['cutoff'],
                'window': c['window'],
                'llm': c['llm'],
                'escalated': c['escalated'],
                'dispute': c['dispute'],
                'jury_pool_size': c['jury_pool_size'],
                'draw_block': c['draw_block'],
                'steps': c['steps'],
                'panels': c['panels'],
                'commits': c['commits'],
                'reveals': c['reveals'],
                'contract_result': c['contract_result'],
                'ledger_result': ev['ledger_result'],
                'checks': ev['checks'],
                'agrees': ev['agrees'],
                'documents': _doc_meta(c['documents']),
            }), 200

    @app.route('/documents/<case_id>/<kind>')
    def get_document(case_id, kind):
        with node.lock:
            bc = node.blockchain
            if bc is None:
                return jsonify({'message': 'Document not found'}), 404
            st = bc.state()
            c = st.cases.get(case_id)
            doc = c['documents'].get(kind) if c is not None else None
            if doc is None:
                return jsonify({'message': 'Document not found'}), 404
            content = doc['content']

        if kind == 'llm_transcript':
            resp = Response(content, status=200, mimetype='application/json')
            resp.headers['X-Content-Type-Options'] = 'nosniff'
            return resp

        raw = base64.b64decode(content.encode('ascii'))
        try:
            raw.decode('utf-8')
            mimetype = 'text/plain; charset=utf-8'
        except UnicodeDecodeError:
            mimetype = 'application/octet-stream'
        resp = Response(raw, status=200, mimetype=mimetype)
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        resp.headers['Content-Security-Policy'] = "default-src 'none'; sandbox"
        return resp

    @app.route('/documents/new', methods=['POST', 'OPTIONS'])
    def new_document():
        if request.method == 'OPTIONS':
            return Response('', status=204)
        node.reload_config_if_needed()
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({'message': 'Send JSON {instance, case_id, kind, content}'}), 400
        if set(payload) != {'instance', 'case_id', 'kind', 'content'}:
            return jsonify({'message': 'Rejected: exact keys required are instance, case_id, kind, content'}), 406

        inst = payload['instance']
        raw_case_id = payload['case_id']
        kind = payload['kind']
        content = payload['content']

        if type(raw_case_id) is int and raw_case_id > 0:
            case_id = str(raw_case_id)
        elif isinstance(raw_case_id, str):
            case_id = raw_case_id
        else:
            return jsonify({'message': 'Rejected: invalid case_id'}), 406

        with node.lock:
            if node.blockchain is None or node.instance is None:
                return jsonify({'message': 'Node is waiting for deployment config'}), 409
            if inst != node.instance:
                return jsonify({'message': 'Instance mismatch'}), 409

        if not is_case_id(case_id):
            return jsonify({'message': 'Rejected: invalid case_id'}), 406
        try:
            validate_document_static(case_id, kind, content)
        except LedgerError as error:
            return jsonify({'message': f'Rejected: {error}'}), 406

        with node.lock:
            if node.blockchain is None or inst != node.instance:
                return jsonify({'message': 'Instance mismatch'}), 409
            try:
                st = node.blockchain.state(include_pending=True)
            except (LedgerError, EthError) as error:
                return jsonify({'message': f'Ethereum node not reachable, try again: {error}'}), 503
            case = st.cases.get(case_id)
            if not node._doc_event_ready(case, kind):
                if (case_id, kind) not in node.waiting_documents and len(node.waiting_documents) >= MAX_WAITING_DOCS:
                    return jsonify({'message': 'Too many documents are waiting, try again later'}), 503
                node.waiting_documents[(case_id, kind)] = {
                    'case_id': case_id,
                    'kind': kind,
                    'content': content,
                    'added_at': time(),
                }
                return jsonify({'status': 'waiting', 'message': 'Waiting for contract event to be mirrored'}), 202

            tx = make_tx(node.wallet, 'document', {
                'case_id': case_id,
                'kind': kind,
                'content': content,
            })
            try:
                block = node.blockchain.submit_transaction(tx)
            except LedgerError as error:
                return jsonify({'message': f'Rejected: {error}'}), 406
            node.waiting_documents.pop((case_id, kind), None)
            return jsonify({
                'status': 'accepted',
                'message': f'Document will be added to block {block}',
                'block_number': block,
            }), 201

    @app.route('/nodes/register', methods=['POST'])
    def register_nodes():
        raw = request.form.get('nodes', '')
        if not raw:
            body = request.get_json(silent=True)
            if isinstance(body, dict):
                val = body.get('nodes', '')
                if isinstance(val, list) and all(isinstance(v, str) for v in val):
                    raw = ','.join(val)
                else:
                    raw = val if isinstance(val, str) else ''
        nodes = [n.removeprefix('http://').rstrip('/') for n in raw.replace(' ', '').split(',') if n]
        bad = [n for n in nodes if not NODE_ADDRESS.match(n) or not 0 < int(n.rsplit(':', 1)[1]) < 65536]
        if not nodes or bad:
            return jsonify({'message': 'Give nodes as host:port, separated by commas', 'rejected': bad}), 400
        with node.lock:
            if node.blockchain is None:
                return jsonify({'message': 'Node is waiting for deployment config'}), 503
            node.blockchain.nodes.update(nodes)
            total = sorted(node.blockchain.nodes)
        return jsonify({'message': 'Nodes have been added', 'total_nodes': total}), 200

    @app.route('/nodes/resolve')
    def consensus():
        with node.lock:
            if node.blockchain is None:
                return jsonify({'message': 'Node is waiting for deployment config', 'length': 0}), 503
            peers = sorted(node.blockchain.nodes)
        chains = [chain for chain in map(fetch_peer_chain, peers) if chain is not None]
        with node.lock:
            if node.blockchain is None:
                return jsonify({'message': 'Node is waiting for deployment config', 'length': 0}), 503
            try:
                replaced = node.blockchain.resolve_conflicts(chains)
            except (LedgerError, EthError) as error:
                return jsonify({'message': f'Ethereum node not reachable, try again: {error}'}), 503
            length = len(node.blockchain.chain)
        return jsonify({
            'message': 'Our chain was replaced' if replaced else 'Our chain is authoritative',
            'length': length,
        }), 200

    return app


def main():
    parser = ArgumentParser(description='Run a linked jury ledger node.')
    parser.add_argument('-p', '--port', default=5001, type=int)
    parser.add_argument('--config', default=DEFAULT_CONFIG, help='Path to web/config.json')
    parser.add_argument('--no-follow', action='store_true', help='Disable automatic Ethereum log following')
    parser.add_argument('--mine-interval', default=1.0, type=float, help='Seconds between auto-mining checks')
    args = parser.parse_args()

    wallet_path = os.path.join(HERE, 'data', f'node-{args.port}.json')
    try:
        wallet = load_node_wallet(wallet_path)
    except OSError:
        wallet = new_wallet()

    node = LedgerNode(
        config_path=args.config,
        wallet=wallet,
        follow=not args.no_follow,
        mine_interval=args.mine_interval,
    )
    node.start_background()
    app = create_app(node)
    try:
        app.run(host='127.0.0.1', port=args.port, debug=False, threaded=True)
    finally:
        node.stop_background()


if __name__ == '__main__':
    main()
