import json
from contextlib import contextmanager

from . import loading, storage
from .validation import encode, require
from .world import TABLES


@contextmanager
def replay(db, through=None):
    with storage.connect(':memory:') as copy:
        storage.initialize(copy)
        for revision, request, tick, command, payload, result in storage.journal(db, through):
            error = compare_event(copy, revision, request, tick, command, payload, result)
            if error:
                yield copy, error
                return
        yield copy, None


def compare_event(copy, revision, request, tick, command, payload, result):
    try:
        calculated = storage.submit(copy, command, json.loads(payload))
    except (ValueError, KeyError, TypeError):
        return mismatch(tick, 'requests', request)
    if (revision, request, tick) != (calculated['revision'], calculated['request_id'], calculated['tick']):
        return mismatch(calculated['tick'], 'requests', request)
    if result == encode(calculated):
        return None
    try:
        expected = json.loads(result) if result is not None else None
    except ValueError:
        expected = None
    old = expected.get('decisions', []) if isinstance(expected, dict) else []
    if not isinstance(old, list):
        old = []
    events = calculated['decisions']
    first = next((event for index, event in enumerate(events)
                  if index >= len(old) or encode(event) != encode(old[index])), {})
    return mismatch(tick, 'receipts', first.get('tray', first.get('flight', request)))


def mismatch(tick, table, entity):
    return dict(ok=False, tick=tick, table=table, entity=entity, reason='AUDIT_MISMATCH')


def verify(db):
    storage.check(db)
    with replay(db) as (copy, error):
        if error:
            return error
        actual, expected = storage.read_world(db), storage.read_world(copy)
        differences = []
        for table in TABLES:
            left, right = (dict((i, (v, r)) for i, v, r in conn.execute(
                f'SELECT identity,value,revision FROM {table}')) for conn in (db, copy))
            for identity in left.keys() | right.keys():
                if left.get(identity) != right.get(identity):
                    _, revision = right.get(identity, left.get(identity))
                    row = copy.execute('SELECT tick FROM requests WHERE revision=?', (revision,)).fetchone()
                    differences.append((row[0] if row else actual.tick, table, identity))
        for field in ('tick', 'revision', 'config', 'cursor'):
            if getattr(actual, field) != getattr(expected, field):
                differences.append((0 if field == 'config' else expected.tick, 'scenario', field))
        if differences:
            return mismatch(*min(differences))
        return dict(ok=True, tick=expected.tick, revision=expected.revision, totals=expected.totals())


def related(world, tray, bag, flight):
    bags = {bag} if bag else set()
    trays = {tray} if tray else set()
    if flight:
        bags.update(v['bag'] for v in world.bindings.values() if v['flight'] == flight)
    if tray:
        if tray in world.trays and world.trays[tray]['bag'] is not None:
            bags.add(world.trays[tray]['bag'])
        for table in (world.reads, world.routes, world.handoffs):
            bags.update(v['bag'] for v in table.values() if v['tray'] == tray and v['bag'] is not None)
    trays.update(t['id'] for t in world.trays.values() if t['bag'] in bags)
    for table in (world.reads, world.routes, world.handoffs):
        trays.update(v['tray'] for v in table.values() if v['bag'] in bags)
    flights = {flight} if flight else {v['flight'] for v in world.bindings.values() if v['bag'] in bags}
    return trays, bags, flights


def describe(db, *, tick=None, tray=None, bag=None, flight=None):
    storage.check(db)
    current = storage.read_world(db)
    if tick is not None:
        require(0 <= tick <= current.tick, 'TICK_CONFLICT')
        with replay(db, tick) as (copy, error):
            if error:
                return error
            current = storage.read_world(copy)
    snapshot = current.snapshot()
    rows = list(storage.journal(db, tick))
    if tray or bag or flight:
        for entity, collection, reason in ((tray, current.trays, 'UNKNOWN_TRAY'),
                                           (bag, current.bags, 'UNKNOWN_BAG'),
                                           (flight, current.flights, 'UNKNOWN_FLIGHT')):
            require(entity is None or entity in collection, reason)
        trays, bags, flights = related(current, tray, bag, flight)
        snapshot = dict(snapshot)
        for table in TABLES:
            selected = {}
            for identity, row in snapshot[table].items():
                if (row.get('tray') in trays or row.get('bag') in bags or row.get('flight') in flights or
                        identity in {'trays': trays, 'bags': bags, 'flights': flights}.get(table, ())):
                    selected[identity] = row
            snapshot[table] = selected
        identifiers = trays | bags | flights

        def matches(value):
            if isinstance(value, dict):
                return any(matches(v) for v in value.values())
            if isinstance(value, list):
                return any(matches(v) for v in value)
            return isinstance(value, str) and value in identifiers

        rows = [row for row in rows if matches(json.loads(row[4])) or matches(json.loads(row[5]))]
    return dict(snapshot=snapshot, totals=current.totals(),
                desk=[t['id'] for t in current.segment('E')
                      if t['id'] in snapshot['trays'] and t['x'] == current.config['E']['length']],
                unit_totals={f: loading.totals(current, f) for f in sorted(snapshot['flights'])},
                history=[dict(input=json.loads(payload), receipt=json.loads(result))
                         for _, _, _, _, payload, result in rows])
