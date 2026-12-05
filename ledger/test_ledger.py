"""Tests for the jury ledger. Run: python -m unittest -v (inside ledger/)."""
import copy
import unittest

from ledger import GENESIS, Blockchain, LedgerError, MINING_DIFFICULTY
from wallet import identity_fingerprint, make_tx, new_wallet, reveal_tx, sealed_vote

PEPPER = 'demo pepper'
REGISTRAR, ORGANIZER = new_wallet(), new_wallet()
JURORS = [new_wallet() for _ in range(12)]
CASE = 'case-6'


def fresh_chain(jurors=JURORS):
    bc = Blockchain(REGISTRAR['public_key'], ORGANIZER['public_key'])
    for i, j in enumerate(jurors):
        bc.submit_transaction(make_tx(REGISTRAR, 'register_juror', {
            'juror_public_key': j['public_key'], 'identity_hash': identity_fingerprint(f'ID-{i}', PEPPER)}))
    bc.mine()
    return bc


def opened_case(bc=None, llm_answer='Yes'):
    bc = bc or fresh_chain()
    bc.submit_transaction(make_tx(ORGANIZER, 'open_case', {
        'case_id': CASE, 'question': 'Did Station North record at least 25 mm?', 'llm_answer': llm_answer}))
    bc.mine()
    return bc


def wallet_of(public_key):
    return next(j for j in JURORS if j['public_key'] == public_key)


def vote(bc, votes):
    """votes: list of 10 answers (or None) for panel 1 then panel 2."""
    panels = bc.state().cases[CASE]['panels']
    drawn = [wallet_of(k) for k in panels[0] + panels[1]]
    salts = {}
    for w, v in zip(drawn, votes):
        if v:
            tx, salts[w['public_key']] = sealed_vote(CASE, v, w)
            bc.submit_transaction(tx)
    bc.mine()
    for w, v in zip(drawn, votes):
        if v:
            bc.submit_transaction(reveal_tx(CASE, v, salts[w['public_key']], w))
    bc.mine()
    return drawn


class BlocksAndChain(unittest.TestCase):

    def test_genesis_and_links(self):
        bc = fresh_chain()
        self.assertEqual(bc.chain[0], GENESIS)
        self.assertEqual(bc.chain[1]['previous_hash'], bc.hash(bc.chain[0]))
        self.assertEqual([b['block_number'] for b in bc.chain], [1, 2])
        self.assertTrue(bc.valid_chain(bc.chain))

    def test_every_block_hash_starts_with_zeros(self):
        bc = opened_case()
        for block in bc.chain[1:]:
            self.assertTrue(bc.hash(block).startswith('0' * MINING_DIFFICULTY))
            self.assertTrue(bc.valid_proof(block))
        # A nonce that does not give the zeros is rejected.
        block = copy.deepcopy(bc.chain[-1])
        while bc.valid_proof(block):
            block['nonce'] += 1
        self.assertFalse(bc.valid_chain(bc.chain[:-1] + [block]))

    def test_changed_time_or_number_breaks_the_chain(self):
        # The proof of work covers the whole block, so even the time of the newest block
        # (which seeds the jury draw) cannot be changed without mining again.
        bc = opened_case()
        for field, value in (('timestamp', 12345), ('block_number', 99)):
            bad = copy.deepcopy(bc.chain)
            bad[-1][field] = value
            while bc.valid_proof(bad[-1]):    # skip the rare value that happens to fit
                bad[-1][field] += 1
            self.assertFalse(bc.valid_chain(bad))

    def test_genesis_cannot_be_replaced(self):
        bc = fresh_chain()
        bad = copy.deepcopy(bc.chain)
        bad[0]['transactions'] = copy.deepcopy(bc.chain[1]['transactions'][:1])
        self.assertFalse(bc.valid_chain(bad))

    def test_reward_must_be_the_standard_one(self):
        bc = fresh_chain()
        bad = copy.deepcopy(bc.chain)
        bad[1]['transactions'][-1]['body']['data']['amount'] = 10 ** 9
        block = bad[1]
        block['nonce'] = 0
        while not bc.valid_proof(block):       # even with a fresh proof of work
            block['nonce'] += 1
        self.assertFalse(bc.valid_chain(bad))

    def test_malformed_chain_is_invalid_not_a_crash(self):
        bc = fresh_chain()
        for bad in (None, [], [1, 2], [GENESIS, {}], [GENESIS, {'previous_hash': 'x'}], 'chain'):
            self.assertFalse(bc.valid_chain(bad))

    def test_tampered_block_breaks_the_chain(self):
        bc = opened_case()
        bad = copy.deepcopy(bc.chain)
        bad[2]['transactions'][0]['body']['data']['llm_answer'] = 'No'
        self.assertFalse(bc.valid_chain(bad))

    def test_changed_previous_hash_breaks_the_chain(self):
        bc = opened_case()
        bad = copy.deepcopy(bc.chain)
        bad[2]['previous_hash'] = '0' * 64
        self.assertFalse(bc.valid_chain(bad))


