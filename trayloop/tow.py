from .validation import REV_LIMIT, array, fields, integer, require, text
from .world import key

TRIP_TICKS = 2
MAX_BATCH = 8
MAX_FORECASTS = 4
MAX_HORIZON = 8
POLICIES = ('pieces', 'transfer')
PROMISED, DISPATCHED, DELIVERED = 'PROMISED', 'DISPATCHED', 'DELIVERED'
FORECAST_KEY = key('tow', 'forecasts')


def active(world):
    return FORECAST_KEY in world.tow_forecasts or bool(world.tow_commitments)


def open_set(forecast, tick):
    for entry in forecast:
        if entry['tick'] == tick:
            return frozenset(entry['flights'])
    return frozenset()


def parse_forecasts(world, now, raw):
    forecasts = array(raw)
    require(1 <= len(forecasts) <= MAX_FORECASTS, 'ARRAY')
    parsed, horizon = [], None
    for forecast in forecasts:
        entries = array(forecast)
        require(1 <= len(entries) <= MAX_HORIZON, 'ARRAY')
        ticks, rows = set(), []
        for entry in entries:
            fields(entry, 'tick flights')
            tick = integer(entry['tick'], 1, REV_LIMIT)
            if tick <= now:
                require(False, 'INTEGER_RANGE')
            require(tick not in ticks, 'DUPLICATE_ENTITY')
            ticks.add(tick)
            names = array(entry['flights'])
            require(len(names) == len(set(names)), 'ARRAY')
            flights = sorted(text(name) for name in names)
            require(all(name in world.flights for name in flights), 'UNKNOWN_FLIGHT')
            rows.append(dict(tick=tick, flights=flights))
        if horizon is None:
            horizon = ticks
        require(ticks == horizon, 'ARRAY')
        rows.sort(key=lambda row: row['tick'])
        parsed.append(rows)
    return parsed


def survivors(world, forecasts, through=None):
    messages = sorted(world.tow_messages.values(), key=lambda message: message['tick'])
    return [forecast for forecast in forecasts
            if all(open_set(forecast, message['tick']) == frozenset(message['flights'])
                   for message in messages if through is None or message['tick'] < through)]


def feasible(now, free_tick, boxes, forecasts):
    """Robust contingent schedule: every forecast branch must meet every deadline.

    boxes is a collection of (flight, handoff_deadline) pairs.  A dispatch at tick t
    hands off at t+2 and frees the tractor at t+2.  Forecasts sharing the same lane
    messages up to a tick form one information set, so the action at that tick must be
    identical inside each set; branches may diverge once their messages differ.
    """
    boxes = tuple(sorted(boxes))
    if not boxes:
        return True
    if not forecasts:
        return False
    horizon = max(entry['tick'] for forecast in forecasts for entry in forecast)
    memo = {}

    def search(tick, remaining, free_at, group):
        if not remaining:
            return True
        if tick > horizon:
            return False
        state = (tick, remaining, free_at, group)
        if state in memo:
            return memo[state]
        branches = {}
        for index in group:
            branches.setdefault(open_set(forecasts[index], tick), []).append(index)
        answer = True
        for opens, members in branches.items():
            members = tuple(members)
            choices = [None]
            if tick >= free_at:
                choices.extend(box for box in remaining if box[0] in opens)
            okay = False
            for action in choices:
                if action is None:
                    okay = search(tick + 1, remaining, free_at, members)
                elif tick + TRIP_TICKS <= action[1]:
                    rest = tuple(box for box in remaining if box != action)
                    okay = search(tick + 1, rest, tick + TRIP_TICKS, members)
                if okay:
                    break
            if not okay:
                answer = False
                break
        memo[state] = answer
        return answer

    return search(now + 1, boxes, free_tick, tuple(range(len(forecasts))))


def manifest_pieces(world, flight):
    manifest = world.manifests[flight]
    return manifest, sorted(piece['bag'] for piece in manifest['pieces'])


def score(policy, flights, piece_counts, transfers):
    ordered = tuple(sorted(flights))
    total_pieces = sum(piece_counts[flight] for flight in ordered)
    transfer_count = sum(1 for flight in ordered if transfers.get(flight))
    if policy == 'transfer':
        return transfer_count, total_pieces, len(ordered), ordered
    return total_pieces, len(ordered), transfer_count, ordered


