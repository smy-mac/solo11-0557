import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from trayloop import audit, loading, storage
from trayloop.demo import Session, fixture
from trayloop.validation import Rejected

UNIT = dict(max_mass=10, center_min=0, center_max=0)
SLOTS = [dict(id='zero', arm=0), dict(id='plus', arm=4), dict(id='minus', arm=-4),
         dict(id='dip', arm=-2), dict(id='qplus', arm=4), dict(id='qminus', arm=-4)]
BAGS = [dict(id='O', mass=1, label='tag-O', flight='F', slot='zero'),
        dict(id='X', mass=1, label='tag-X', flight='F', slot='plus'),
        dict(id='Y', mass=1, label='tag-Y', flight='F', slot='minus'),
        dict(id='Z', mass=2, label='tag-Z', flight='F', slot='dip'),
        dict(id='Q1', mass=1, label='tag-Q1', flight='F', slot='qplus'),
        dict(id='Q2', mass=1, label='tag-Q2', flight='F', slot='qminus')]
GROUPS = [dict(id='Q', bags=['Q1', 'Q2']), dict(id='Y', bags=['Y'], urgent=True)]


def seed_data(cutoff):
    data = fixture('load-bench')
    data['request_id'] = f'staged-{cutoff}'
    data['flights'] = [dict(id='F', cutoff=cutoff, unit=dict(UNIT),
                            slots=[dict(slot) for slot in SLOTS],
                            staged=dict(groups=[dict(group) for group in GROUPS]))]
    data['bags'] = [dict(bag) for bag in BAGS]
    data['loaded'] = ['O']
    data['credentials'] = [dict(id=f'intake-{bag}', kind='load', bag=bag)
                           for bag in ('X', 'Y', 'Z', 'Q1', 'Q2')]
    return data


def decisions(db, action):
    found = []
    for _, _, _, _, _, result in storage.journal(db):
        if result is not None:
            found.extend(event for event in json.loads(result)['decisions'] if event['action'] == action)
    return found


def load_reason(receipt, tray):
    return next(event['reason'] for event in receipt['decisions']
                if event['action'] == 'LOAD_DECISION' and event.get('tray') == tray)


def undominated(fixed, roster, unit, chosen):
    """固定货 fixed=(mass,moment)，roster 为组号到 (urgent,mass,moment)。
    核对所选清单不被另一份可办清单在急转组数和交舱重量上同时不差且至少一项更好。"""
    ids = sorted(roster)
    feasible = []
    for mask in range(1 << len(ids)):
        picked = [ids[i] for i in range(len(ids)) if mask & 1 << i]
        mass = fixed[0] + sum(roster[g][1] for g in picked)
        moment = fixed[1] + sum(roster[g][2] for g in picked)
        if mass > unit['max_mass'] or not unit['center_min'] * mass <= moment <= unit['center_max'] * mass:
            continue
        feasible.append((sum(roster[g][0] for g in picked), mass, frozenset(picked)))
    own = next(entry for entry in feasible if entry[2] == frozenset(chosen))
    return not any(urgent >= own[0] and mass >= own[1] and (urgent, mass) != own[:2]
                   for urgent, mass, _ in feasible)


class StagedLoadingTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))

    def assert_on_rack(self, db, bag, tick):
        world = storage.read_world(db)
        self.assertEqual(world.tick, tick)
        self.assertEqual(world.pieces[bag]['state'], 'STAGED')
        self.assertEqual(world.bags[bag]['state'], 'LOADED')

    def play_through_tick7(self, name, cutoff):
        """开账后第 0 拍直接办 X，第 1、3、5、7 拍步进结束依次办 Y、Z、Q1、Q2，
        走到 Q1 已到架、Q2 已到装载端的第 7 拍，然后关闭账库。"""
        path = self.folder / (name + '.sqlite')
        with storage.connect(path, create=True) as db:
            storage.initialize(db)
            storage.submit(db, 'seed', seed_data(cutoff))
            s = Session(db, path)
            s.send('load offer', tray='T1', bag='X', credential='intake-X')
            receipt = s.next()
            self.assertEqual(load_reason(receipt, 'T1'), 'ACCEPTED')
            self.assert_on_rack(db, 'X', 1)
            world = storage.read_world(db)
            self.assertEqual(loading.totals(world, 'F'),
                             dict(mass=2, moment=4, center=dict(numerator=2, denominator=1)))
            s.send('load offer', tray='T2', bag='Y', credential='intake-Y')
            receipt = s.next()
            self.assertEqual(load_reason(receipt, 'T2'), 'RETURN_FULL')
            self.assertNotIn('Y', storage.read_world(db).pieces)
            s.next()
            self.assert_on_rack(db, 'Y', 3)
            s.send('load offer', tray='T1', bag='Z', credential='intake-Z')
            s.next()
            s.next()
            self.assert_on_rack(db, 'Z', 5)
            s.send('load offer', tray='T2', bag='Q1', credential='intake-Q1')
            s.next()
            s.next()
            self.assert_on_rack(db, 'Q1', 7)
            s.send('load offer', tray='T1', bag='Q2', credential='intake-Q2')
            world = storage.read_world(db)
            self.assertEqual((world.trays['T1']['section'], world.trays['T1']['x']), ('M', 8))
            self.assertEqual(world.bags['Q2']['state'], 'ON_TRAY')
        return path

    def test_cutoff_9_seals_before_return_and_loading(self):
        path = self.play_through_tick7('staged-9', 9)
        with storage.connect(path) as db:
            s = Session(db, path)
            receipt = s.next()
            self.assertEqual(load_reason(receipt, 'T1'), 'RETURN_FULL')
            world = storage.read_world(db)
            self.assertEqual(world.tick, 8)
            self.assertNotIn('Q2', world.pieces)
            self.assertEqual(world.bags['Q2']['state'], 'ON_TRAY')
            self.assertEqual(loading.totals(world, 'F'),
                             dict(mass=6, moment=0, center=dict(numerator=0, denominator=1)))
            receipt = s.next()
            self.assertEqual(load_reason(receipt, 'T1'), 'CUTOFF')
            world = storage.read_world(db)
            manifest = world.manifests['F']
            self.assertEqual([piece['bag'] for piece in manifest['pieces']], ['O', 'X', 'Y'])
            self.assertEqual((manifest['mass'], manifest['moment']), (3, 0))
            self.assertEqual([group['id'] for group in manifest['selected']], ['X', 'Y'])
            self.assertEqual(manifest['held'],
                             [dict(bag='Q1', group='Q', reason='MISSING_MEMBERS'),
                              dict(bag='Z', group='Z', reason='GROUP_NOT_SELECTED')])
            states = {bag: row['state'] for bag, row in world.bags.items()}
            self.assertEqual(states, dict(O='LOADED', X='LOADED', Y='LOADED',
                                          Q1='HELD', Z='HELD', Q2='ON_TRAY'))
            self.assertEqual((world.trays['T1']['section'], world.trays['T1']['bag']), ('E', 'Q2'))
            self.assertTrue(all(piece['state'] == 'SEALED' for piece in world.pieces.values()))
            self.assertEqual(len(decisions(db, 'SEAL')), 1)
            self.assertEqual([(event['bag'], event['reason']) for event in decisions(db, 'GROUND_HOLD')],
                             [('Q1', 'MISSING_MEMBERS'), ('Z', 'GROUP_NOT_SELECTED')])
            seal = decisions(db, 'SEAL')[0]
            self.assertEqual([piece['bag'] for piece in seal['pieces']], ['O', 'X', 'Y'])
            self.assertEqual([entry['bag'] for entry in seal['held']], ['Q1', 'Z'])
            view = audit.describe(db, flight='F')
            self.assertEqual([piece['bag'] for piece in view['snapshot']['manifests']['F']['pieces']],
                             ['O', 'X', 'Y'])
            view = audit.describe(db, bag='Q1')
            self.assertEqual(view['snapshot']['bags']['Q1']['state'], 'HELD')
            self.assertEqual(view['snapshot']['manifests']['F']['held'][0]['bag'], 'Q1')
            view = audit.describe(db, bag='Q2')
            self.assertEqual(view['snapshot']['bags']['Q2']['state'], 'ON_TRAY')
            self.assertNotIn('Q2', view['snapshot']['pieces'])
            with self.assertRaisesRegex(Rejected, 'BAG_NOT_WAITING'):
                s.send('load offer', tray='T2', bag='Q1', credential='intake-Q1')
            roster = {'X': (0, 1, 4), 'Y': (1, 1, -4), 'Z': (0, 2, -4)}
            self.assertTrue(undominated((1, 0), roster, UNIT, {'X', 'Y'}))
            self.assertTrue(audit.verify(db)['ok'])

    def test_cutoff_10_completes_and_seals_full_set(self):
        path = self.play_through_tick7('staged-10', 10)
        with storage.connect(path) as db:
            s = Session(db, path)
            receipt = s.next()
            self.assertEqual(load_reason(receipt, 'T1'), 'RETURN_FULL')
            receipt = s.next()
            self.assertEqual(load_reason(receipt, 'T1'), 'ACCEPTED')
            world = storage.read_world(db)
            self.assertEqual(world.tick, 9)
            self.assertEqual(world.pieces['Q2']['state'], 'STAGED')
            self.assertNotIn('F', world.manifests)
            s.next()
            world = storage.read_world(db)
            self.assertEqual(world.tick, 10)
            manifest = world.manifests['F']
            self.assertEqual([piece['bag'] for piece in manifest['pieces']],
                             ['O', 'Q1', 'Q2', 'X', 'Y'])
            self.assertEqual((manifest['mass'], manifest['moment']), (5, 0))
            self.assertEqual([group['id'] for group in manifest['selected']], ['Q', 'X', 'Y'])
            self.assertEqual(manifest['held'],
                             [dict(bag='Z', group='Z', reason='GROUP_NOT_SELECTED')])
            self.assertEqual(world.bags['Z']['state'], 'HELD')
            self.assertEqual(world.bags['Q2']['state'], 'LOADED')
            self.assertEqual(len(decisions(db, 'SEAL')), 1)
            self.assertEqual(len(decisions(db, 'GROUND_HOLD')), 1)
            roster = {'Q': (0, 2, 0), 'X': (0, 1, 4), 'Y': (1, 1, -4), 'Z': (0, 2, -4)}
            self.assertTrue(undominated((1, 0), roster, UNIT, {'Q', 'X', 'Y'}))
            self.assertTrue(audit.verify(db)['ok'])

    def test_opening_validation(self):
        def variant(groups):
            data = seed_data(9)
            data['flights'][0]['staged'] = dict(groups=groups)
            return data

        cases = [('overlap', variant([dict(id='Q', bags=['Q1', 'Q2']),
                                      dict(id='QY', bags=['Q2', 'Y'])])),
                 ('unknown-member', variant([dict(id='Q', bags=['Q1', 'missing'])])),
                 ('fixed-member', variant(GROUPS + [dict(id='O', bags=['O'])])),
                 ('id-hits-singleton', variant([dict(id='X', bags=['Q1', 'Q2'])])),
                 ('dup-group-id', variant([dict(id='Q', bags=['Q1']), dict(id='Q', bags=['Q2'])])),
                 ('empty-group', variant([dict(id='Q', bags=[])])),
                 ('flag-not-bool', variant([dict(id='Q', bags=['Q1', 'Q2'], urgent=1)]))]
        other = seed_data(9)
        other['flights'].append(dict(id='G', cutoff=20, unit=dict(UNIT),
                                     slots=[dict(id='only', arm=0)]))
        other['bags'].append(dict(id='W', mass=1, label='tag-W', flight='G', slot='only'))
        other['flights'][0]['staged'] = dict(groups=GROUPS + [dict(id='W', bags=['W'])])
        cases.append(('other-flight-member', other))
        crowded = seed_data(9)
        crowded['flights'][0]['staged'] = dict(groups=[])
        for index in range(13):
            crowded['bags'].append(dict(id=f'N{index}', mass=1, label=f'tag-N{index}',
                                        flight='F', slot='zero'))
        cases.append(('too-many-groups', crowded))
        for name, data in cases:
            with self.subTest(name=name):
                expected = 'STAGED_LIMIT' if name == 'too-many-groups' else 'STAGED_GROUP'
                with storage.connect(self.folder / (name + '.sqlite'), create=True) as db:
                    storage.initialize(db)
                    with self.assertRaisesRegex(Rejected, expected):
                        storage.submit(db, 'seed', data)
                    self.assertEqual(storage.read_world(db).revision, 0)
                    self.assertEqual(list(storage.journal(db)), [])


if __name__ == '__main__':
    unittest.main()
