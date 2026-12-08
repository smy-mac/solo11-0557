import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from trayloop import audit, buffer, loading, motion, returns, routing, staged_loading, storage
from trayloop.demo import backpressure, balance, bench, cutoff, fixture, reason, scan


def setUpModule():
    root = Path(__file__).resolve().parents[1]
    for module in (audit, buffer, loading, motion, returns, routing, staged_loading, storage):
        actual = Path(module.__file__).resolve()
        print(f'{module.__name__}.__file__ = {actual}', flush=True)
        if actual.parent != root / 'trayloop':
            raise AssertionError(actual)


class BusinessTests(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(TemporaryDirectory())

    def run_fixture(self, name, function, *args, data=None):
        with bench(self.folder, name, data) as s:
            function(s, *args)
            for result in s.checks:
                self.assertTrue(result['ok'], result)
            self.assertTrue(audit.verify(s.db)['ok'])

    def test_scan_success_and_misread_desk_recovery(self):
        for mode in ('success', 'miss'):
            with self.subTest(mode=mode):
                self.run_fixture('scan-' + mode, scan, mode, data=fixture('joint'))

    def test_window_endpoints_late_ticket_and_same_tick_read_at_gate(self):
        for mode in ('lower', 'upper', 'delay'):
            with self.subTest(mode=mode):
                data = fixture('joint')
                if mode == 'delay':
                    data['config']['A']['delay'] = 2
                self.run_fixture('scan-' + mode, scan, mode, data=data)
        data = fixture('joint')
        data['config']['A']['speed'] = 10
        with bench(self.folder, 'jump', data) as s:
            s.feed()
            receipt = s.next(reads={'T1': 'tag-P1'})
            self.assertEqual(reason(receipt, 'READ'), 'WINDOW_MISSED')
            self.assertEqual(reason(receipt, 'FREEZE'), 'WINDOW_MISSED')
            self.assertEqual(s.world().segment('E')[0]['x'], 0)
            self.assertFalse(s.world().tickets)

    def test_tag_mismatch_invalid_samples_and_desk_atomicity(self):
        with bench(self.folder, 'joint') as s:
            s.feed()
            s.reject('INELIGIBLE_SLIP', s.next, slips={'T2': 0})
            s.reject('INTEGER_RANGE', s.next, slips={'T1': True})
            s.reject('INTEGER_RANGE', s.next, slips={'T1': -3})
            s.reject('INELIGIBLE_READ', s.next, reads={'T2': 'tag-P1'})
            receipt = s.next(reads={'T1': 'tag-P2'})
            self.assertEqual(reason(receipt, 'READ'), 'TAG_MISMATCH')
            s.reject('INELIGIBLE_READ', s.next, reads={'T1': 'tag-P1'})
            s.next()
            s.next()
            s.next()
            s.reject('LABEL_TAKEN', s.correct, label='tag-P2')
            s.reject('UNKNOWN_FLIGHT', s.correct, flight='missing')
            s.reject('UNKNOWN_SLOT', s.correct, slot='missing')
            s.feed('T2', 'P2', 'A')
            s.reject('LINE_FULL', s.correct)
            s.next()
            s.reject('CUTOFF', s.correct, flight='F', line='B')
            payload = s.payload('sort correct', tray='T1', line='B', label='tag-P1', flight='G',
                                slot='plus', reason='target only', expected_binding_revision=1)
            result = storage.submit(s.db, 'sort correct', payload)
            self.assertEqual(storage.submit(s.db, 'sort correct', payload), result)
            self.assertEqual(s.world().binding('P1')['label'], 'tag-P1')
            self.assertEqual(s.world().binding('P1')['origin']['read']['reason'], 'TAG_MISMATCH')
            self.assertEqual(len(s.world().bags), 2)
            self.assertTrue(all(c['ok'] for c in s.checks), s.checks)

    def test_clearance_round_robin_cutoff_and_reassignment(self):
        for rejected in (False, True):
            name = 'cutoff-' + ('reject' if rejected else 'success')
            self.run_fixture(name, cutoff, rejected)

    def test_precise_balance_rejection_and_transaction_recovery(self):
        for rejected in (False, True):
            name = 'balance-' + ('reject' if rejected else 'success')
            self.run_fixture(name, balance, rejected)

    def test_return_backpressure_persistent_positions_and_links(self):
        self.run_fixture('backpressure', backpressure)

    def test_exception_priority_and_frozen_waiting(self):
        seed = fixture('joint')
        seed['config']['bench'] = 'load'
        seed['bags'].append(dict(id='P3', mass=11, label='heavy', flight='G', slot='plus'))
        seed['credentials'] = [dict(id='desk', kind='position', bag='P2', tray='T2', section='E', x=6),
                               dict(id='terminal', kind='position', bag='P3', tray='T3', section='M', x=8)]
        with bench(self.folder, 'priority', seed) as s:
            s.feed()
            s.next()
            receipt = s.next()
            self.assertEqual(reason(receipt, 'LOAD_DECISION', 'T3'), 'OVERWEIGHT')
            self.assertEqual(reason(receipt, 'EXCEPTION_WAIT'), 'EXCEPTION_FULL')
            frozen = next(v for v in s.world().routes.values() if v['tray'] == 'T1')
            s.reject('INELIGIBLE_SLIP', s.next, slips={'T1': 0})
            s.correct('T2', line='B')
            receipt = s.next(reads={'T2': 'new-tag'})
            self.assertEqual(s.world().segment('E')[0]['id'], 'T3')
            self.assertEqual(reason(receipt, 'EXCEPTION_WAIT'), 'EXCEPTION_FULL')
            s.next()
            s.next()
            s.correct('T3', line='B', label='heavy-rerouted')
            s.next()
            self.assertEqual(s.world().segment('E')[0]['id'], 'T1')
            self.assertEqual(s.world().routes[frozen['passage']], frozen)
            self.assertTrue(audit.verify(s.db)['ok'])
            self.assertTrue(all(c['ok'] for c in s.checks), s.checks)
        with bench(self.folder, 'joint') as s:
            s.feed()
            s.feed('T2', 'P2', 'B')
            s.next()
            receipt = s.next()
            self.assertEqual(s.world().segment('E')[0]['id'], 'T1')
            self.assertEqual(reason(receipt, 'EXCEPTION_WAIT', 'T2'), 'EXCEPTION_FULL')
            self.assertEqual(s.world().segment('B')[0]['x'], 10)

    def test_slot_collision_precedes_weight(self):
        seed = fixture('load-bench')
        seed['bags'][1]['slot'] = 'plus'
        seed['loaded'] = ['P2']
        seed['flights'][0]['unit']['max_mass'] = 2
        with bench(self.folder, 'slot', seed) as s:
            s.send('load offer', tray='T1', bag='P1', credential='intake')
            receipt = s.next()
            self.assertEqual(reason(receipt, 'LOAD_DECISION'), 'SLOT_OCCUPIED')
            self.assertEqual(s.world().segment('E')[0]['bag'], 'P1')
            self.assertEqual(loading.totals(s.world(), 'F')['mass'], 2)

    def test_merge_capacity_and_exact_clearance(self):
        for capacity, expected in ((1, 'MERGE_CAPACITY'), (2, 'ADMITTED')):
            seed = fixture('merge-bench')
            seed['config']['M']['capacity'] = capacity
            seed['credentials'].append(dict(id='old', kind='position', tray='T2', bag='P2', section='M', x=1))
            with bench(self.folder, f'merge-{capacity}', seed) as s:
                s.send('merge offer', tray='T1', bag='P1', line='B', credential='intake')
                receipt = s.next()
                decision = next(d for d in receipt['decisions'] if d['action'] == 'MERGE_DECISION')
                self.assertEqual((decision['clearance'], decision['reason']), (5, expected))
                self.assertEqual(s.world().cursor, 'A')
                self.assertEqual(s.world().trays['T1']['section'], 'B' if capacity == 1 else 'M')
                self.assertEqual(bool(s.world().pending), capacity == 1)
                self.assertTrue(audit.verify(s.db)['ok'])

    def test_load_offer_rejects_occupied_terminal_and_insufficient_spacing(self):
        for x, explanation in ((8, 'TERMINAL_OCCUPIED'), (4, 'MERGE_CLEARANCE')):
            seed = fixture('load-bench')
            seed['credentials'].append(dict(id='old', kind='position', tray='T2', bag='P2', section='M', x=x))
            with bench(self.folder, f'load-{x}', seed) as s:
                s.reject(explanation, s.send, 'load offer', tray='T1', bag='P1', credential='intake')
                self.assertTrue(all(c['ok'] for c in s.checks), s.checks)
                self.assertEqual(s.world().trays['T1']['section'], 'POOL')
                self.assertEqual(s.world().bags['P1']['state'], 'WAITING')
        seed = fixture('load-bench')
        seed['flights'][0]['unit']['max_mass'] = 2
        with bench(self.folder, 'exact-mass', seed) as s:
            s.send('load offer', tray='T1', bag='P1', credential='intake')
            self.assertEqual(reason(s.next(), 'LOAD_DECISION'), 'ACCEPTED')
            self.assertEqual(loading.totals(s.world(), 'F')['mass'], 2)

    def test_independent_offers_and_true_pending_state(self):
        for name in ('merge', 'load'):
            with bench(self.folder, name + '-bench') as s:
                def send(file):
                    return storage.submit(s.db, name + ' offer', fixture(name + '-' + file))
                s.reject('BOUNDARY_CREDENTIAL', send, 'failure')
                send('success')
                self.assertTrue(all(c['ok'] for c in s.checks), s.checks)
                if name == 'merge':
                    self.assertEqual(s.world().pending['A']['tray'], 'T1')
                    self.assertEqual(s.world().trays['T1']['x'], 10)
                    s.next()
                    self.assertEqual(s.world().trays['T1']['x'], 0)
                else:
                    self.assertEqual(s.world().segment('M')[0]['x'], 8)
                    s.next()
                    self.assertEqual(s.world().pieces['P1']['slot'], 'plus')
                self.assertTrue(audit.verify(s.db)['ok'])
