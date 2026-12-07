"""Group tag relabeling for the joint bench.

A ``sort relabel`` request registers one whole group of physical-bag/tag
correspondence corrections in a single transaction.  Bag ids, masses,
flights and target slots never change; only the label side of a binding is
appended (a new binding revision per bag, the old rows stay queryable).

The module also owns the authorization rule that the step pipeline applies at
the two handoffs the relabel must reach:

* ``buffer.admit`` releases a queued tray from a line end into M; a stale
  wait item whose ticket predates the current relabel epoch is canceled
  (``enforce_pending``) and the tray is sent to the exception channel;
* ``loading.finish`` reads the current binding at the M end; a tray without
  post-relabel authority is refused the load and takes the existing
  exception channel (``authority`` gate in ``loading.finish``).

Authority for a tray+passage under the *current* binding is one of:

* ``TICKET``      - the current passage holds a ticket issued under the very
                    same binding revision/label (a post-relabel read at the
                    read point);
* ``FIELD_CHECK`` - an on-site verification reported with the relabel
                    request covers this exact relabel transaction, tray,
                    passage, bag and the newly effective label.  This is the
                    chosen "per-tray continuation" evidence: it continues the
                    originally valid ticket while the original ticket remains
                    recorded under the old binding;
* ``LEGACY``      - the current binding was not produced by a relabel, so the
                    ordinary ticket/route chain keeps governing.

A field check from an earlier relabel transaction can never authorize a
later relabel epoch: the current binding carries the producing relabel
revision and the check must match it.
"""

from .returns import reject_to_e
from .validation import REV_LIMIT, array, integer, require, text
from .world import key

RELABEL_COMMAND = 'sort relabel'
UNAUTHORIZED = 'RELABEL_UNAUTHORIZED'

# Canonical request keys plus a small set of accepted aliases so the entry
# stays usable against either the documented schema or terse operator files.
GROUP_KEYS = ('changes', 'relabels', 'items', 'entries', 'bindings')
CHECK_KEYS = ('checks', 'verifications', 'reviews', 'observations', 'confirmations')
GROUP_ITEM_KEYS = {
    'bag': ('bag', 'bag_id'),
    'expected_binding_revision': ('expected_binding_revision', 'expected_revision',
                                  'expected_version', 'binding_revision'),
    'label': ('label', 'new_label', 'tag'),
    'reason': ('reason', 'note'),
}
CHECK_ITEM_KEYS = {
    'tray': ('tray', 'tray_id'),
    'passage': ('passage', 'passage_no', 'passage_number'),
    'bag': ('bag', 'bag_id'),
    'label': ('label', 'new_label', 'tag'),
}
TOP_LEVEL_KEYS = {'request_id', 'expected_revision', 'at_tick', *GROUP_KEYS, *CHECK_KEYS}
GROUP_ITEM_ALLOWED = {alias for names in GROUP_ITEM_KEYS.values() for alias in names}
CHECK_ITEM_ALLOWED = {alias for names in CHECK_ITEM_KEYS.values() for alias in names}


def check_identity(relabel_revision, tray, passage):
    return key('relabel-check', relabel_revision, tray, passage)


def _pick(item, names):
    for name in names:
        if name in item:
            return item[name]
    return None


def _normalize_group(data):
    present = [name for name in GROUP_KEYS if name in data]
    require(len(present) == 1, 'FIELDS')
    raw_group = array(data[present[0]])
    require(raw_group, 'FIELDS')
    changes = []
    seen_bags = set()
    for item in raw_group:
        require(type(item) is dict and set(item) <= GROUP_ITEM_ALLOWED, 'FIELDS')
        bag = text(_pick(item, GROUP_ITEM_KEYS['bag']))
        require(bag not in seen_bags, 'DUPLICATE_ENTITY')
        seen_bags.add(bag)
        version = integer(_pick(item, GROUP_ITEM_KEYS['expected_binding_revision']), 1, REV_LIMIT)
        label = text(_pick(item, GROUP_ITEM_KEYS['label']))
        reason = text(_pick(item, GROUP_ITEM_KEYS['reason']))
        changes.append(dict(bag=bag, expected_binding_revision=version, label=label, reason=reason))
    check_present = [name for name in CHECK_KEYS if name in data]
    require(len(check_present) <= 1, 'FIELDS')
    raw_checks = array(data[check_present[0]]) if check_present else []
    checks = []
    seen_checks = set()
    for item in raw_checks:
        require(type(item) is dict and set(item) <= CHECK_ITEM_ALLOWED, 'FIELDS')
        tray = text(_pick(item, CHECK_ITEM_KEYS['tray']))
        passage = _pick(item, CHECK_ITEM_KEYS['passage'])
        bag = text(_pick(item, CHECK_ITEM_KEYS['bag']))
        label = text(_pick(item, CHECK_ITEM_KEYS['label']))
        require(passage is not None, 'FIELDS')
        identity = (tray, bag, label, json_safe_passage(passage))
        require(identity not in seen_checks, 'DUPLICATE_ENTITY')
        seen_checks.add(identity)
        checks.append(dict(tray=tray, passage=passage, bag=bag, label=label))
    return changes, checks


