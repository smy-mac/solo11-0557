import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from . import audit, loading, storage
from .validation import Rejected, read

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures'


def fixture(name):
    return read(FIXTURES / (name + '.json'))


@contextmanager
def bench(folder, name, data=None):
    path = Path(folder) / (name + '.sqlite')
    counter = 1
    while path.exists():
        path = Path(folder) / (f'{name}-{counter}.sqlite')
        counter += 1
    with storage.connect(path, create=True) as db:
        storage.initialize(db)
        storage.submit(db, 'seed', fixture(name) if data is None else data)
        yield Session(db, path)


class Session:
    def __init__(self, db, path):
        self.db = db
        self.path = path
        self.checks = []

    def world(self):
        return storage.read_world(self.db)

    def payload(self, command, **data):
        world = self.world()
        return dict(request_id=f'{command}-{world.revision + 1}', expected_revision=world.revision,
                    at_tick=world.tick + (command == 'step'), **data)

    def send(self, command, **data):
        return storage.submit(self.db, command, self.payload(command, **data))

    def feed(self, tray='T1', bag='P1', line='A'):
        return self.send('sort feed', tray=tray, bag=bag, line=line)

    def correct(self, tray='T1', flight='G', slot='plus', **kwargs):
        data = dict(line='A', label='new-tag', expected_binding_revision=1, reason='desk reroute')
        data.update(kwargs)
        return self.send('sort correct', tray=tray, flight=flight, slot=slot, **data)

    def next(self, **kwargs):
        return self.send('step', **kwargs)

    def check(self, name, actual, expected):
        self.checks.append(dict(check=name, tick=self.world().tick, actual=actual,
                                expected=expected, ok=actual == expected))

    def reject(self, expected, function, *args, **kwargs):
        initial = self.world().snapshot()
        actual = None
        try:
            function(*args, **kwargs)
        except Rejected as error:
            actual = str(error)
        self.check(expected, actual, expected)
        self.check('unchanged after ' + expected, self.world().snapshot() == initial, True)

    def location(self, tray, section, coordinate):
        row = self.world().trays[tray]
        self.check(tray + ' location', [row['section'], row['x']], [section, coordinate])

    def weight(self, flight, mass, moment, numerator=None, denominator=1):
        self.check(flight + ' measurements', loading.totals(self.world(), flight),
                   dict(mass=mass, moment=moment,
                        center=None if numerator is None else dict(numerator=numerator, denominator=denominator)))


def reason(receipt, action, tray='T1'):
    return next(event['reason'] for event in receipt['decisions']
                if event['action'] == action and event.get('tray') == tray)


def scan(s, mode):
    s.feed()
    data = {} if mode == 'miss' else {'reads': {'T1': 'tag-P1'}}
    if mode in ('lower', 'upper'):
        data['slips'] = {'T1': -2 if mode == 'lower' else 2}
    receipt = s.next(**data)
    s.location('T1', 'A', {'lower': 4, 'upper': 8}.get(mode, 6))
    s.check('read decision', reason(receipt, 'READ'),
            {'miss': 'MISREAD', 'upper': 'WINDOW_MISSED'}.get(mode, 'MATCH'))
    if mode not in ('miss', 'upper'):
        s.check('mature tick', next(iter(s.world().tickets.values()))['mature'], 3 if mode == 'delay' else 2)
    gate = s.next(slips={'T1': 0}) if mode == 'lower' else s.next()
    s.check('frozen route reason', reason(gate, 'FREEZE'),
            {'miss': 'MISREAD', 'upper': 'WINDOW_MISSED', 'delay': 'TICKET_IMMATURE'}.get(mode, 'TICKET_CONSUMED'))
    if mode in ('upper', 'delay', 'miss'):
        s.location('T1', 'E', 0)
        s.reject('NOT_AT_DESK', s.correct)
        s.next()
        s.location('T1', 'E', 3)
        s.next()
        s.location('T1', 'E', 6)
        if mode == 'miss':
            s.reject('BINDING_REVISION', s.correct, expected_binding_revision=2)
            s.correct()
            s.location('T1', 'A', 0)
            s.next(reads={'T1': 'new-tag'})
            s.next()
            s.location('T1', 'M', 0)
            s.next()
            s.next()
            s.weight('G', 2, 4, 2)
            s.check('sealed F empty', s.world().manifests['F']['pieces'], [])
    else:
        s.location('T1', 'M', 0)
        s.next()
        s.location('T1', 'M', 4)
        s.next()
        s.weight('F', 2, 4, 2)
        s.location('T1', 'R', 0)
        s.next()
        s.location('T1', 'R', 3)
        s.next()
        s.location('T1', 'POOL', 0)