class Signatures(unittest.TestCase):

    def test_forged_signature_rejected(self):
        bc = fresh_chain()
        tx = make_tx(ORGANIZER, 'open_case', {'case_id': CASE, 'question': 'Q', 'llm_answer': 'Yes'})
        tx['body']['data']['llm_answer'] = 'No'      # changed after signing
        with self.assertRaisesRegex(LedgerError, 'Invalid signature'):
            bc.submit_transaction(tx)

    def test_only_verifier_registers_jurors(self):
        bc = fresh_chain()
        outsider = new_wallet()
        tx = make_tx(outsider, 'register_juror', {'juror_public_key': outsider['public_key'], 'identity_hash': 'x'})
        with self.assertRaisesRegex(LedgerError, 'Only the identity verifier'):
            bc.submit_transaction(tx)

    def test_malformed_or_bad_key_rejected(self):
        bc = fresh_chain()
        bad_key = make_tx(REGISTRAR, 'register_juror', {'juror_public_key': 'abcd', 'identity_hash': 'x'})
        with self.assertRaisesRegex(LedgerError, 'Not a valid RSA public key'):
            bc.submit_transaction(bad_key)
        extra_field = make_tx(ORGANIZER, 'open_case', {'case_id': CASE, 'question': 'Q', 'llm_answer': 'Yes', 'x': 'y'})
        not_text = make_tx(ORGANIZER, 'open_case', {'case_id': 7, 'question': 'Q', 'llm_answer': 'Yes'})
        for tx in (extra_field, not_text, {'body': {'type': 'commit'}}):
            with self.assertRaises(LedgerError):
                bc.submit_transaction(tx)

    def test_one_person_one_registration(self):
        bc = fresh_chain()
        extra = new_wallet()
        tx = make_tx(REGISTRAR, 'register_juror', {
            'juror_public_key': extra['public_key'], 'identity_hash': identity_fingerprint('id-0 ', PEPPER)})
        with self.assertRaisesRegex(LedgerError, 'already registered'):
            bc.submit_transaction(tx)


