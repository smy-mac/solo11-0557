from dataclasses import dataclass, field

from .validation import REV_LIMIT, integer, require

TABLES = ('trays', 'bags', 'bindings', 'flights', 'units', 'slots', 'pieces',
          'reads', 'tickets', 'routes', 'pending', 'manifests', 'handoffs', 'credentials',
          'tow_forecasts', 'tow_messages', 'tow_commitments', 'tow_handoffs')


def key(*parts):
    from .validation import encode
    return encode(parts)


@dataclass
class World:
    tick: int = 0
    revision: int = 0
    config: dict = field(default_factory=dict)
    cursor: str = 'A'
    entities: dict = field(default_factory=lambda: {name: {} for name in TABLES})
    decisions: list = field(default_factory=list)

    def __getattr__(self, name):
        if name in TABLES:
            return self.entities[name]
        raise AttributeError(name)

    def segment(self, section):
        return sorted((t for t in self.trays.values() if t['section'] == section),
                      key=lambda t: (-t['x'], t['id']))

    def emit(self, action, **details):
        self.decisions.append(dict(action=action, tick=self.tick, revision=self.revision, **details))

    def move(self, tray, section, x, reason):
        origin = [tray['section'], tray['x']]
        tray.update(section=section, x=x)
        self.emit('MOVE', tray=tray['id'], bag=tray['bag'], origin=origin,
                  destination=[section, x], reason=reason)

    def handoff(self, tray, section, reason, *, unloaded_bag=None):
        index = key(self.revision, len(self.decisions))
        self.handoffs[index] = dict(tray=tray['id'], bag=unloaded_bag if unloaded_bag is not None else tray['bag'],
                                    origin=tray['section'], destination=section,
                                    reason=reason, tick=self.tick)
        self.move(tray, section, 0, reason)

    def passage(self, tray):
        return key(tray['id'], tray['passage'])

    def binding(self, bag):
        current = self.bags[bag]
        return self.bindings[key(bag, current['binding_revision'])]

    def target(self, flight, slot):
        require(flight in self.flights, 'UNKNOWN_FLIGHT')
        require(self.flights[flight]['state'] == 'OPEN', 'CUTOFF')
        require(key(flight, slot) in self.slots, 'UNKNOWN_SLOT')

    def enter(self, tray, bag, section, x, reason):
        tray.update(bag=bag, passage=integer(tray['passage'] + 1, 1, REV_LIMIT))
        self.bags[bag]['state'] = 'ON_TRAY'
        self.move(tray, section, x, reason)

    def snapshot(self):
        return dict(tick=self.tick, revision=self.revision, config=self.config,
                    cursor=self.cursor, **self.entities)

    def occupants(self):
        return {t['bag']: t['id'] for t in self.trays.values() if t['bag'] is not None}

    def totals(self):
        return dict(trays=len(self.trays), bags=len(self.bags),
                    mass=sum(b['mass'] for b in self.bags.values()),
                    bag_states={state: dict(count=sum(b['state'] == state for b in self.bags.values()),
                                           mass=sum(b['mass'] for b in self.bags.values() if b['state'] == state))
                                for state in ('WAITING', 'ON_TRAY', 'LOADED')})

    def verify(self):
        if not self.config:
            return
        linked = self.occupants()
        require(len(linked) == sum(t['bag'] is not None for t in self.trays.values()), 'BAG_TRAY_INVARIANT')
        require(linked.keys() <= self.bags.keys() and self.pieces.keys() <= self.bags.keys(), 'IDENTITY_INVARIANT')
        occupied = set()
        for bag, row in self.bags.items():
            require((bag in linked, bag in self.pieces) ==
                    {'ON_TRAY': (True, False), 'LOADED': (False, True), 'WAITING': (False, False)}[row['state']],
                    'BAG_STATE_INVARIANT')
        for piece in self.pieces.values():
            location = key(piece['flight'], piece['slot'])
            require(location in self.slots and location not in occupied and
                    piece['mass'] == self.bags[piece['bag']]['mass'] and
                    piece['state'] == ('SEALED' if piece['flight'] in self.manifests else 'LOADED'),
                    'PIECE_INVARIANT')
            occupied.add(location)
        for flight, status in self.flights.items():
            require(status['state'] == self.units[flight]['state'] and
                    (status['state'] == 'SEALED') == (flight in self.manifests), 'FLIGHT_INVARIANT')
        for line, pending in self.pending.items():
            tray = self.trays[pending['tray']]
            require(tray['section'] == line and tray['x'] == self.config[line]['length'] and
                    self.passage(tray) == pending['passage'] and
                    self.routes[pending['passage']]['destination'] == 'M', 'PENDING_INVARIANT')
        for name in ('POOL', 'A', 'B', 'M', 'E', 'R'):
            trays = self.segment(name)
            limit = self.config['M']['capacity'] if name == 'M' else 1
            require(name == 'POOL' or len(trays) <= limit, 'CAPACITY_INVARIANT')
            for tray in trays:
                length = 0 if name == 'POOL' else self.config[name]['length']
                require(0 <= tray['x'] <= length and ((tray['bag'] is None) == (name in ('POOL', 'R'))),
                        'POSITION_INVARIANT')
            if name == 'M':
                require(all(a['x'] - b['x'] >= self.config[name]['distance'] for a, b in zip(trays, trays[1:])),
                        'SPACING_INVARIANT')
        require(sum(len(self.segment(s)) for s in ('POOL', 'A', 'B', 'M', 'E', 'R')) == len(self.trays),
                'TRAY_IDENTITY_INVARIANT')
        from . import tow
        tow.verify(self)