def cutoff(s, rejected):
    s.feed()
    s.feed('T2', 'P2', 'B')
    s.next(reads={'T1': 'tag-P1', 'T2': 'tag-P2'})
    s.next()
    s.location('T1', 'M', 0)
    s.check('cursor to B', s.world().cursor, 'B')
    receipt = s.next()
    s.location('T1', 'M', 4)
    s.location('T2', 'B', 10)
    s.check('entry blocked', reason(receipt, 'MERGE_DECISION', 'T2'), 'MERGE_CLEARANCE')
    s.next()
    s.weight('F', 2, 0, 0)
    s.location('T2', 'M', 0)
    s.check('cursor to A', s.world().cursor, 'A')
    s.next()
    s.location('T2', 'M', 4)
    receipt = s.next()
    if not rejected:
        s.weight('F', 4, 4, 1)
        return
    s.check('deadline wins', reason(receipt, 'LOAD_DECISION', 'T2'), 'CUTOFF')
    s.location('T2', 'E', 0)
    manifest = s.world().manifests['F']
    s.check('sealed pieces', [p['bag'] for p in manifest['pieces']], ['P1'])
    s.next()
    s.next()
    s.location('T2', 'E', 6)
    s.correct('T2')
    s.next(reads={'T2': 'new-tag'})
    for _ in range(3):
        s.next()
    s.weight('G', 2, 4, 2)
    s.check('sealed manifest immutable', s.world().manifests['F'], manifest)


def balance(s, rejected):
    s.feed()
    s.next(reads={'T1': 'tag-P1'})
    s.next()
    s.next()
    receipt = s.next()
    if not rejected:
        s.weight('F', 6, -4, -2, 3)
        return
    load = next(d for d in receipt['decisions'] if d['action'] == 'LOAD_DECISION')
    s.check('off-center candidate', load['candidate'], dict(mass=6, moment=4,
            center=dict(numerator=2, denominator=3)))
    s.check('balance rejected', load['reason'], 'OFF_CENTER')
    s.weight('F', 4, -8, -2)
    s.location('T1', 'E', 0)
    s.next()
    s.next()
    s.location('T1', 'E', 6)
    s.correct(flight='F')
    s.next(reads={'T1': 'new-tag'})
    s.next()
    s.next()
    interrupted_load(s)
    s.weight('F', 6, -4, -2, 3)
    s.next()
    s.check('sealed at deadline', s.world().manifests['F']['tick'], 11)


def interrupted_load(s):
    class Interrupted(Exception):
        pass

    def fail():
        raise Interrupted

    data = s.payload('step')
    before = s.world().snapshot()
    try:
        storage.submit(s.db, 'step', data, before_commit=fail)
    except Interrupted:
        pass
    with storage.connect(s.path) as reopened:
        s.check('reopen after interruption', storage.read_world(reopened).snapshot() == before, True)
        s.check('no committed receipt after interruption', reopened.execute(
            'SELECT count(*) FROM requests WHERE request_id=?', (data['request_id'],)).fetchone()[0], 0)
        result = storage.submit(reopened, 'step', data)
        after = storage.read_world(reopened).snapshot()
        s.check('replay identical receipt', storage.submit(reopened, 'step', data), result)
        s.check('replay unchanged snapshot', storage.read_world(reopened).snapshot() == after, True)
        s.check('only one committed receipt', reopened.execute(
            'SELECT count(*) FROM requests WHERE request_id=?', (data['request_id'],)).fetchone()[0], 1)


