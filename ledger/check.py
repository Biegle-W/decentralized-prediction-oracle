"""CLI verifier for a running jury ledger node.

Usage:
  python ledger/check.py --node http://127.0.0.1:5001 --wait 60

Waits until the node reports synced (all known contract events mirrored and mined),
prints one summary line per case, and exits 1 if any case has a mismatch or sync times out.
"""
import argparse
import sys
from time import monotonic, sleep

import requests


def format_case_line(case_id, case):
    """Formats one summary line for a case."""
    checks = case.get('checks') or {}
    parts = []
    for name in ('draw', 'votes', 'result', 'bond', 'payouts'):
        info = checks.get(name) or {}
        status = info.get('status', 'not checked')
        if name == 'result' and case.get('contract_result'):
            cr = case['contract_result']
            parts.append(f'{name} {status} ({cr["outcome"]}, {cr["reason"]})')
        else:
            parts.append(f'{name} {status}')
    docs = case.get('documents') or {}
    if 'llm_transcript' in docs:
        parts.append('transcript archived')
    if 'dispute_evidence' in docs:
        parts.append('evidence archived')
    return f'case {case_id}: ' + ', '.join(parts)


def wait_for_sync(node_url, wait_seconds, get=requests.get, sleeper=sleep):
    """Polls /status until synced is true or wait_seconds elapses."""
    base = node_url.rstrip('/')
    deadline = monotonic() + max(0.0, float(wait_seconds))
    last_error = None
    while True:
        try:
            resp = get(f'{base}/status', timeout=5)
            if resp.status_code == 200:
                status = resp.json()
                if status.get('synced'):
                    return status
                last_error = f'not synced yet (pending={status.get("pending")}, eth_head={status.get("eth_head")})'
            else:
                last_error = f'HTTP {resp.status_code}'
        except (requests.RequestException, ValueError) as exc:
            last_error = str(exc)
        if monotonic() >= deadline:
            raise TimeoutError(f'Ledger node did not sync within {wait_seconds}s: {last_error}')
        sleeper(0.5)


def run_check(node_url, wait_seconds=60, get=requests.get, sleeper=sleep, out=sys.stdout):
    """Runs the check against node_url and returns exit code (0 if all agree, 1 otherwise)."""
    base = node_url.rstrip('/')
    try:
        wait_for_sync(base, wait_seconds, get=get, sleeper=sleeper)
        resp = get(f'{base}/cases', timeout=10)
        resp.raise_for_status()
        payload = resp.json()
    except (TimeoutError, requests.RequestException, ValueError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1

    cases = payload.get('cases') or {}
    any_mismatch = False
    for case_id in sorted(cases, key=lambda cid: int(cid)):
        case = cases[case_id]
        print(format_case_line(case_id, case), file=out)
        if not case.get('agrees', True):
            any_mismatch = True

    return 1 if any_mismatch else 0


def main(argv=None):
    cli = argparse.ArgumentParser(description='Wait for the jury ledger node to sync and check all cases.')
    cli.add_argument('--node', default='http://127.0.0.1:5001', help='Ledger node base URL')
    cli.add_argument('--wait', type=float, default=60, help='Seconds to wait for sync')
    options = cli.parse_args(argv)
    return run_check(options.node, wait_seconds=options.wait)


if __name__ == '__main__':
    sys.exit(main())
