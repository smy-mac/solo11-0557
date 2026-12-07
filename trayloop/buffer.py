from . import relabel
from .loading import finish
from .routing import boundary, entry, freeze
from .validation import require


def advance(world):
    cfg = world.config['M']
    front = None
    for index, tray in enumerate(world.segment('M')):
        y = min(cfg['length'], tray['x'] + cfg['speed'])
        if front is not None:
            y = min(y, front - cfg['distance'])
        require(y >= tray['x'], 'SPACING_INVARIANT')
        world.move(tray, 'M', y, 'MERGE_MOTION')
        if index == 0 and y == cfg['length']:
            finish(world, tray)
        if tray['section'] == 'M':
            front = y


def admit(world):
    cfg = world.config['M']
    existing = world.segment('M')
    before = world.cursor
    ordered = [line for line in (before, 'B' if before == 'A' else 'A') if line in world.pending]
    if not ordered:
        return
    common = 'MERGE_CAPACITY' if len(existing) >= cfg['capacity'] else None
    clearance = existing[-1]['x'] if existing else None
    if common is None and clearance is not None and clearance < cfg['distance']:
        common = 'MERGE_CLEARANCE'
    winner = None
    for line in ordered:
        request = world.pending[line]
        tray = world.trays[request['tray']]
        reason = common or ('ROUND_ROBIN_WAIT' if winner else 'ADMITTED')
        if reason == 'ADMITTED':
            winner = line
            world.cursor = 'B' if line == 'A' else 'A'
            world.handoff(tray, 'M', reason)
            del world.pending[line]
        world.emit('MERGE_DECISION', tray=tray['id'], bag=tray['bag'], line=line,
                   reason=reason, clearance=clearance, count=len(existing), capacity=cfg['capacity'],
                   distance=cfg['distance'], winner=winner, cursor_before=before, cursor_after=world.cursor,
                   authority=relabel.authority(world, tray))


def offer(world, data):
    entry(world, data)
    tray = boundary(world, data, 'merge')
    line = data['line']
    world.enter(tray, data['bag'], line, world.config[line]['length'], 'MERGE_OFFER')
    freeze(world, tray, 'M')
