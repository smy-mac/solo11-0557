"""Coverage for the ``sort relabel`` group relabel entry and its step hooks.

Every scenario is driven through the public storage/command entry points with
the repository's stdlib-only stack (unittest + sqlite).  The beat numbering
follows the task brief: seed is tick 0, each ``step`` file advances one tick,
and immediate commands (feed / relabel / correct) use the current tick.
"""

import json
import subprocess
import sys
import sysconfig
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from trayloop import audit, storage
from trayloop.demo import bench, fixture
from trayloop.validation import Rejected

ROOT = Path(__file__).resolve().parents[1]
PASSAGE_T1 = '["T1",1]'
PASSAGE_T2 = '["T2",1]'


def swap_changes(p1_version=1, p2_version=1, p1_label='tag-P2', p2_label='tag-P1'):
    """The canonical P1<->P2 label exchange (bag/flight/slot untouched)."""
    return [
        dict(bag='P1', expected_binding_revision=p1_version, label=p1_label,
             reason='two bag tags were attached to the wrong bags'),
        dict(bag='P2', expected_binding_revision=p2_version, label=p2_label,
             reason='two bag tags were attached to the wrong bags'),
    ]


class RelabelCoreTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))

    def submit_relabel(self, s, request_id, changes, checks=None, *, tick=None,
                       revision=None, extra=None):
        world = s.world()
        payload = dict(request_id=request_id,
                       expected_revision=world.revision if revision is None else revision,
                       at_tick=world.tick if tick is None else tick,
                       changes=changes)
        if checks is not None:
            payload['checks'] = checks
        if extra:
            payload.update(extra)
        return storage.submit(s.db, 'sort relabel', payload)

    def assert_rejected_atomically(self, s, reason, payload):
        before = s.world().snapshot()
        count_before = s.db.execute('SELECT count(*) FROM requests').fetchone()[0]
        try:
            storage.submit(s.db, 'sort relabel', payload)
        except Rejected as error:
            self.assertEqual(str(error), reason)
        else:
            self.fail(f'relabel was accepted, expected {reason}')
        after = s.world().snapshot()
        self.assertEqual(after, before, 'rejected relabel must leave the whole snapshot unchanged')
        self.assertEqual(s.db.execute('SELECT count(*) FROM requests').fetchone()[0], count_before)
        self.assertIsNone(s.db.execute(
            'SELECT 1 FROM requests WHERE request_id=?', (payload['request_id'],)).fetchone())

    def test_swap_appends_bindings_old_rows_and_positions_preserved(self):
        with bench(self.folder, 'joint') as s:
            before = s.world().snapshot()
            receipt = self.submit_relabel(s, 'relabel-swap', swap_changes())
            self.assertEqual(receipt['command'], 'sort relabel')
            self.assertEqual((receipt['tick'], receipt['revision']), (0, 2))
            world = s.world()
            # Both sides append exactly one binding; the opening bindings stay.
            self.assertEqual(world.bags['P1']['binding_revision'], 2)
            self.assertEqual(world.bags['P2']['binding_revision'], 2)
            old_p1 = world.bindings['["P1",1]']
            old_p2 = world.bindings['["P2",1]']
            self.assertEqual((old_p1['label'], old_p1['binding_revision']), ('tag-P1', 1))
            self.assertEqual((old_p2['label'], old_p2['binding_revision']), ('tag-P2', 1))
            new_p1 = world.bindings['["P1",2]']
            new_p2 = world.bindings['["P2",2]']
            self.assertEqual((new_p1['bag'], new_p1['label'], new_p1['flight'], new_p1['slot']),
                             ('P1', 'tag-P2', 'F', 'plus'))
            self.assertEqual((new_p2['bag'], new_p2['label'], new_p2['flight'], new_p2['slot']),
                             ('P2', 'tag-P1', 'F', 'zero'))
            self.assertEqual(new_p1['kind'], 'RELABEL')
            self.assertEqual(new_p1['relabel_revision'], 2)
            self.assertEqual(new_p1['previous'], 1)
            # No tray movement, no passage bump: positions and 通行号 preserved.
            self.assertEqual(world.snapshot()['trays'], before['trays'])
            self.assertEqual(world.trays['T1']['passage'], 0)
            self.assertEqual(world.relabels['relabel-swap']['changes'][0]['to_binding_revision'], 2)
            actions = [d['action'] for d in receipt['decisions']]
            self.assertEqual(actions.count('BINDING'), 2)
            self.assertIn('RELABEL', actions)
            summary = next(d for d in receipt['decisions'] if d['action'] == 'RELABEL')
            self.assertEqual(summary['continuation'], 'NONE')
            self.assertTrue(audit.verify(s.db)['ok'])
            # Same request key resends the original receipt on the live connection.
            payload = dict(request_id='relabel-swap', expected_revision=1, at_tick=0,
                           changes=swap_changes())
            self.assertEqual(storage.submit(s.db, 'sort relabel', payload), receipt)
            self.assertEqual(s.world().revision, 2)
            self.assertEqual(s.db.execute(
                'SELECT count(*) FROM requests WHERE request_id=?', ('relabel-swap',)).fetchone()[0], 1)
            path = s.path
        # Reopen the ledger file and resend verbatim: only the original receipt.
        with storage.connect(path) as db:
            reopened = storage.submit(db, 'sort relabel', payload)
            self.assertEqual(reopened, receipt)
            self.assertEqual(db.execute(
                'SELECT count(*) FROM requests WHERE request_id=?', ('relabel-swap',)).fetchone()[0], 1)
            self.assertTrue(audit.verify(db)['ok'])

    def test_duplicate_label_stale_version_and_loaded_bag_roll_back(self):
        with bench(self.folder, 'joint') as s:
            world = s.world()
            base = dict(request_id='dup-label', expected_revision=world.revision, at_tick=world.tick)
            self.assert_rejected_atomically(s, 'LABEL_TAKEN', dict(base, changes=[
                dict(bag='P1', expected_binding_revision=1, label='same-tag', reason='x'),
                dict(bag='P2', expected_binding_revision=1, label='same-tag', reason='x')]))
            # A new label colliding with an untouched bag's current label is rejected.
            self.assert_rejected_atomically(s, 'LABEL_TAKEN', dict(
                base, request_id='collide-untouched', changes=[
                    dict(bag='P1', expected_binding_revision=1, label='tag-P2', reason='x')]))
            # Any stale expected binding version rejects the whole group.
            self.assert_rejected_atomically(s, 'BINDING_REVISION', dict(
                base, request_id='stale-p1', changes=[
                    dict(bag='P1', expected_binding_revision=2, label='new-P1', reason='x'),
                    dict(bag='P2', expected_binding_revision=1, label='new-P2', reason='x')]))
            self.assert_rejected_atomically(s, 'UNKNOWN_BAG', dict(
                base, request_id='unknown-bag', changes=[
                    dict(bag='PX', expected_binding_revision=1, label='z', reason='x')]))
            # The rejected attempts wrote no request rows and no history.
            self.assertEqual(s.db.execute('SELECT count(*) FROM requests').fetchone()[0], 1)
            self.assertTrue(audit.verify(s.db)['ok'])

        loaded_data = fixture('joint')
        loaded_data['loaded'] = ['P1']  # P1 opens already loaded into F/plus
        with bench(self.folder, 'loaded', data=loaded_data) as s:
            world = s.world()
            self.assertEqual(world.bags['P1']['state'], 'LOADED')
            self.assert_rejected_atomically(s, 'BAG_LOADED', dict(
                request_id='relabel-loaded', expected_revision=world.revision, at_tick=world.tick,
                changes=swap_changes()))
            self.assertEqual(s.world().bags['P1']['binding_revision'], 1)
            self.assertTrue(audit.verify(s.db)['ok'])

    def test_longer_closed_loop_of_three_bags(self):
        data = fixture('joint')
        data['bags'].append(dict(id='P3', label='tag-P3', mass=1, flight='G', slot='plus'))
        with bench(self.folder, 'cycle3', data=data) as s:
            receipt = self.submit_relabel(s, 'cycle-3', [
                dict(bag='P1', expected_binding_revision=1, label='tag-P2', reason='loop'),
                dict(bag='P2', expected_binding_revision=1, label='tag-P3', reason='loop'),
                dict(bag='P3', expected_binding_revision=1, label='tag-P1', reason='loop'),
            ])
            world = s.world()
            self.assertEqual([world.bindings[k]['label'] for k in
                              ('["P1",2]', '["P2",2]', '["P3",2]')],
                             ['tag-P2', 'tag-P3', 'tag-P1'])
            for bag, label in (('P1', 'tag-P1'), ('P2', 'tag-P2'), ('P3', 'tag-P3')):
                self.assertEqual(world.bindings[f'["{bag}",1]']['label'], label)
            self.assertEqual(len({b['label'] for b in world.bindings.values()
                                 if b['binding_revision'] == 2}), 3)
            self.assertEqual(receipt['revision'], 2)
            self.assertTrue(audit.verify(s.db)['ok'])

    def test_field_check_must_match_the_effective_binding(self):
        with bench(self.folder, 'joint') as s:
            s.feed()  # T1 carries P1 on A at x=0, passage 1
            world = s.world()
            good_changes = swap_changes()
            self.assert_rejected_atomically(s, 'CHECK_NOT_EFFECTIVE', dict(
                request_id='check-wrong-label', expected_revision=world.revision, at_tick=world.tick,
                changes=good_changes,
                checks=[dict(tray='T1', passage=1, bag='P1', label='tag-P1')]))
            self.assert_rejected_atomically(s, 'CHECK_NOT_EFFECTIVE', dict(
                request_id='check-wrong-passage', expected_revision=world.revision, at_tick=world.tick,
                changes=good_changes,
                checks=[dict(tray='T1', passage=2, bag='P1', label='tag-P2')]))
            self.assert_rejected_atomically(s, 'CHECK_NOT_EFFECTIVE', dict(
                request_id='check-wrong-bag', expected_revision=world.revision, at_tick=world.tick,
                changes=good_changes,
                checks=[dict(tray='T1', passage=1, bag='P2', label='tag-P1')]))
            self.assert_rejected_atomically(s, 'UNKNOWN_TRAY', dict(
                request_id='check-unknown-tray', expected_revision=world.revision, at_tick=world.tick,
                changes=good_changes,
                checks=[dict(tray='T9', passage=1, bag='P1', label='tag-P2')]))
            # The canonical valid check (integer 通行号) is accepted and stored.
            receipt = self.submit_relabel(s, 'check-valid', good_changes,
                                          checks=[dict(tray='T1', passage=1, bag='P1', label='tag-P2')])
            world = s.world()
            self.assertEqual(len(world.checks), 1)
            check = next(iter(world.checks.values()))
            self.assertEqual((check['tray'], check['passage'], check['passage_no'],
                              check['bag'], check['label'], check['relabel_revision']),
                             ('T1', PASSAGE_T1, 1, 'P1', 'tag-P2', receipt['revision']))
            self.assertTrue(any(d['action'] == 'FIELD_CHECK' and d['authorization']
                                for d in receipt['decisions']))
            self.assertTrue(audit.verify(s.db)['ok'])


class JointWalkthroughTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))

    def submit_relabel(self, s, request_id, changes, checks=None):
        world = s.world()
        payload = dict(request_id=request_id, expected_revision=world.revision,
                       at_tick=world.tick, changes=changes)
        if checks is not None:
            payload['checks'] = checks
        return storage.submit(s.db, 'sort relabel', payload)

    def test_headline_continuation_t1_loads_plus_and_beat5_manifest_has_p1(self):
        """Prompt's chosen approach (per-tray field-check continuation)."""
        with bench(self.folder, 'joint') as s:
            s.feed()  # T1/P1 onto A at tick 0
            read1 = s.next(reads={'T1': 'tag-P1'})  # beat 1: normal read
            self.assertEqual(next(d['reason'] for d in read1['decisions']
                                 if d['action'] == 'READ'), 'MATCH')
            self.assertEqual(s.world().tickets[PASSAGE_T1]['mature'], 2)

            gate2 = s.next()  # beat 2: freeze at A end, arbitrate M entry
            self.assertEqual(next(d['reason'] for d in gate2['decisions']
                                 if d['action'] == 'FREEZE'), 'TICKET_CONSUMED')
            decision = next(d for d in gate2['decisions']
                            if d['action'] == 'MERGE_DECISION' and d['tray'] == 'T1')
            self.assertEqual(decision['reason'], 'ADMITTED')
            self.assertEqual(decision['authority']['kind'], 'TICKET')
            world = s.world()
            self.assertEqual((world.trays['T1']['section'], world.trays['T1']['x']), ('M', 0))
            self.assertEqual(world.cursor, 'B')

            # Same beat (tick 2): exchange P1/P2 labels and verify T1 on site.
            relabel = self.submit_relabel(s, 'relabel-continue', swap_changes(), checks=[
                dict(tray='T1', passage=1, bag='P1', label='tag-P2')])
            self.assertEqual((relabel['tick'], relabel['revision']), (2, 5))
            # The original ticket stays under the old binding, untouched.
            ticket = s.world().tickets[PASSAGE_T1]
            self.assertEqual((ticket['binding_revision'], ticket['label'], ticket['state']),
                             (1, 'tag-P1', 'CONSUMED'))
            self.assertIn('["P1",1]', s.world().bindings)

            s.next()  # beat 3: T1 walks M 0 -> 4
            self.assertEqual((s.world().trays['T1']['section'], s.world().trays['T1']['x']),
                             ('M', 4))

            load4 = s.next()  # beat 4: M end -> loading
            load = next(d for d in load4['decisions'] if d['action'] == 'LOAD_DECISION')
            self.assertEqual(load['reason'], 'ACCEPTED')
            self.assertEqual(load['authority']['kind'], 'FIELD_CHECK')
            self.assertEqual(load['authority']['check']['relabel_request'], 'relabel-continue')
            self.assertEqual(load['authority']['check']['label'], 'tag-P2')
            world = s.world()
            self.assertEqual(world.pieces['P1']['slot'], 'plus')
            self.assertEqual(world.pieces['P1']['flight'], 'F')
            self.assertEqual(world.bags['P1']['state'], 'LOADED')
            self.assertEqual((world.trays['T1']['section'], world.trays['T1']['x'],
                              world.trays['T1']['bag']), ('R', 0, None))

            seal5 = s.next()  # beat 5: cutoff tick seals F
            world = s.world()
            manifest = world.manifests['F']
            self.assertEqual([p['bag'] for p in manifest['pieces']], ['P1'])
            self.assertEqual((manifest['mass'], manifest['moment'], manifest['center']),
                             (2, 4, dict(numerator=2, denominator=1)))
            self.assertEqual(world.flights['F']['state'], 'SEALED')
            self.assertTrue(any(d['action'] == 'SEAL' for d in seal5['decisions']))

            # Read sample, gate verdict and handoffs remain as recorded.
            self.assertEqual(world.reads[PASSAGE_T1]['reason'], 'MATCH')
            self.assertEqual(world.routes[PASSAGE_T1]['reason'], 'TICKET_CONSUMED')
            reasons = [(h['reason'], h['destination']) for h in world.handoffs.values()
                       if h['tray'] == 'T1']
            self.assertIn(('ADMITTED', 'M'), reasons)
            self.assertIn(('UNLOADED', 'R'), reasons)
            self.assertTrue(audit.verify(s.db)['ok'])
            # The pre-relabel ledger (through beat 1) replays cleanly with old bindings.
            with audit.replay(s.db, through=1) as (copy, error):
                self.assertIsNone(error)
                old_world = storage.read_world(copy)
                self.assertEqual(set(old_world.bindings), {'["P1",1]', '["P2",1]'})
                self.assertEqual(old_world.bindings['["P1",1]']['label'], 'tag-P1')

    def test_swap_without_check_on_admitted_t1_goes_to_e_and_empty_seal(self):
        """Checks are optional: with no continuation evidence the already-M
        T1 cannot load on the old correspondence (the re-read alternative)."""
        with bench(self.folder, 'joint-nocheck', data=fixture('joint')) as s:
            s.feed()
            s.next(reads={'T1': 'tag-P1'})  # beat 1
            s.next()  # beat 2: T1 admitted to M@0
            self.submit_relabel(s, 'relabel-no-check', swap_changes())  # no checks
            beat3 = s.next()  # beat 3: M 0 -> 4
            self.assertEqual((s.world().trays['T1']['section'], s.world().trays['T1']['x']),
                             ('M', 4))
            beat4 = s.next()  # beat 4: M end without post-relabel authority
            load = next(d for d in beat4['decisions'] if d['action'] == 'LOAD_DECISION')
            self.assertEqual(load['reason'], 'RELABEL_UNAUTHORIZED')
            self.assertIsNone(load['authority'])
            world = s.world()
            self.assertEqual((world.trays['T1']['section'], world.trays['T1']['x']), ('E', 0))
            self.assertEqual(world.bags['P1']['state'], 'ON_TRAY')
            self.assertEqual(list(world.pieces), [])
            s.next()  # beat 5: F seals empty
            world = s.world()
            self.assertEqual(world.manifests['F']['pieces'], [])
            self.assertTrue(audit.verify(s.db)['ok'])

    def test_second_queued_tray_without_check_cannot_use_old_wait_item(self):
        """Walkthrough 2: both bags fed; only T1's check is reported."""
        with bench(self.folder, 'joint-two', data=fixture('joint')) as s:
            s.feed()
            s.feed('T2', 'P2', 'B')
            s.next(reads={'T1': 'tag-P1', 'T2': 'tag-P2'})  # beat 1
            gate2 = s.next()  # beat 2
            decisions = {(d['tray'], d['reason']): d for d in gate2['decisions']
                         if d['action'] == 'MERGE_DECISION'}
            self.assertEqual(decisions[('T1', 'ADMITTED')]['winner'], 'A')
            self.assertEqual(decisions[('T2', 'ROUND_ROBIN_WAIT')]['winner'], 'A')
            world = s.world()
            self.assertEqual((world.trays['T1']['section'], world.trays['T1']['x']), ('M', 0))
            self.assertEqual((world.trays['T2']['section'], world.trays['T2']['x']), ('B', 10))
            self.assertEqual(set(world.pending), {'B'})

            self.submit_relabel(s, 'relabel-only-t1', swap_changes(), checks=[
                dict(tray='T1', passage=1, bag='P1', label='tag-P2')])

            beat3 = s.next()  # beat 3: the stale B wait item is canceled
            cancel_event = next(d for d in beat3['decisions'] if d['action'] == 'RELABEL_CANCEL')
            self.assertEqual((cancel_event['tray'], cancel_event['reason']),
                             ('T2', 'RELABEL_UNAUTHORIZED'))
            redirect = next(d for d in beat3['decisions'] if d['action'] == 'RELABEL_REDIRECT')
            self.assertEqual(redirect['tray'], 'T2')
            world = s.world()
            self.assertEqual(world.pending, {})
            self.assertEqual((world.trays['T2']['section'], world.trays['T2']['x'],
                              world.trays['T2']['bag']), ('E', 0, 'P2'))
            cancel = world.cancels[PASSAGE_T2]
            self.assertEqual(cancel['state'], 'TRANSFERRED')
            self.assertEqual(cancel['original_route']['destination'], 'M')
            self.assertEqual(cancel['original_route']['reason'], 'TICKET_CONSUMED')
            # The original gate adjudication is untouched.
            self.assertEqual(world.routes[PASSAGE_T2]['destination'], 'M')
            self.assertEqual(world.routes[PASSAGE_T2]['reason'], 'TICKET_CONSUMED')

            load4 = s.next()  # beat 4
            load_t1 = next(d for d in load4['decisions']
                           if d['action'] == 'LOAD_DECISION' and d['tray'] == 'T1')
            self.assertEqual(load_t1['reason'], 'ACCEPTED')
            self.assertEqual(load_t1['authority']['kind'], 'FIELD_CHECK')
            world = s.world()
            self.assertEqual((world.trays['T2']['section'], world.trays['T2']['x']), ('E', 3))
            self.assertEqual(world.occupants(), {'P2': 'T2'})  # T2 still carries its original bag
            self.assertEqual(list(world.pieces), ['P1'])

            s.next()  # beat 5
            world = s.world()
            self.assertEqual([p['bag'] for p in world.manifests['F']['pieces']], ['P1'])
            self.assertEqual((world.trays['T2']['section'], world.trays['T2']['x']), ('E', 6))
            # `show --tray T2` rebuilds the view and exposes the tray, cancel and request.
            view = audit.describe(s.db, tray='T2')
            self.assertEqual(view['snapshot']['trays']['T2']['section'], 'E')
            self.assertIn(PASSAGE_T2, view['snapshot']['cancels'])
            self.assertTrue(any(h['input'].get('request_id') == 'relabel-only-t1'
                                for h in view['history']))
            self.assertTrue(audit.verify(s.db)['ok'])

    def test_second_restore_relabel_without_check_blocks_load_and_empty_seal(self):
        """Walkthrough 3: labels return to the first strings but a new epoch
        has no check; neither the old ticket nor the first check can testify."""
        with bench(self.folder, 'joint-restore', data=fixture('joint')) as s:
            s.feed()
            s.next(reads={'T1': 'tag-P1'})  # beat 1
            s.next()  # beat 2: T1 enters M
            self.submit_relabel(s, 'relabel-first', swap_changes(), checks=[
                dict(tray='T1', passage=1, bag='P1', label='tag-P2')])
            s.next()  # beat 3 ends with T1 at M@4, before loading

            # Second group swaps the strings back; expected versions are now 2; no checks.
            second = self.submit_relabel(s, 'relabel-restore', swap_changes(
                p1_version=2, p2_version=2, p1_label='tag-P1', p2_label='tag-P2'))
            self.assertEqual(second['revision'], 7)
            world = s.world()
            self.assertEqual(world.bindings['["P1",3]']['label'], 'tag-P1')
            self.assertEqual(world.bindings['["P1",3]']['relabel_revision'], 7)
            self.assertEqual(len(world.checks), 1)  # the first verification remains queryable

            blocked4 = s.next()  # beat 4: T1 reaches M end
            load = next(d for d in blocked4['decisions'] if d['action'] == 'LOAD_DECISION')
            self.assertEqual(load['reason'], 'RELABEL_UNAUTHORIZED')
            self.assertIsNone(load['authority'])
            self.assertEqual(load['relabel_revision'], 7)
            world = s.world()
            self.assertNotIn('P1', world.pieces)
            self.assertEqual(world.bags['P1']['state'], 'ON_TRAY')
            self.assertEqual((world.trays['T1']['section'], world.trays['T1']['x'],
                              world.trays['T1']['bag']), ('E', 0, 'P1'))

            s.next()  # beat 5: F seals empty
            world = s.world()
            self.assertEqual(world.manifests['F']['pieces'], [])
            self.assertEqual(world.flights['F']['state'], 'SEALED')
            self.assertEqual((world.trays['T1']['section'], world.trays['T1']['x']), ('E', 3))
            # Old ticket and first check still exist but were not used.
            self.assertEqual(world.tickets[PASSAGE_T1]['binding_revision'], 1)
            self.assertEqual(next(iter(world.checks.values()))['relabel_revision'], 5)
            self.assertTrue(audit.verify(s.db)['ok'])

    def test_load_gate_e_full_keeps_m_end_tray_occupying_space(self):
        """An unauthorized M-end tray takes the exception channel; with E
        full it stays at the M end occupying capacity and retries later."""
        data = fixture('joint')
        data['config']['bench'] = 'load'
        data['bags'].append(dict(id='P3', label='tag-P3', mass=1, flight='G', slot='plus'))
        data['credentials'] = [dict(id='edesk', kind='position', bag='P3', tray='T3',
                                   section='E', x=6)]
        with bench(self.folder, 'm-efull', data=data) as s:
            s.feed()
            s.next(reads={'T1': 'tag-P1'})  # beat 1
            s.next()  # beat 2: T1 enters M@0; T3 occupies E@6
            self.submit_relabel(s, 'relabel-first', swap_changes(), checks=[
                dict(tray='T1', passage=1, bag='P1', label='tag-P2')])
            s.next()  # beat 3: T1 M@4
            self.submit_relabel(s, 'relabel-restore', swap_changes(
                p1_version=2, p2_version=2, p1_label='tag-P1', p2_label='tag-P2'))

            beat4 = s.next()  # beat 4: unauthorized at M end, E full
            load = next(d for d in beat4['decisions'] if d['action'] == 'LOAD_DECISION')
            self.assertEqual(load['reason'], 'RELABEL_UNAUTHORIZED')
            wait = next(d for d in beat4['decisions'] if d['action'] == 'EXCEPTION_WAIT')
            self.assertEqual((wait['tray'], wait['reason'], wait['cause']),
                             ('T1', 'EXCEPTION_FULL', 'RELABEL_UNAUTHORIZED'))
            world = s.world()  # apply() already ran verify(): spacing/capacity hold
            self.assertEqual((world.trays['T1']['section'], world.trays['T1']['x']), ('M', 8))
            self.assertEqual(len(world.segment('M')), 1)
            self.assertEqual((world.trays['T3']['section'], world.trays['T3']['x']), ('E', 6))
            self.assertNotIn('P1', world.pieces)

            # Clear E by correcting the desk tray onto A, then retry the M end.
            s.send('sort correct', tray='T3', line='A', label='tag-P3-new',
                   flight='G', slot='plus', reason='clear E', expected_binding_revision=1)
            beat5 = s.next()  # beat 5: F seals empty; T1 transfers to E
            self.assertTrue(any(d['action'] == 'MOVE' and d.get('tray') == 'T1'
                                and d.get('reason') == 'RELABEL_UNAUTHORIZED'
                                for d in beat5['decisions']))
            world = s.world()
            self.assertEqual((world.trays['T1']['section'], world.trays['T1']['x']), ('E', 0))
            self.assertEqual(world.manifests['F']['pieces'], [])
            self.assertTrue(audit.verify(s.db)['ok'])

    def test_e_full_keeps_entity_in_place_and_retries_when_e_clears(self):
        data = fixture('joint')
        data['config']['bench'] = 'load'  # position opening credentials are for independent benches
        data['bags'].append(dict(id='P3', label='tag-P3', mass=1, flight='G', slot='plus'))
        data['credentials'] = [dict(id='edesk', kind='position', bag='P3', tray='T3',
                                   section='E', x=6)]
        with bench(self.folder, 'efull', data=data) as s:
            s.feed()
            s.feed('T2', 'P2', 'B')
            s.next(reads={'T1': 'tag-P1', 'T2': 'tag-P2'})
            s.next()  # beat 2: T1 M@0, T2 queued B@10; T3 occupies E@6
            self.submit_relabel(s, 'relabel-efull', swap_changes(), checks=[
                dict(tray='T1', passage=1, bag='P1', label='tag-P2')])

            beat3 = s.next()  # beat 3: T2 blocked but E is full
            wait = next(d for d in beat3['decisions'] if d['action'] == 'EXCEPTION_WAIT')
            self.assertEqual((wait['tray'], wait['reason'], wait['cause']),
                             ('T2', 'EXCEPTION_FULL', 'RELABEL_UNAUTHORIZED'))
            world = s.world()
            self.assertEqual((world.trays['T2']['section'], world.trays['T2']['x']), ('B', 10))
            self.assertEqual((world.trays['T3']['section'], world.trays['T3']['x']), ('E', 6))
            self.assertEqual(world.cancels[PASSAGE_T2]['state'], 'WAITING')
            self.assertEqual(world.pending, {})

            # Clear E: correct the desk tray T3 back onto the empty A line.
            s.send('sort correct', tray='T3', line='A', label='tag-P3-corrected',
                   flight='G', slot='plus', reason='clear exception desk',
                   expected_binding_revision=1)
            self.assertEqual(s.world().trays['T3']['section'], 'A')

            beat4 = s.next()  # beat 4: retry transfers T2; T1 loads with its check
            self.assertTrue(any(d['action'] == 'RELABEL_REDIRECT' and d['tray'] == 'T2'
                                for d in beat4['decisions']))
            world = s.world()
            self.assertEqual((world.trays['T2']['section'], world.trays['T2']['x']), ('E', 0))
            self.assertEqual(world.cancels[PASSAGE_T2]['state'], 'TRANSFERRED')
            self.assertEqual(world.pieces['P1']['slot'], 'plus')
            self.assertTrue(audit.verify(s.db)['ok'])

    def test_unread_tray_reads_new_label_and_ticket_authorizes_without_check(self):
        with bench(self.folder, 'joint-unread', data=fixture('joint')) as s:
            s.feed()  # T1 at A@0, before the read point
            self.submit_relabel(s, 'relabel-before-read', swap_changes())  # no checks
            read1 = s.next(reads={'T1': 'tag-P2'})  # beat 1 reads the NEW label
            read = next(d for d in read1['decisions'] if d['action'] == 'READ')
            self.assertEqual(read['reason'], 'MATCH')
            self.assertEqual(read['binding_revision'], 2)
            self.assertEqual(s.world().tickets[PASSAGE_T1]['binding_revision'], 2)

            gate2 = s.next()  # beat 2: freeze under the new binding and admit
            merge = next(d for d in gate2['decisions']
                          if d['action'] == 'MERGE_DECISION' and d['tray'] == 'T1')
            self.assertEqual(merge['reason'], 'ADMITTED')
            self.assertEqual(merge['authority']['kind'], 'TICKET')
            self.assertEqual(s.world().trays['T1']['section'], 'M')
            s.next()  # beat 3: M@4
            load4 = s.next()  # beat 4
            load = next(d for d in load4['decisions'] if d['action'] == 'LOAD_DECISION')
            self.assertEqual(load['reason'], 'ACCEPTED')
            self.assertEqual(load['authority']['kind'], 'TICKET')
            self.assertEqual(s.world().pieces['P1']['slot'], 'plus')
            self.assertTrue(audit.verify(s.db)['ok'])


class RelabelCliTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.folder / 'cli-relabel.sqlite'

    def call(self, *args, status=0):
        executable = sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3')
        result = subprocess.run([executable, '-B', '-m', 'trayloop', *args], cwd=ROOT,
                               capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, status, result.stderr)
        return json.loads(result.stderr if status else result.stdout)

    def write_json(self, name, body):
        path = self.folder / name
        path.write_text(json.dumps(body), encoding='utf-8')
        return path

    def test_cli_relabel_entry_idempotent_reopen_show_and_audit(self):
        db_args = ('--db', str(self.db))
        self.call('init', *db_args)
        self.call('seed', *db_args, '--file', 'fixtures/joint.json')
        self.call('sort', *db_args, 'feed', '--file', 'fixtures/scan-feed.json')
        step1 = self.write_json('step1.json', dict(
            request_id='cli-step1', expected_revision=2, at_tick=1,
            reads={'T1': 'tag-P1'}))
        self.call('step', *db_args, '--file', str(step1))
        self.call('step', *db_args, '--file', 'fixtures/scan-gate.json')  # rev 3 -> 4, tick 2

        relabel_file = self.write_json('relabel.json', dict(
            request_id='cli-relabel-swap', expected_revision=4, at_tick=2,
            changes=swap_changes(),
            checks=[dict(tray='T1', passage=1, bag='P1', label='tag-P2')]))
        receipt = self.call('sort', *db_args, 'relabel', '--file', str(relabel_file))
        self.assertEqual(receipt['revision'], 5)
        self.assertTrue(any(d['action'] == 'FIELD_CHECK' for d in receipt['decisions']))
        # A fresh CLI process reopens the ledger and resends verbatim -> same receipt only.
        replay = self.call('sort', *db_args, 'relabel', '--file', str(relabel_file))
        self.assertEqual(replay, receipt)

        for name, revision, tick in (('step3.json', 5, 3), ('step4.json', 6, 4),
                                      ('step5.json', 7, 5)):
            self.call('step', *db_args, '--file', str(self.write_json(
                name, dict(request_id='cli-' + name, expected_revision=revision, at_tick=tick))))
        load_receipt = self.call('show', *db_args, '--tick', '4')
        load_event = next(d for h in load_receipt['history'] for d in h['receipt']['decisions']
                          if d['action'] == 'LOAD_DECISION' and d.get('tray') == 'T1')
        self.assertEqual(load_event['reason'], 'ACCEPTED')
        self.assertEqual(load_event['authority']['kind'], 'FIELD_CHECK')
        show_bag = self.call('show', *db_args, '--bag', 'P1')
        self.assertEqual(show_bag['snapshot']['pieces']['P1']['slot'], 'plus')
        self.assertEqual([p['bag'] for p in show_bag['snapshot']['manifests']['F']['pieces']], ['P1'])
        self.assertTrue(self.call('audit', *db_args)['ok'])

        # A later group that collides with a loaded bag's current label is
        # rejected exit 2 and changes nothing (P1 is loaded by beat 4).
        bad = self.write_json('relabel-bad.json', dict(
            request_id='cli-relabel-bad', expected_revision=8, at_tick=5,
            changes=[dict(bag='P2', expected_binding_revision=2, label='tag-P2',
                          reason='collides with loaded P1 current label')]))
        failure = self.call('sort', *db_args, 'relabel', '--file', str(bad), status=2)
        self.assertEqual(failure['reason'], 'LABEL_TAKEN')
        show = self.call('show', *db_args)
        self.assertEqual(show['snapshot']['revision'], 8)
        self.assertTrue(self.call('audit', *db_args)['ok'])


if __name__ == '__main__':
    unittest.main()
