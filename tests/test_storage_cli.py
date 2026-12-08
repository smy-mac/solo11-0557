import json
import sqlite3
import subprocess
import sys
import sysconfig
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from trayloop import audit, storage
from trayloop.demo import bench, fixture
from trayloop.validation import Rejected

ROOT = Path(__file__).resolve().parents[1]


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))

    def test_two_connections_compete_to_correct_cutoff_return(self):
        with bench(self.folder, 'cutoff-reject') as s:
            s.feed()
            s.feed('T2', 'P2', 'B')
            s.next(reads={'T1': 'tag-P1', 'T2': 'tag-P2'})
            for _ in range(7):
                s.next()
            self.assertEqual(s.world().trays['T2']['x'], 6)
            base = s.payload('sort correct', tray='T2', line='B', flight='G', slot='plus',
                             expected_binding_revision=1, reason='reassign cutoff')
            ready = Barrier(2, timeout=5)

            def compete(number):
                with storage.connect(s.path) as db:
                    ready.wait()
                    try:
                        storage.submit(db, 'sort correct', dict(base, request_id=str(number), label=f'new-{number}'))
                    except Rejected as error:
                        return str(error)
                    return 'ACCEPTED'

            with ThreadPoolExecutor(2) as pool:
                self.assertCountEqual(pool.map(compete, (1, 2)), ['ACCEPTED', 'REVISION_CONFLICT'])
            self.assertEqual(s.world().revision, base['expected_revision'] + 1)
            self.assertEqual(s.world().binding('P2')['binding_revision'], 2)
            self.assertEqual(s.world().trays['T2']['section'], 'B')
            self.assertTrue(audit.verify(s.db)['ok'])

    def test_request_conflict_and_historical_query(self):
        with bench(self.folder, 'joint') as s:
            payload = s.payload('sort feed', tray='T1', bag='P1', line='A')
            result = storage.submit(s.db, 'sort feed', payload)
            s.next(reads={'T1': 'tag-P1'})
            s.next()
            self.assertEqual(storage.submit(s.db, 'sort feed', dict(reversed(list(payload.items())))), result)
            with self.assertRaisesRegex(Rejected, 'REQUEST_CONFLICT'):
                storage.submit(s.db, 'sort feed', dict(payload, line='B'))
            view = audit.describe(s.db, tick=1, tray='T1')
            self.assertEqual(view['snapshot']['trays']['T1']['x'], 6)
            self.assertEqual(view['snapshot']['trays']['T1']['section'], 'A')
            self.assertEqual(len(view['history']), 3)
            with self.assertRaisesRegex(Rejected, 'TICK_CONFLICT'):
                storage.submit(s.db, 'step', dict(s.payload('step'), at_tick=9))

    def test_audit_reports_corrupt_current_entity_and_early_event(self):
        with bench(self.folder, 'joint') as s:
            s.feed()
            s.next(reads={'T1': 'tag-P1'})
            row = s.world().trays['T1']
            s.db.execute('UPDATE trays SET value=? WHERE identity=?', (json.dumps(dict(row, x=5)), 'T1'))
            error = audit.verify(s.db)
            self.assertEqual((error['tick'], error['entity'], error['table']), (1, 'T1', 'trays'))
            s.db.execute("UPDATE receipts SET result='{}' WHERE revision=2")
            error = audit.verify(s.db)
            self.assertEqual((error['tick'], error['entity'], error['table']), (0, 'T1', 'receipts'))
            self.assertEqual(s.world().trays['T1']['x'], 5)

    def test_opening_invalid_spacing_and_configuration_roll_back(self):
        data = fixture('backpressure')
        data['credentials'][1]['x'] = 4
        with storage.connect(self.folder / 'bad.sqlite', create=True) as db:
            storage.initialize(db)
            with self.assertRaisesRegex(Rejected, 'SPACING_INVARIANT'):
                storage.submit(db, 'seed', data)
            self.assertEqual(storage.read_world(db).revision, 0)
            self.assertEqual(list(storage.journal(db)), [])
            data = fixture('joint')
            data['config']['A']['length'] = 1_000_001
            with self.assertRaisesRegex(Rejected, 'INTEGER_RANGE'):
                storage.submit(db, 'seed', data)
            data = fixture('joint')
            storage.submit(db, 'seed', data)
            with self.assertRaisesRegex(Rejected, 'ALREADY_SEEDED'):
                storage.submit(db, 'seed', dict(data, request_id='other', expected_revision=1))

    def call(self, *args, status=0):
        result = subprocess.run([sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3'), '-B', '-m', 'trayloop', *args], cwd=ROOT,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, status, result.stderr)
        return json.loads(result.stderr if status else result.stdout)

    def test_cli_all_entrypoints_and_exit_codes(self):
        for name in ('sort', 'merge', 'load'):
            database = ('--db', str(self.folder / (name + '.sqlite')))
            self.call('init', *database)
            self.call('init', *database)
            self.call('seed', *database, '--file', 'fixtures/' + name + '-bench.json')
            if name == 'sort':
                self.call('sort', *database, 'feed', '--file', 'fixtures/scan-feed.json')
                failure = self.call('sort', *database, 'feed', '--file', 'fixtures/sort-failure.json', status=2)
                self.assertEqual(failure['reason'], 'LINE_FULL')
                for file in ('scan-miss', 'scan-gate', 'scan-merge', 'scan-load'):
                    self.call('step', *database, '--file', 'fixtures/' + file + '.json')
                self.call('sort', *database, 'correct', '--file', 'fixtures/sort-correct.json')
            else:
                rejected = self.call(name, *database, 'offer', '--file', 'fixtures/' + name + '-failure.json', status=2)
                self.assertEqual(rejected['reason'], 'BOUNDARY_CREDENTIAL')
                self.call(name, *database, 'offer', '--file', 'fixtures/' + name + '-success.json')
            self.assertTrue(self.call('audit', *database)['ok'])
            self.assertIn('T1', self.call('show', *database, '--tray', 'T1')['snapshot']['trays'])
        self.assertEqual(self.call('audit', '--db', str(self.folder / 'missing'), status=3)['reason'], 'STORAGE')
        data = self.folder / 'bad.json'
        db = self.folder / 'sort.sqlite'
        for body, code in [(' {"x":1,"x":1}', 'DUPLICATE_KEY'), ('{"x":1.0}', 'NON_INTEGER_NUMBER'),
                           ('{"unexpected":true}', 'FIELDS')]:
            data.write_text(body)
            self.assertEqual(self.call('step', '--db', str(db), '--file', str(data), status=2)['reason'], code)
        with sqlite3.connect(db) as conn:
            conn.execute('PRAGMA user_version=3')
        self.assertEqual(self.call('init', '--db', str(db), status=2)['reason'], 'SCHEMA_VERSION')
