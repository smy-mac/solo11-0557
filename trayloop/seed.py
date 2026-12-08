from . import loading, routing, staged_loading
from .validation import LIMIT, array, fields, integer, require, text
from .world import key


def configuration(config):
    fields(config, 'bench A B M E R')
    require(config['bench'] in ('joint', 'sort', 'merge', 'load'), 'UNKNOWN_BENCH')
    for section in ('A', 'B', 'M', 'E', 'R'):
        cfg = config[section]
        extra = {'A': 'read window_start window_end slip delay',
                 'B': 'read window_start window_end slip delay', 'M': 'distance capacity'}.get(section, '')
        fields(cfg, 'length speed ' + extra)
        for name, value in cfg.items():
            integer(value, 0 if name == 'slip' else 1)
        if section in ('A', 'B'):
            require(cfg['read'] <= cfg['window_start'] <= cfg['window_end'] < cfg['length'] and
                    cfg['slip'] <= cfg['speed'], 'LINE_CONFIG')
    return config


def unique(table, identity, row):
    require(identity not in table, 'DUPLICATE_ENTITY')
    table[identity] = row


def staging(config):
    fields(config, 'groups')
    parsed = []
    for group in array(config['groups']):
        fields(group, 'id bags', 'urgent')
        bags = [text(bag) for bag in array(group['bags'])]
        urgent = group.get('urgent', False)
        require(type(urgent) is bool and bags and len(set(bags)) == len(bags), 'STAGED_GROUP')
        parsed.append(dict(id=text(group['id']), bags=bags, urgent=urgent))
    require(len({group['id'] for group in parsed}) == len(parsed), 'STAGED_GROUP')
    listed = [bag for group in parsed for bag in group['bags']]
    require(len(set(listed)) == len(listed), 'STAGED_GROUP')
    return dict(groups=parsed)


def flights(world, data):
    count = 0
    for flight in array(data):
        fields(flight, 'id cutoff unit slots', 'staged')
        identity = text(flight['id'])
        row = dict(id=identity, cutoff=integer(flight['cutoff']), state='OPEN')
        if flight.get('staged') is not None:
            row['staged'] = staging(flight['staged'])
        unique(world.flights, identity, row)
        unit = fields(flight['unit'], 'max_mass center_min center_max')
        integer(unit['max_mass'])
        require(integer(unit['center_min'], -LIMIT) <= integer(unit['center_max'], -LIMIT), 'CENTER_RANGE')
        world.units[identity] = dict(flight=identity, state='OPEN', **unit)
        for slot in array(flight['slots']):
            fields(slot, 'id arm')
            name = text(slot['id'])
            unique(world.slots, key(identity, name), dict(flight=identity, id=name, arm=integer(slot['arm'], -LIMIT)))
            count += 1
        count += 2
    return count


def opening(world, data):
    require(not world.config, 'ALREADY_SEEDED')
    world.config = configuration(data['config'])
    count = flights(world, data['flights'])
    for identity in array(data['trays']):
        unique(world.trays, text(identity), dict(id=identity, section='POOL', x=0, bag=None, passage=0))
        count += 1
    for row in array(data['bags']):
        fields(row, 'id mass label flight slot')
        bag, flight, slot = (text(row[k]) for k in ('id', 'flight', 'slot'))
        world.target(flight, slot)
        unique(world.bags, bag, dict(id=bag, mass=integer(row['mass']), state='WAITING', binding_revision=0))
        routing.revise(world, bag, row['label'], flight, slot, 'OPENING')
        count += 1
    placed = set()
    for credential in array(data.get('credentials', [])):
        fields(credential, 'id kind', 'tray bag section x')
        identity, kind = text(credential['id']), text(credential['kind'])
        if kind in ('merge', 'load'):
            fields(credential, 'id kind bag')
            bag = text(credential['bag'])
            require(world.config['bench'] == kind and bag in world.bags, 'BOUNDARY_CREDENTIAL')
        else:
            require(kind == 'position' and world.config['bench'] != 'joint', 'POSITION_CREDENTIAL')
            fields(credential, 'id kind tray section x', 'bag')
            tray_id, section = text(credential['tray']), text(credential['section'])
            require(section in ('A', 'B', 'M', 'E', 'R') and tray_id in world.trays and tray_id not in placed,
                    'POSITION_CREDENTIAL')
            placed.add(tray_id)
            x = integer(credential['x'], 0, world.config[section]['length'])
            tray = world.trays[tray_id]
            if section in ('A', 'B'):
                require(x < world.config[section]['read'], 'POSITION_CREDENTIAL')
            if section == 'R':
                require('bag' not in credential and x < world.config['R']['length'], 'POSITION_CREDENTIAL')
                world.move(tray, section, x, 'OPENING_POSITION')
            else:
                bag = text(credential.get('bag'))
                require(bag in world.bags and world.bags[bag]['state'] == 'WAITING', 'POSITION_CREDENTIAL')
                world.enter(tray, bag, section, x, 'OPENING_POSITION')
        unique(world.credentials, identity, {k: v for k, v in credential.items() if k != 'id'})
        world.emit('OPENING_CREDENTIAL', credential=credential)
        count += 1
    for credential in world.credentials.values():
        if credential['kind'] in ('merge', 'load'):
            require(world.bags[credential['bag']]['state'] == 'WAITING', 'BOUNDARY_CREDENTIAL')
    loaded = set()
    loaded_bags = set()
    for bag in array(data.get('loaded', [])):
        text(bag)
        require(bag in world.bags and world.bags[bag]['state'] == 'WAITING' and
                all(c.get('bag') != bag for c in world.credentials.values()), 'OPENING_LOAD')
        binding = world.binding(bag)
        flight, slot = binding['flight'], binding['slot']
        require(not any(p['flight'] == flight and p['slot'] == slot for p in world.pieces.values()), 'SLOT_OCCUPIED')
        loading.place(world, bag, flight, slot)
        loaded.add(flight)
        loaded_bags.add(bag)
        count += 1
    for flight in sorted(loaded):
        result = loading.totals(world, flight)
        unit = world.units[flight]
        require(result['mass'] <= unit['max_mass'], 'OVERWEIGHT')
        require(unit['center_min'] * result['mass'] <= result['moment'] <= unit['center_max'] * result['mass'],
                'OFF_CENTER')
    for identity, row in world.flights.items():
        staged = row.get('staged')
        if staged is None:
            continue
        listed = {bag for group in staged['groups'] for bag in group['bags']}
        for bag in sorted(listed):
            require(bag in world.bags and world.binding(bag)['flight'] == identity and
                    bag not in loaded_bags, 'STAGED_GROUP')
        singletons = {bag for bag in world.bags
                      if bag not in listed and bag not in loaded_bags and
                      world.binding(bag)['flight'] == identity}
        require(not {group['id'] for group in staged['groups']} & singletons, 'STAGED_GROUP')
        require(len(staged['groups']) + len(singletons) <= staged_loading.GROUP_LIMIT, 'STAGED_LIMIT')
    require(count <= 1000, 'SCENARIO_SIZE')