def backpressure(s):
    for step, (head, tail, old, pieces) in enumerate([
        (('M', 8), ('M', 3), ('R', 3), []), (('R', 0), ('M', 7), ('POOL', 0), ['P1']),
        (('R', 3), ('M', 8), ('POOL', 0), ['P1']), (('POOL', 0), ('R', 0), ('POOL', 0), ['P1', 'P2']),
    ], 1):
        receipt = s.next()
        for identity, position in zip(('T1', 'T2', 'T3'), (head, tail, old)):
            s.location(identity, *position)
        s.check('exact loaded set', sorted(s.world().pieces), pieces)
        s.check('bag-to-tray links', s.world().occupants(),
                {bag: tray for bag, tray in [('P1', 'T1'), ('P2', 'T2')] if bag not in pieces})
        if step in (1, 3):
            s.check('blocked by R', reason(receipt, 'LOAD_DECISION', 'T1' if step == 1 else 'T2'), 'RETURN_FULL')


def tow_seed(cutoff_f):
    data = fixture('backpressure')
    data['flights'][0]['cutoff'] = cutoff_f
    data['flights'][1]['cutoff'] = 5
    data['bags'].append(dict(id='P3', label='tag-P3', mass=2, flight='G', slot='plus'))
    data['loaded'] = ['P3']
    return data


def tow_decisions(receipt):
    return {event['flight']: event['reason'] for event in receipt['decisions']
            if event['action'] == 'TOW_DECISION'}


def advance_lanes(s, ticks, lanes=None):
    for _ in range(ticks):
        payload = s.payload('step')
        if lanes is not None:
            payload['lanes'] = lanes
        storage.submit(s.db, 'step', payload)


def tow_cutoff(s):
    """Sealed manifest decides whether an order can be signed at all."""
    advance_lanes(s, 5)
    forecasts = [[dict(tick=tick, flights=['F', 'G']) for tick in range(6, 11)]]
    receipt = storage.submit(s.db, 'tow book', s.payload(
        'tow book', forecasts=forecasts,
        requests=[dict(flight='F', bags=['P1', 'P2'], deadline=10)]))
    cutoff = s.world().flights['F']['cutoff']
    expected = 'PROMISED' if cutoff == 5 else 'TOW_MANIFEST_BAG'
    s.check('F order against sealed manifest', tow_decisions(receipt), {'F': expected})
    manifest = s.world().manifests['F']
    s.check('F manifest pieces', sorted(piece['bag'] for piece in manifest['pieces']),
            ['P1', 'P2'] if cutoff == 5 else ['P1'])


def contention_forecasts():
    return [[dict(tick=6, flights=['F', 'G']), dict(tick=8, flights=['F'])],
            [dict(tick=6, flights=['F', 'G']), dict(tick=8, flights=['G'])]]


def tow_contention(s, policy):
    """One shared message at tick 6 hides which lane tick 8 will open; only one signs."""
    advance_lanes(s, 5)
    requests = [dict(flight='F', bags=['P1', 'P2'], deadline=10),
                dict(flight='G', bags=['P3'], deadline=10, transfer='tight connection')]
    receipt = storage.submit(s.db, 'tow book', s.payload(
        'tow book', forecasts=contention_forecasts(), requests=requests, policy=policy))
    winner, loser = ('F', 'G') if policy == 'pieces' else ('G', 'F')
    s.check('contention winner under ' + policy, tow_decisions(receipt),
            {winner: 'PROMISED', loser: 'TOW_INFEASIBLE'})
    advance_lanes(s, 1, lanes=['F', 'G'])
    commitment = next(iter(s.world().tow_commitments.values()))
    s.check('winner dispatched at tick 6', (commitment['flight'], commitment['state']),
            (winner, 'DISPATCHED'))
    advance_lanes(s, 1, lanes=[])
    loser_bags = {'F': ['P1', 'P2'], 'G': ['P3']}[loser]
    extra = {'transfer': 'tight connection'} if loser == 'G' else {}
    again = storage.submit(s.db, 'tow book', s.payload(
        'tow book', requests=[dict(flight=loser, bags=loser_bags, deadline=10, **extra)]))
    s.check('loser cannot sign while truck in transit', tow_decisions(again),
            {loser: 'TOW_INFEASIBLE'})
    advance_lanes(s, 1, lanes=['F'])
    handoff = next(iter(s.world().tow_handoffs.values()))
    s.check('single handoff at tick 8 for winner', (handoff['flight'], handoff['tick']), (winner, 8))
    s.check('handoff keeps the sealed manifest pieces', handoff['pieces'],
            ['P1', 'P2'] if winner == 'F' else ['P3'])
    s.check('exactly one handoff recorded', len(s.world().tow_handoffs), 1)