def book(world, data):
    now = world.tick
    document = world.tow_forecasts.get(FORECAST_KEY)
    if data.get('forecasts') is not None:
        require(document is None, 'TOW_FORECAST')
        forecasts = parse_forecasts(world, now, data['forecasts'])
        world.tow_forecasts[FORECAST_KEY] = dict(book_tick=now, forecasts=forecasts)
    else:
        forecasts = document['forecasts'] if document else []
    policy = data.get('policy', 'pieces')
    require(policy in POLICIES, 'TOW_POLICY')
    rows = array(data['requests'])
    require(1 <= len(rows) <= MAX_BATCH, 'ARRAY')
    requested = []
    for row in rows:
        fields(row, 'flight bags deadline', 'transfer')
        flight = text(row['flight'])
        require(flight not in requested, 'DUPLICATE_ENTITY')
        requested.append(flight)
        require(flight in world.flights, 'UNKNOWN_FLIGHT')
        bags = array(row['bags'])
        require(bags and len(bags) == len(set(bags)), 'ARRAY')
        for bag in bags:
            text(bag)
        integer(row['deadline'], 0, REV_LIMIT)
        if 'transfer' in row:
            text(row['transfer'])
    live = survivors(world, forecasts)
    busy = next((commitment for commitment in world.tow_commitments.values()
                 if commitment['state'] == DISPATCHED), None)
    free_tick = busy['handoff_tick'] if busy else now
    retained = {key(commitment['flight']): commitment for commitment in world.tow_commitments.values()
                if commitment['state'] == PROMISED}

    eligible, evidence, piece_counts, transfers = {}, {}, {}, {}
    for row in rows:
        flight = row['flight']
        identity = key(flight)
        old = world.tow_commitments.get(identity)
        if old is not None and old['state'] != PROMISED:
            evidence[identity] = 'TOW_LOCKED'
            continue
        if flight not in world.manifests:
            evidence[identity] = 'TOW_NOT_SEALED'
            continue
        manifest, pieces = manifest_pieces(world, flight)
        if any(bag not in pieces for bag in row['bags']):
            evidence[identity] = 'TOW_MANIFEST_BAG'
            continue
        eligible[identity] = row
        piece_counts[identity] = len(pieces)
        transfers[identity] = row.get('transfer')

    base = [(world.tow_commitments[identity]['flight'], commitment['deadline'])
            for identity, commitment in retained.items() if identity not in eligible]
    candidates = sorted(eligible)
    best, best_score = (), None
    for bits in range(1 << len(candidates)):
        chosen = tuple(candidates[i] for i in range(len(candidates)) if bits & (1 << i))
        boxes = base + [(eligible[identity]['flight'], eligible[identity]['deadline'])
                        for identity in chosen]
        if not feasible(now, free_tick, boxes, live):
            continue
        chosen_score = score(policy, chosen, piece_counts, transfers)
        if best_score is None or chosen_score > best_score:
            best, best_score = chosen, chosen_score
    chosen_set = set(best)

    for identity in best:
        row = eligible[identity]
        flight = row['flight']
        manifest, pieces = manifest_pieces(world, flight)
        world.tow_commitments[identity] = dict(
            flight=flight, request_id=data['request_id'], bags=sorted(row['bags']),
            deadline=row['deadline'], transfer=row.get('transfer'), policy=policy,
            manifest_tick=manifest['tick'], pieces=pieces, mass=manifest['mass'],
            state=PROMISED, signed_tick=now, dispatch_tick=None, handoff_tick=None)

    for row in rows:
        flight = row['flight']
        identity = key(flight)
        if identity in evidence:
            reason = evidence[identity]
        elif identity in chosen_set:
            reason = 'PROMISED'
        else:
            reason = 'TOW_INFEASIBLE'
        manifest = world.manifests.get(flight)
        pieces = sorted(piece['bag'] for piece in manifest['pieces']) if manifest else []
        world.emit('TOW_DECISION', flight=flight, bags=sorted(row['bags']),
                   deadline=row['deadline'], transfer=row.get('transfer'), policy=policy,
                   reason=reason, manifest_tick=manifest['tick'] if manifest else None,
                   pieces=pieces, surviving=len(live), forecasts=len(forecasts))


def dispatch_order(commitment):
    return (0 if commitment['transfer'] else 1, commitment['deadline'],
            -len(commitment['pieces']), commitment['flight'])


