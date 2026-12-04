from .routing import freeze, sample
from .returns import reject_to_e
from .validation import integer, mapping, require, text


def advance(world, data):
    slips = dict(mapping(data.get('slips', {})))
    samples = dict(mapping(data.get('reads', {})))
    for line in ('A', 'B'):
        cfg = world.config[line]
        for tray in world.segment(line):
            if world.passage(tray) in world.routes:
                continue
            identity, old = tray['id'], tray['x']
            slip = integer(slips.pop(identity, 0), -cfg['slip'], cfg['slip'])
            new = min(cfg['length'], old + max(0, cfg['speed'] + slip))
            world.move(tray, line, new, 'LINE_MOTION')
            if old < cfg['read'] <= new:
                value = samples.pop(identity, None)
                sample(world, tray, None if value is None else text(value), new)
            if new == cfg['length']:
                freeze(world, tray)
    require(not slips, 'INELIGIBLE_SLIP')
    require(not samples, 'INELIGIBLE_READ')


def exceptions(world):
    for line in ('A', 'B'):
        for tray in world.segment(line):
            route = world.routes.get(world.passage(tray))
            if route and route['destination'] == 'E':
                reject_to_e(world, tray, route['reason'])