def json_safe_passage(passage):
    """Identity form used for duplicate detection before resolution."""
    if type(passage) is int and not isinstance(passage, bool):
        return passage
    return text(passage)


def parse(data):
    """Validate structural shape and return canonical ``(changes, checks)``."""
    require(type(data) is dict and set(data) <= TOP_LEVEL_KEYS, 'FIELDS')
    return _normalize_group(data)


def _resolve_passage(world, tray_row, value):
    expected = key(tray_row['id'], tray_row['passage'])
    if type(value) is int and not isinstance(value, bool):
        integer(value, 1, REV_LIMIT)
        require(value == tray_row['passage'], 'CHECK_NOT_EFFECTIVE')
        return expected
    text(value)
    require(value == expected, 'CHECK_NOT_EFFECTIVE')
    return expected


def validate_request(world, data):
    """All rejection checks for a relabel group.

    Runs against the committed world before any mutation; every failure raises
    ``Rejected`` and the surrounding transaction rolls the whole request back.
    Returns the normalized changes/checks with resolved passage keys.
    """
    changes, raw_checks = parse(data)
    change_by_bag = {}
    projected = {bag: world.binding(bag)['label'] for bag in world.bags}
    for change in changes:
        bag = change['bag']
        require(bag in world.bags, 'UNKNOWN_BAG')
        bag_row = world.bags[bag]
        require(bag_row['state'] != 'LOADED', 'BAG_LOADED')
        require(change['expected_binding_revision'] == bag_row['binding_revision'],
                'BINDING_REVISION')
        require(bag not in change_by_bag, 'DUPLICATE_ENTITY')
        change_by_bag[bag] = change
        projected[bag] = change['label']
    # The post-group label set must be unique across every bag, participants
    # and untouched bags alike (swaps and longer closed loops included).
    require(len(set(projected.values())) == len(projected), 'LABEL_TAKEN')
    checks = []
    seen = set()
    for raw in raw_checks:
        tray_id = raw['tray']
        require(tray_id in world.trays, 'UNKNOWN_TRAY')
        tray_row = world.trays[tray_id]
        bag = raw['bag']
        require(tray_row['bag'] == bag, 'CHECK_NOT_EFFECTIVE')
        passage = _resolve_passage(world, tray_row, raw['passage'])
        change = change_by_bag.get(bag)
        require(change is not None and raw['label'] == change['label'], 'CHECK_NOT_EFFECTIVE')
        # commands.apply has already advanced world.revision to this request's
        # revision, which is the epoch stamped on every new binding/check.
        identity = check_identity(world.revision, tray_id, passage)
        require(identity not in seen and identity not in world.checks, 'DUPLICATE_ENTITY')
        seen.add(identity)
        checks.append(dict(tray=tray_id, passage=passage, passage_no=tray_row['passage'],
                           bag=bag, label=raw['label']))
    return changes, checks


def apply(world, data):
    """Register the group: append bindings, group record and check authorizations."""
    changes, checks = validate_request(world, data)
    request_id = data['request_id']
    relabel_revision = world.revision  # commands.apply already advanced the revision
    group = []
    for change in changes:
        bag = change['bag']
        bag_row = world.bags[bag]
        old = world.binding(bag)
        new_revision = integer(bag_row['binding_revision'] + 1, 1, REV_LIMIT)
        value = dict(bag=bag, label=change['label'], flight=old['flight'], slot=old['slot'],
                     binding_revision=new_revision, tick=world.tick, reason=change['reason'],
                     previous=old['binding_revision'], origin=None, kind='RELABEL',
                     relabel_request=request_id, relabel_revision=relabel_revision)
        bag_row['binding_revision'] = new_revision
        world.bindings[key(bag, new_revision)] = value
        world.emit('BINDING', binding=value, old=old)
        group.append(dict(bag=bag, from_binding_revision=old['binding_revision'],
                          to_binding_revision=new_revision, label=change['label'],
                          reason=change['reason']))
    stored_checks = []
    for check in checks:
        bag_row = world.bags[check['bag']]
        record = dict(relabel_request=request_id, relabel_revision=relabel_revision,
                      tray=check['tray'], passage=check['passage'], passage_no=check['passage_no'],
                      bag=check['bag'], label=check['label'],
                      binding_revision=bag_row['binding_revision'], tick=world.tick)
        identity = check_identity(relabel_revision, check['tray'], check['passage'])
        world.checks[identity] = record
        stored_checks.append(dict(identity=identity, **record))
        world.emit('FIELD_CHECK', **{k: v for k, v in record.items() if k != 'tick'},
                   authorization=identity)
    world.relabels[request_id] = dict(request_id=request_id, revision=relabel_revision,
                                       tick=world.tick, changes=group,
                                       checks=[dict(tray=c['tray'], passage=c['passage'],
                                                    bag=c['bag'], label=c['label']) for c in checks])
    world.emit('RELABEL', request_id=request_id, relabel_revision=relabel_revision,
               changes=group, checks=stored_checks,
               continuation='FIELD_CHECK' if stored_checks else 'NONE')


