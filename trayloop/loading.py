from fractions import Fraction

from . import staged_loading
from .validation import require
from .world import key


def quantities(mass, moment):
    center = Fraction(moment, mass) if mass else None
    return dict(mass=mass, moment=moment, center=None if center is None else
                dict(numerator=center.numerator, denominator=center.denominator))


def contents(world, flight):
    return [dict(piece) for _, piece in sorted(world.pieces.items()) if piece['flight'] == flight]


def totals(world, flight):
    pieces = contents(world, flight)
    return quantities(sum(p['mass'] for p in pieces),
                      sum(p['mass'] * world.slots[key(flight, p['slot'])]['arm'] for p in pieces))


def candidate(world, bag, flight, slot):
    if world.flights[flight]['state'] != 'OPEN':
        return 'CUTOFF', None
    position = world.slots.get(key(flight, slot))
    if position is None:
        return 'UNKNOWN_SLOT', None
    current = totals(world, flight)
    mass = world.bags[bag]['mass']
    result = quantities(current['mass'] + mass, current['moment'] + mass * position['arm'])
    unit = world.units[flight]
    if any(p['slot'] == slot for p in contents(world, flight)):
        return 'SLOT_OCCUPIED', result
    if result['mass'] > unit['max_mass']:
        return 'OVERWEIGHT', result
    if not staged_loading.enabled(world, flight):
        if not unit['center_min'] * result['mass'] <= result['moment'] <= unit['center_max'] * result['mass']:
            return 'OFF_CENTER', result
    return 'ACCEPTED', result


def place(world, bag, flight, slot, staged=False):
    world.pieces[bag] = dict(bag=bag, flight=flight, slot=slot,
                             mass=world.bags[bag]['mass'],
                             state='STAGED' if staged else 'LOADED', tick=world.tick)
    world.bags[bag]['state'] = 'LOADED'


def seal(world):
    for flight, row in sorted(world.flights.items()):
        if row['state'] != 'OPEN' or world.tick < row['cutoff']:
            continue
        extra = staged_loading.close(world, flight) if staged_loading.enabled(world, flight) else {}
        row['state'] = world.units[flight]['state'] = 'SEALED'
        for piece in world.pieces.values():
            if piece['flight'] == flight:
                piece['state'] = 'SEALED'
        manifest = dict(tick=world.tick, flight=flight, pieces=contents(world, flight),
                        **totals(world, flight), **extra)
        world.manifests[flight] = manifest
        world.emit('SEAL', **{k: v for k, v in manifest.items() if k != 'tick'})


def finish(world, tray):
    from .returns import reject_to_e

    bag = tray['bag']
    binding = world.binding(bag)
    flight, slot = binding['flight'], binding['slot']
    reason, trial = candidate(world, bag, flight, slot)
    if reason == 'ACCEPTED' and world.segment('R'):
        reason = 'RETURN_FULL'
    world.emit('LOAD_DECISION', tray=tray['id'], bag=bag, flight=flight, slot=slot,
               reason=reason, candidate=trial, actual=totals(world, flight))
    if reason == 'ACCEPTED':
        place(world, bag, flight, slot, staged=staged_loading.enabled(world, flight))
        tray['bag'] = None
        world.handoff(tray, 'R', 'UNLOADED', unloaded_bag=bag)
    elif reason != 'RETURN_FULL':
        reject_to_e(world, tray, reason)


def offer(world, data):
    from .routing import boundary

    tray = boundary(world, data, 'load')
    incoming = world.config['M']
    existing = world.segment('M')
    require(len(existing) < incoming['capacity'], 'MERGE_CAPACITY')
    if existing:
        require(existing[0]['x'] < incoming['length'], 'TERMINAL_OCCUPIED')
        require(incoming['length'] - existing[0]['x'] >= incoming['distance'], 'MERGE_CLEARANCE')
    world.enter(tray, data['bag'], 'M', incoming['length'], 'LOAD_OFFER')