def tow_wait(s, branch_open):
    """F alone is promiseable: the schedule waits for the actual lane message."""
    advance_lanes(s, 5)
    forecasts = [[dict(tick=7, flights=['F']), dict(tick=8, flights=[])],
                 [dict(tick=7, flights=[]), dict(tick=8, flights=['F'])]]
    receipt = storage.submit(s.db, 'tow book', s.payload(
        'tow book', forecasts=forecasts,
        requests=[dict(flight='F', bags=['P1', 'P2'], deadline=10)]))
    s.check('F signs while waiting for the lane message', tow_decisions(receipt), {'F': 'PROMISED'})
    advance_lanes(s, 1, lanes=[])
    if branch_open == 7:
        advance_lanes(s, 1, lanes=['F'])
        advance_lanes(s, 2, lanes=[])
    else:
        advance_lanes(s, 1, lanes=[])
        advance_lanes(s, 1, lanes=['F'])
        advance_lanes(s, 2, lanes=[])
    s.check('handoff lands at the promised tick',
            [row['tick'] for row in s.world().tow_handoffs.values()],
            [9 if branch_open == 7 else 10])


def run_demo():
    scenarios = {}

    def exercise(folder, name, source, function, *args, configure=None):
        data = fixture(source)
        if configure:
            configure(data)
        with bench(folder, name, data) as session:
            function(session, *args)
            session.check('replay audit', audit.verify(session.db)['ok'], True)
            scenarios[name] = dict(assertions=session.checks,
                receipts=[dict(command=row[3], input=json.loads(row[4]),
                               result=json.loads(row[5])) for row in storage.journal(session.db)])

    with TemporaryDirectory(prefix='trayloop-demo-') as folder:
        for mode in ('success', 'miss', 'lower', 'upper', 'delay'):
            def configure(data):
                data['config']['A']['delay'] = 2 if mode == 'delay' else 1
            exercise(folder, 'scan-' + mode, 'joint', scan, mode, configure=configure)
        for name, scenario, rejected in [('cutoff-success', cutoff, False), ('cutoff-reject', cutoff, True),
                                         ('balance-success', balance, False), ('balance-reject', balance, True)]:
            exercise(folder, name, name, scenario, rejected)
        exercise(folder, 'backpressure', 'backpressure', backpressure)

        def configure_cutoff(cutoff_f):
            def configure(data):
                data.update(tow_seed(cutoff_f))
            return configure

        exercise(folder, 'tow-cutoff-4', 'backpressure', tow_cutoff, configure=configure_cutoff(4))
        exercise(folder, 'tow-cutoff-5', 'backpressure', tow_cutoff, configure=configure_cutoff(5))

        def configure_tow(data):
            data.update(tow_seed(5))

        for policy in ('pieces', 'transfer'):
            exercise(folder, 'tow-contention-' + policy, 'backpressure', tow_contention, policy,
                     configure=configure_tow)
        for branch_open in (7, 8):
            exercise(folder, 'tow-wait-' + str(branch_open), 'backpressure', tow_wait, branch_open,
                     configure=configure_tow)
    return dict(ok=all(c['ok'] for s in scenarios.values() for c in s['assertions']), scenarios=scenarios)