def authority(world, tray):
    """Return the handoff authority for ``tray`` at its current passage.

    ``None`` means a relabel epoch has invalidated the old chain and no
    post-relabel read or matching field check exists.
    """
    bag = tray['bag']
    if bag is None:
        return None
    binding = world.binding(bag)
    passage = world.passage(tray)
    ticket = world.tickets.get(passage)
    if ticket is not None and all(ticket.get(name) == binding.get(name)
                                  for name in ('label', 'binding_revision', 'flight', 'slot')):
        return dict(kind='TICKET', passage=passage, ticket=dict(ticket))
    relabel_revision = binding.get('relabel_revision')
    if not relabel_revision:
        return dict(kind='LEGACY', passage=passage,
                    binding_revision=binding['binding_revision'], label=binding['label'])
    check = world.checks.get(check_identity(relabel_revision, tray['id'], passage))
    if check is not None and check['bag'] == bag and check['label'] == binding['label']:
        return dict(kind='FIELD_CHECK', passage=passage, check=dict(check))
    return None


def _redirect(world, tray, cancel):
    """Send a canceled tray to E through the existing exception channel."""
    reject_to_e(world, tray, UNAUTHORIZED)
    if world.trays[tray['id']]['section'] == 'E':
        cancel['state'] = 'TRANSFERRED'
        world.emit('RELABEL_REDIRECT', tray=tray['id'], bag=tray['bag'],
                   passage=cancel['passage'], line=cancel['line'], reason=UNAUTHORIZED,
                   relabel_revision=cancel['relabel_revision'], destination='E')
        return True
    return False


def enforce_pending(world):
    """Invalidate M-wait items whose authorization is gone after relabel.

    Runs in the step pipeline just before M-entry arbitration.  A void wait
    item is removed from ``pending`` (the original route verdict is left
    untouched in ``routes``), a ``cancels`` record keeps the redirection
    durable, and the tray is pushed onto the exception channel immediately
    when E has room; otherwise it stays in place occupying its line space.
    """
    for line, request in list(world.pending.items()):
        tray = world.trays[request['tray']]
        gate = authority(world, tray)
        if gate is not None:
            continue
        passage = request['passage']
        binding = world.binding(tray['bag'])
        route = world.routes.get(passage)
        cancel = dict(passage=passage, tray=tray['id'], bag=tray['bag'], line=line,
                     relabel_revision=binding.get('relabel_revision'),
                     relabel_request=binding.get('relabel_request'),
                     reason=UNAUTHORIZED, state='WAITING', tick=world.tick,
                     original_route=dict(route) if route else None,
                     current_binding_revision=binding['binding_revision'],
                     current_label=binding['label'])
        world.cancels[passage] = cancel
        del world.pending[line]
        world.emit('RELABEL_CANCEL', tray=tray['id'], bag=tray['bag'], line=line,
                   passage=passage, reason=UNAUTHORIZED,
                   relabel_revision=cancel['relabel_revision'],
                   original_route_reason=route['reason'] if route else None,
                   current_binding_revision=binding['binding_revision'],
                   current_label=binding['label'])
        _redirect(world, tray, cancel)


def advance(world):
    """Retry relabel cancellations that could not enter a full E."""
    for cancel in list(world.cancels.values()):
        if cancel['state'] == 'TRANSFERRED':
            continue
        tray = world.trays[cancel['tray']]
        if tray['section'] != cancel['line']:
            cancel['state'] = 'TRANSFERRED'
            continue
        _redirect(world, tray, cancel)
