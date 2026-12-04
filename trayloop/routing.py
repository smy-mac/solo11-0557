from .validation import REV_LIMIT, fields, integer, require, text
from .world import key


def revise(world, bag, label, flight, slot, reason, origin=None):
    text(label)
    require(all(other == bag or world.binding(other)['label'] != label for other in world.bags), 'LABEL_TAKEN')
    row = world.bags[bag]
    revision = integer(row['binding_revision'] + 1, 1, REV_LIMIT)
    old = world.binding(bag) if row['binding_revision'] else None
    row['binding_revision'] = revision
    value = dict(bag=bag, label=label, flight=flight, slot=slot, binding_revision=revision,
                 tick=world.tick, reason=reason, previous=old['binding_revision'] if old else None,
                 origin=origin)
    world.bindings[key(bag, revision)] = value
    world.emit('BINDING', binding=value, old=old)


def entry(world, data):
    tray_id, line = text(data['tray']), text(data['line'])
    require(line in ('A', 'B'), 'UNKNOWN_LINE')
    require(tray_id in world.trays, 'UNKNOWN_TRAY')
    require(not world.segment(line), 'LINE_FULL')
    return world.trays[tray_id]


def waiting(world, data):
    bag = text(data['bag'])
    require(bag in world.bags, 'UNKNOWN_BAG')
    require(world.bags[bag]['state'] == 'WAITING', 'BAG_NOT_WAITING')
    tray_id = text(data['tray'])
    require(tray_id in world.trays, 'UNKNOWN_TRAY')
    tray = world.trays[tray_id]
    require(tray['section'] == 'POOL', 'TRAY_NOT_EMPTY')
    return tray


def feed(world, data):
    entry(world, data)
    tray = waiting(world, data)
    binding = world.binding(data['bag'])
    world.target(binding['flight'], binding['slot'])
    world.enter(tray, data['bag'], data['line'], 0, 'FEED')


def correct(world, data):
    tray = entry(world, data)
    require(tray['section'] == 'E' and tray['x'] == world.config['E']['length'], 'NOT_AT_DESK')
    bag = tray['bag']
    version = integer(data['expected_binding_revision'], 1, REV_LIMIT)
    require(version == world.bags[bag]['binding_revision'], 'BINDING_REVISION')
    flight, slot = text(data['flight']), text(data['slot'])
    world.target(flight, slot)
    passage = world.passage(tray)
    origin = dict(tray=tray['id'], section='E', x=tray['x'], passage=passage,
                  route=world.routes.get(passage), read=world.reads.get(passage),
                  handoffs=[h for _, h in sorted(world.handoffs.items())
                            if h['tray'] == tray['id'] and h['bag'] == bag])
    revise(world, bag, data['label'], flight, slot, text(data['reason']), origin)
    world.enter(tray, bag, data['line'], 0, 'CORRECT')


def boundary(world, data, bench):
    require(world.config['bench'] == bench, 'WRONG_BENCH')
    tray = waiting(world, data)
    credential = world.credentials.get(text(data['credential']))
    require(credential == dict(kind=bench, bag=data['bag']), 'BOUNDARY_CREDENTIAL')
    world.emit('BOUNDARY_OFFER', bench=bench, credential=data['credential'], tray=tray['id'], bag=data['bag'])
    return tray


def sample(world, tray, value, y):
    passage = world.passage(tray)
    binding = world.binding(tray['bag'])
    cfg = world.config[tray['section']]
    reason = ('MISREAD' if value is None else 'TAG_MISMATCH' if value != binding['label'] else
              'WINDOW_MISSED' if not cfg['window_start'] <= y <= cfg['window_end'] else 'MATCH')
    read = dict(tray=tray['id'], bag=tray['bag'], passage=passage, sample=value,
                label=binding['label'], binding_revision=binding['binding_revision'], reason=reason,
                x=y, line=tray['section'])
    require(passage not in world.reads, 'READ_INVARIANT')
    world.reads[passage] = dict(tick=world.tick, **read)
    world.emit('READ', **read)
    if reason == 'MATCH':
        mature = integer(world.tick + cfg['delay'], 1, REV_LIMIT)
        ticket = dict(passage=passage, tray=tray['id'], bag=tray['bag'], issued=world.tick,
                      mature=mature, binding_revision=binding['binding_revision'], label=binding['label'],
                      flight=binding['flight'], slot=binding['slot'], state='PENDING')
        world.tickets[passage] = ticket
        world.emit('TICKET', **ticket)


def freeze(world, tray, destination=None):
    passage = world.passage(tray)
    ticket = world.tickets.get(passage)
    reason = 'BOUNDARY_M'
    if destination is None:
        destination = 'E'
        reason = world.reads.get(passage, {}).get('reason', 'MISREAD')
        if ticket:
            binding = world.binding(tray['bag'])
            if any(binding[name] != ticket[name] for name in ('label', 'binding_revision', 'flight', 'slot')):
                reason = 'BINDING_CHANGED'
            elif ticket['mature'] > world.tick:
                reason = 'TICKET_IMMATURE'
            else:
                destination, reason = 'M', 'TICKET_CONSUMED'
            ticket['state'] = 'CONSUMED' if destination == 'M' else 'INVALID'
    row = dict(tray=tray['id'], bag=tray['bag'], passage=passage, line=tray['section'],
               destination=destination, reason=reason)
    world.routes[passage] = dict(tick=world.tick, **row)
    world.emit('FREEZE', **row)
    if destination == 'M':
        world.pending[tray['section']] = dict(tray=tray['id'], passage=passage, since=world.tick)
        world.emit('MERGE_REQUEST', **row)