class JuryRules(unittest.TestCase):

    def test_needs_ten_jurors(self):
        bc = fresh_chain(JURORS[:9])
        with self.assertRaisesRegex(LedgerError, 'Not enough jurors'):
            bc.submit_transaction(make_tx(ORGANIZER, 'open_case', {'case_id': CASE, 'question': 'Q', 'llm_answer': 'Yes'}))

    def test_jury_drawn_from_block_hash(self):
        bc = opened_case()
        panels = bc.state().cases[CASE]['panels']
        flat = panels[0] + panels[1]
        self.assertEqual(len(flat), 10)
        self.assertEqual(len(set(flat)), 10)

    def test_non_drawn_wallet_cannot_vote(self):
        bc = opened_case()
        panels = bc.state().cases[CASE]['panels']
        outsider = next(j for j in JURORS if j['public_key'] not in panels[0] + panels[1])
        tx, _ = sealed_vote(CASE, 'Yes', outsider)
        with self.assertRaisesRegex(LedgerError, 'Only the 10 drawn jurors'):
            bc.submit_transaction(tx)

    def test_reveal_must_match_sealed_vote(self):
        bc = opened_case()
        juror = wallet_of(bc.state().cases[CASE]['panels'][0][0])
        tx, salt = sealed_vote(CASE, 'Yes', juror)
        bc.submit_transaction(tx)
        bc.mine()
        with self.assertRaisesRegex(LedgerError, 'does not match'):
            bc.submit_transaction(reveal_tx(CASE, 'No', salt, juror))

    def test_no_reveal_while_others_still_commit(self):
        bc = opened_case()
        juror = wallet_of(bc.state().cases[CASE]['panels'][0][0])
        tx, salt = sealed_vote(CASE, 'Yes', juror)
        bc.submit_transaction(tx)
        with self.assertRaisesRegex(LedgerError, 'Reveals go in the second block'):
            bc.submit_transaction(reveal_tx(CASE, 'Yes', salt, juror))
        bc.mine()
        late = wallet_of(bc.state().cases[CASE]['panels'][0][1])
        with self.assertRaisesRegex(LedgerError, 'Sealed votes go in the block right after'):
            bc.submit_transaction(sealed_vote(CASE, 'Yes', late)[0])
        self.assertFalse(bc.tally(CASE)['final'])     # no result while voting is open

    def test_one_commit_per_juror(self):
        bc = opened_case()
        juror = wallet_of(bc.state().cases[CASE]['panels'][1][0])
        bc.submit_transaction(sealed_vote(CASE, 'Yes', juror)[0])
        with self.assertRaisesRegex(LedgerError, 'Already committed'):
            bc.submit_transaction(sealed_vote(CASE, 'No', juror)[0])

    def test_both_panels_four_of_five_certify(self):
        bc = opened_case(llm_answer='Yes')
        vote(bc, ['No'] * 4 + ['Yes'] + ['No'] * 4 + [None])
        self.assertEqual(bc.tally(CASE)['outcome'], 'No')
        self.assertTrue(bc.valid_chain(bc.chain))

    def test_without_agreement_llm_answer_stands(self):
        bc = opened_case(llm_answer='Yes')
        vote(bc, ['No'] * 5 + ['No', 'No', 'No', 'Yes', 'Yes'])
        result = bc.tally(CASE)
        self.assertEqual(result['outcome'], 'Yes')
        self.assertIn('LLM answer stands', result['reason'])

    def test_escalated_case_without_agreement_is_unresolved(self):
        bc = opened_case(llm_answer='Unresolved')
        vote(bc, ['Yes'] * 5 + ['No'] * 5)
        result = bc.tally(CASE)
        self.assertEqual(result['outcome'], 'Unresolved')
        self.assertIn('refund', result['reason'])


class Consensus(unittest.TestCase):

    def test_longest_valid_chain_wins(self):
        a = opened_case()
        b = Blockchain(REGISTRAR['public_key'], ORGANIZER['public_key'], 'b')
        self.assertTrue(b.resolve_conflicts([a.chain]))
        self.assertEqual(b.chain, a.chain)

    def test_pending_transactions_survive_a_chain_switch(self):
        a = opened_case()
        b = Blockchain(REGISTRAR['public_key'], ORGANIZER['public_key'], 'b')
        extra = new_wallet()
        b.submit_transaction(make_tx(REGISTRAR, 'register_juror', {
            'juror_public_key': extra['public_key'], 'identity_hash': identity_fingerprint('ID-99', PEPPER)}))
        self.assertTrue(b.resolve_conflicts([a.chain]))
        self.assertEqual(len(b.transactions), 1)

    def test_longer_but_invalid_chain_is_ignored(self):
        a = opened_case()
        bad = copy.deepcopy(a.chain)
        bad[1]['transactions'][0]['body']['data']['identity_hash'] = 'forged'
        b = Blockchain(REGISTRAR['public_key'], ORGANIZER['public_key'], 'b')
        self.assertFalse(b.resolve_conflicts([bad]))
        self.assertEqual(len(b.chain), 1)


if __name__ == '__main__':
    unittest.main()
