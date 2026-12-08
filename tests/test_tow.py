import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from trayloop import audit, storage, tow
from trayloop.demo import (advance_lanes, bench, contention_forecasts, fixture,
                           tow_contention, tow_cutoff, tow_decisions, tow_seed, tow_wait)
from trayloop.validation import Rejected


class TowTests(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(TemporaryDirectory())

    def open_game(self, cutoff_f=5):
        return bench(self.folder, f'tow-{cutoff_f}-{id(self)}', tow_seed(cutoff_f))

    def advance(self, session, ticks, lanes=None):
        advance_lanes(session, ticks, lanes)

    def book(self, session, **data):
        return storage.submit(session.db, 'tow book', session.payload('tow book', **data))

    def test_manifest_eligibility_two_cutoff_games(self):
        for cutoff_f, expected in ((4, 'TOW_MANIFEST_BAG'), (5, 'PROMISED')):
            with self.subTest(cutoff=cutoff_f):
                with bench(self.folder, f'cutoff-{cutoff_f}', tow_seed(cutoff_f)) as session:
                    self.advance(session, 5)
                    forecasts = [[dict(tick=tick, flights=['F', 'G']) for tick in range(6, 11)]]
                    receipt = self.book(session, forecasts=forecasts,
                                        requests=[dict(flight='F', bags=['P1', 'P2'], deadline=10)])
                    self.assertEqual(tow_decisions(receipt), {'F': expected})
                    if expected == 'PROMISED':
                        commitment = next(iter(session.world().tow_commitments.values()))
                        self.assertEqual(commitment['pieces'], ['P1', 'P2'])
                        self.assertEqual(commitment['manifest_tick'], 5)
                    self.assertTrue(audit.verify(session.db)['ok'])

    def test_contention_only_one_flight_signs_under_each_policy(self):
        for policy, winner, loser in (('pieces', 'F', 'G'), ('transfer', 'G', 'F')):
            with self.subTest(policy=policy):
                with bench(self.folder, 'contention-' + policy, tow_seed(5)) as session:
                    tow_contention(session, policy)
                    self.assertTrue(all(check['ok'] for check in session.checks), session.checks)
                    self.assertTrue(audit.verify(session.db)['ok'])
                    view = audit.describe(session.db, flight=winner)
                    self.assertIn(tow.key(winner), view['snapshot']['tow_commitments'])
                    handoffs = view['snapshot']['tow_handoffs']
                    self.assertEqual([row['pieces'] for row in handoffs.values()],
                                     [['P1', 'P2'] if winner == 'F' else ['P3']])

    def test_wait_for_message_branches_hand_off_at_tick_nine_and_ten(self):
        for branch_open, handoff_tick in ((7, 9), (8, 10)):
            with self.subTest(branch_open=branch_open):
                with bench(self.folder, 'wait-' + str(branch_open), tow_seed(5)) as session:
                    tow_wait(session, branch_open)
                    self.assertTrue(all(check['ok'] for check in session.checks), session.checks)
                    self.assertTrue(audit.verify(session.db)['ok'])

    def test_forecast_eliminated_step_is_rejected_and_state_unchanged(self):
        with self.open_game() as session:
            self.advance(session, 5)
            # both forecasts only allow F at tick 6; an actual G message eliminates all
            forecasts = [[dict(tick=6, flights=['F'])], [dict(tick=6, flights=['F'])]]
            self.book(session, forecasts=forecasts,
                      requests=[dict(flight='F', bags=['P1', 'P2'], deadline=10)])
            before = session.world().snapshot()
            payload = session.payload('step', lanes=['G'])
            with self.assertRaisesRegex(Rejected, 'TOW_FORECAST'):
                storage.submit(session.db, 'step', payload)
            self.assertEqual(session.world().snapshot(), before)
            revision = session.world().revision
            # the compatible message is accepted on retry: original tick and truck state intact
            self.advance(session, 1, lanes=['F'])
            self.assertEqual(session.world().revision, revision + 1)
            commitment = next(iter(session.world().tow_commitments.values()))
            self.assertEqual(commitment['state'], tow.DISPATCHED)

    def test_lanes_are_rejected_before_any_book(self):
        with bench(self.folder, 'no-book', fixture('joint')) as session:
            payload = session.payload('step', lanes=['F'])
            with self.assertRaisesRegex(Rejected, 'TOW_INACTIVE'):
                storage.submit(session.db, 'step', payload)
            # plain steps without lanes still advance the legacy bench exactly as before
            revision = session.world().revision
            session.next()
            self.assertEqual(session.world().revision, revision + 1)

    def test_forecasts_only_accepted_on_first_book_and_limits_enforced(self):
        with self.open_game() as session:
            self.advance(session, 5)
            forecasts = [[dict(tick=6, flights=['F'])]]
            requests = [dict(flight='F', bags=['P1', 'P2'], deadline=10)]
            self.book(session, forecasts=forecasts, requests=requests)
            with self.assertRaisesRegex(Rejected, 'TOW_FORECAST'):
                self.book(session, forecasts=forecasts, requests=requests)
            for bad in (
                [],
                [[dict(tick=6, flights=['F'])] for _ in range(5)],
                [[dict(tick=tick, flights=['F']) for tick in range(6, 14)]],
                [[dict(tick=5, flights=['F'])]],
                [[dict(tick=6, flights=['F']), dict(tick=6, flights=['G'])]],
                [[dict(tick=6, flights=['NOPE'])]],
                [[dict(tick=6, flights=['F'])], [dict(tick=7, flights=['F'])]],
            ):
                with self.subTest(bad=bad):
                    with self.assertRaises(Rejected):
                        storage.submit(session.db, 'tow book', session.payload(
                            'tow book', forecasts=bad, requests=requests))

    def test_batch_limits_duplicates_unknown_entities_and_policy(self):
        with self.open_game() as session:
            self.advance(session, 5)
            forecasts = [[dict(tick=tick, flights=['F', 'G']) for tick in range(6, 11)]]
            with self.assertRaisesRegex(Rejected, 'ARRAY'):
                self.book(session, forecasts=forecasts, requests=[])
            with self.assertRaisesRegex(Rejected, 'ARRAY'):
                self.book(session, forecasts=forecasts,
                          requests=[dict(flight='F', bags=['P1'], deadline=10) for _ in range(9)])
            with self.assertRaisesRegex(Rejected, 'DUPLICATE_ENTITY'):
                self.book(session, forecasts=forecasts, requests=[
                    dict(flight='F', bags=['P1'], deadline=10),
                    dict(flight='F', bags=['P2'], deadline=10)])
            with self.assertRaisesRegex(Rejected, 'UNKNOWN_FLIGHT'):
                self.book(session, forecasts=forecasts,
                          requests=[dict(flight='X', bags=['P1'], deadline=10)])
            with self.assertRaisesRegex(Rejected, 'TOW_POLICY'):
                self.book(session, forecasts=forecasts, policy='lucky',
                          requests=[dict(flight='F', bags=['P1'], deadline=10)])
            # an unknown bag cannot be part of the sealed manifest, so the order is refused
            receipt = self.book(session, forecasts=forecasts,
                                requests=[dict(flight='F', bags=['P9'], deadline=10)])
            self.assertEqual(tow_decisions(receipt), {'F': 'TOW_MANIFEST_BAG'})

    def test_amendment_and_locked_flight_rules(self):
        with self.open_game() as session:
            self.advance(session, 5)
            forecasts = [[dict(tick=tick, flights=['F', 'G']) for tick in range(6, 14)]]
            receipt = self.book(session, forecasts=forecasts,
                                requests=[dict(flight='F', bags=['P1', 'P2'], deadline=12)])
            self.assertEqual(tow_decisions(receipt), {'F': 'PROMISED'})
            # a later book may amend the not-yet-dispatched commitment (earlier deadline)
            receipt = self.book(session, requests=[dict(flight='F', bags=['P1', 'P2'], deadline=11)])
            self.assertEqual(tow_decisions(receipt), {'F': 'PROMISED'})
            self.assertEqual(session.world().tow_commitments[tow.key('F')]['deadline'], 11)
            self.advance(session, 1, lanes=['F', 'G'])
            locked = self.book(session, requests=[dict(flight='F', bags=['P1', 'P2'], deadline=12)])
            self.assertEqual(tow_decisions(locked), {'F': 'TOW_LOCKED'})
            self.assertEqual(session.world().tow_commitments[tow.key('F')]['deadline'], 11)
    def test_trip_takes_two_ticks_and_truck_can_redispatch_on_handoff_tick(self):
        with self.open_game() as session:
            self.advance(session, 5)
            forecasts = [[dict(tick=tick, flights=['F', 'G']) for tick in range(6, 14)]]
            self.book(session, forecasts=forecasts, requests=[
                dict(flight='F', bags=['P1', 'P2'], deadline=12),
                dict(flight='G', bags=['P3'], deadline=12)])
            self.advance(session, 1, lanes=['F', 'G'])  # tick 6 dispatch F
            self.assertEqual(session.world().tow_commitments[tow.key('F')]['state'],
                             tow.DISPATCHED)
            self.advance(session, 1, lanes=['F', 'G'])  # tick 7 still in transit
            self.assertEqual(len(session.world().tow_handoffs), 0)
            self.advance(session, 1, lanes=['F', 'G'])  # tick 8 handoff F, truck frees
            self.assertEqual([row['tick'] for row in session.world().tow_handoffs.values()], [8])
            # handoff tick allows a new dispatch in the same step
            self.advance(session, 1, lanes=['F', 'G'])  # tick 9 dispatch G
            self.assertEqual(session.world().tow_commitments[tow.key('G')]['state'],
                             tow.DISPATCHED)
            self.assertEqual(len(session.world().tow_handoffs), 1)  # still in transit at tick 9
            self.advance(session, 1, lanes=['F', 'G'])  # tick 10 handoff G
            self.assertEqual(sorted(row['tick'] for row in session.world().tow_handoffs.values()),
                             [8, 10])
            self.assertTrue(audit.verify(session.db)['ok'])

    def test_mid_trip_closure_does_not_stop_handoff(self):
        with self.open_game() as session:
            self.advance(session, 5)
            forecasts = [[dict(tick=6, flights=['F']), dict(tick=7, flights=[]),
                          dict(tick=8, flights=[])]]
            self.book(session, forecasts=forecasts,
                      requests=[dict(flight='F', bags=['P1', 'P2'], deadline=10)])
            self.advance(session, 1, lanes=['F'])
            self.advance(session, 2, lanes=[])  # closed ticks 7 and 8
            self.assertEqual([row['tick'] for row in session.world().tow_handoffs.values()], [8])

    def test_idempotent_replays_return_original_receipts(self):
        with self.open_game() as session:
            self.advance(session, 5)
            forecasts = [[dict(tick=tick, flights=['F']) for tick in range(6, 11)]]
            payload = session.payload('tow book', forecasts=forecasts,
                                      requests=[dict(flight='F', bags=['P1', 'P2'], deadline=10)])
            first = storage.submit(session.db, 'tow book', payload)
            self.assertEqual(storage.submit(session.db, 'tow book', payload), first)
            step = session.payload('step', lanes=['F'])
            step_receipt = storage.submit(session.db, 'step', step)
            self.assertEqual(storage.submit(session.db, 'step', step), step_receipt)
            with self.assertRaisesRegex(Rejected, 'REQUEST_CONFLICT'):
                storage.submit(session.db, 'tow book', dict(payload, policy='transfer'))

    def test_show_lists_in_transit_and_delivered_boxes(self):
        with self.open_game() as session:
            self.advance(session, 5)
            forecasts = [[dict(tick=tick, flights=['F', 'G']) for tick in range(6, 14)]]
            self.book(session, forecasts=forecasts, requests=[
                dict(flight='F', bags=['P1', 'P2'], deadline=12),
                dict(flight='G', bags=['P3'], deadline=12)])
            self.advance(session, 1, lanes=['F', 'G'])
            view = audit.describe(session.db)
            commitment = view['snapshot']['tow_commitments'][tow.key('F')]
            self.assertEqual((commitment['state'], commitment['dispatch_tick'],
                              commitment['handoff_tick']), ('DISPATCHED', 6, 8))
            self.advance(session, 2, lanes=['F', 'G'])
            view = audit.describe(session.db, flight='F')
            handoff = next(iter(view['snapshot']['tow_handoffs'].values()))
            self.assertEqual((handoff['flight'], handoff['tick'], handoff['pieces']),
                             ('F', 8, ['P1', 'P2']))


if __name__ == '__main__':
    unittest.main()
