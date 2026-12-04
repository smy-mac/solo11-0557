def advance(world):
    for section in ('E', 'R'):
        config = world.config[section]
        for tray in world.segment(section):
            old = tray['x']
            new = min(config['length'], old + config['speed'])
            if new != old:
                world.move(tray, section, new, 'RETURN_MOTION')
            if new == config['length']:
                if section == 'R':
                    world.handoff(tray, 'POOL', 'EMPTY_RETURNED')
                elif old != new:
                    world.emit('AT_DESK', tray=tray['id'], bag=tray['bag'], x=new)


def reject_to_e(world, tray, reason):
    if world.segment('E'):
        world.emit('EXCEPTION_WAIT', tray=tray['id'], bag=tray['bag'], reason='EXCEPTION_FULL', cause=reason)
    else:
        world.handoff(tray, 'E', reason)