def select_dispatch(world, tick, live):
    if any(commitment['state'] == DISPATCHED for commitment in world.tow_commitments.values()):
        return None
    promised = [commitment for commitment in world.tow_commitments.values()
                if commitment['state'] == PROMISED]
    if not promised:
        return None
    boxes = tuple(sorted((commitment['flight'], commitment['deadline']) for commitment in promised))
    for commitment in sorted(promised, key=dispatch_order):
        if not any(flight == commitment['flight'] for forecast in live
                   for flight in open_set(forecast, tick)):
            continue
        rest = tuple(box for box in boxes if box[0] != commitment['flight'])
        if feasible(tick, tick + TRIP_TICKS, rest, live):
            return commitment
    require(feasible(tick, tick, boxes, live), 'TOW_INVARIANT')
    return None


def deliver(world, commitment):
    manifest = world.manifests[commitment['flight']]
    require(manifest['tick'] == commitment['manifest_tick'] and
            sorted(piece['bag'] for piece in manifest['pieces']) == commitment['pieces'],
            'TOW_INVARIANT')
    commitment['state'] = DELIVERED
    record = dict(flight=commitment['flight'], tick=world.tick,
                  dispatch_tick=commitment['dispatch_tick'],
                  manifest_tick=commitment['manifest_tick'], pieces=list(commitment['pieces']),
                  mass=commitment['mass'], request_id=commitment['request_id'])
    world.tow_handoffs[key(world.revision, len(world.decisions))] = record
    world.emit('TOW_HANDOFF', flight=record['flight'], handoff_tick=record['tick'],
               dispatch_tick=record['dispatch_tick'], manifest_tick=record['manifest_tick'],
               pieces=record['pieces'], mass=record['mass'], request_id=record['request_id'])


def on_step(world, data):
    lanes = data.get('lanes')
    if lanes is None and not active(world):
        return
    require(active(world), 'TOW_INACTIVE')
    tick = world.tick
    names = [] if lanes is None else [text(name) for name in array(lanes)]
    require(len(names) == len(set(names)), 'DUPLICATE_ENTITY')
    require(all(name in world.flights for name in names), 'UNKNOWN_FLIGHT')
    world.tow_messages[key(tick)] = dict(tick=tick, flights=sorted(names), revision=world.revision)
    document = world.tow_forecasts.get(FORECAST_KEY)
    require(document is not None, 'TOW_INACTIVE')
    live = [forecast for forecast in survivors(world, document['forecasts'], through=tick)
            if open_set(forecast, tick) == frozenset(names)]
    require(live, 'TOW_FORECAST')
    world.emit('LANE_MESSAGE', flights=sorted(names), surviving=len(live))
    for commitment in sorted((commitment for commitment in world.tow_commitments.values()
                              if commitment['state'] == DISPATCHED and
                              commitment['handoff_tick'] == tick), key=lambda item: item['flight']):
        deliver(world, commitment)
    commitment = select_dispatch(world, tick, live)
    if commitment is not None:
        commitment.update(state=DISPATCHED, dispatch_tick=tick, handoff_tick=tick + TRIP_TICKS)
        world.emit('TOW_DISPATCH', flight=commitment['flight'],
                   manifest_tick=commitment['manifest_tick'], pieces=list(commitment['pieces']),
                   dispatch_tick=tick, handoff_tick=tick + TRIP_TICKS,
                   request_id=commitment['request_id'])


def verify(world):
    dispatched = [commitment for commitment in world.tow_commitments.values()
                  if commitment['state'] == DISPATCHED]
    require(len(dispatched) <= 1, 'TOW_INVARIANT')
    for commitment in world.tow_commitments.values():
        manifest = world.manifests.get(commitment['flight'])
        require(manifest is not None and manifest['tick'] == commitment['manifest_tick'] and
                sorted(piece['bag'] for piece in manifest['pieces']) == commitment['pieces'],
                'TOW_INVARIANT')
        if commitment['state'] == DELIVERED:
            require(any(row['flight'] == commitment['flight'] and
                        row['tick'] == commitment['handoff_tick']
                        for row in world.tow_handoffs.values()), 'TOW_INVARIANT')
    for row in world.tow_handoffs.values():
        commitment = world.tow_commitments.get(key(row['flight']))
        require(commitment is not None and commitment['state'] == DELIVERED and
                commitment['handoff_tick'] == row['tick'], 'TOW_INVARIANT')
