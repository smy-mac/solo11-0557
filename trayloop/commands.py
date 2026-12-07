from . import buffer, loading, motion, returns, routing, seed
from . import relabel
from .validation import REV_LIMIT, fields, integer, require, text

BASE = 'request_id expected_revision at_tick'
RELABEL_OPTIONAL = ' '.join(sorted(relabel.GROUP_KEYS + relabel.CHECK_KEYS))
COMMANDS = {
    'seed': (seed.opening, 'config trays bags flights', 'credentials loaded'),
    'sort feed': (routing.feed, 'tray bag line', ''),
    'sort correct': (routing.correct, 'tray line label flight slot reason expected_binding_revision', ''),
    'sort relabel': (relabel.apply, '', RELABEL_OPTIONAL),
    'merge offer': (buffer.offer, 'tray bag line credential', ''),
    'load offer': (loading.offer, 'tray bag credential', ''),
}


def step(world, data):
    loading.seal(world)
    returns.advance(world)
    buffer.advance(world)
    motion.advance(world, data)
    motion.exceptions(world)
    relabel.advance(world)
    relabel.enforce_pending(world)
    buffer.admit(world)


COMMANDS['step'] = (step, '', 'slips reads')


def validate(command, data):
    require(command in COMMANDS, 'COMMAND')
    _, required, optional = COMMANDS[command]
    fields(data, BASE + ' ' + required, optional)
    text(data['request_id'])
    integer(data['expected_revision'], 0, REV_LIMIT)
    integer(data['at_tick'], 0, REV_LIMIT)


def apply(world, command, data):
    require(data['expected_revision'] == world.revision, 'REVISION_CONFLICT')
    require(data['at_tick'] == world.tick + (command == 'step'), 'TICK_CONFLICT')
    require(command == 'seed' or bool(world.config), 'NOT_SEEDED')
    identities = (set(world.trays), {k: v['mass'] for k, v in world.bags.items()})
    world.revision = integer(world.revision + 1, 1, REV_LIMIT)
    world.tick = data['at_tick']
    COMMANDS[command][0](world, data)
    world.verify()
    if command != 'seed':
        require(identities == (set(world.trays), {k: v['mass'] for k, v in world.bags.items()}),
                'CONSERVATION_INVARIANT')
    return dict(command=command, request_id=data['request_id'], tick=world.tick, revision=world.revision,
                decisions=world.decisions, totals=world.totals())
