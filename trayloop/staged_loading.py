"""地面支撑备装：备装架台账与截载交舱挑选。

航班在开账时按班选用备装。启用后，装载端仍按原绑定槽位把袋卸到
有地面支撑的备装架：固定货与备装货合计受单元质量上限和槽位独占
约束，但在地面支撑上允许暂时偏心。期初已装的袋是固定货，不参加
备装挑选，封舱时保留。截载时只能从已经全组到架的组里整组选取，
与固定货按各自原槽位合算，须同时满足质量上限和重心边界。

挑选规则按「急转组数优先、交舱重量其次」取字典序最大：急转组要
衔接后续航班，留置地面的代价最高，同等的急转组数下多交舱重量。
字典序最大保证没有另一份可办清单能在两项上都不差且至少一项更好；
再并列时按组号排序靠前的组优先，取舍可复演。其余已到架的货逐袋
交到地面留置区，记清缺组员还是整组未入选，此后不得重新投入。
"""

from .world import key

GROUP_LIMIT = 12
MISSING_MEMBERS = 'MISSING_MEMBERS'
GROUP_NOT_SELECTED = 'GROUP_NOT_SELECTED'


def enabled(world, flight):
    return world.flights[flight].get('staged') is not None


def groups(world, flight):
    """有效分组：开账列出的组，加上未列组、非固定的本航班待投袋
    各自一件一组，按组号排序返回。"""
    staged = world.flights[flight]['staged']
    result = [dict(id=group['id'], bags=list(group['bags']), urgent=group['urgent'])
              for group in staged['groups']]
    listed = {bag for group in result for bag in group['bags']}
    fixed = {piece['bag'] for piece in world.pieces.values()
             if piece['flight'] == flight and piece['state'] == 'LOADED'}
    for bag in sorted(world.bags):
        if bag not in listed and bag not in fixed and world.binding(bag)['flight'] == flight:
            result.append(dict(id=bag, bags=[bag], urgent=False))
    return sorted(result, key=lambda group: group['id'])


def close(world, flight):
    """截载挑选并办理地面交接，返回写入封存清单的备装附项。"""
    unit = world.units[flight]
    pieces = {piece['bag']: piece for piece in world.pieces.values()
              if piece['flight'] == flight}
    rack = {bag for bag, piece in pieces.items() if piece['state'] == 'STAGED'}
    arms = {bag: world.slots[key(flight, piece['slot'])]['arm'] for bag, piece in pieces.items()}
    fixed = [bag for bag, piece in pieces.items() if piece['state'] == 'LOADED']
    base_mass = sum(pieces[bag]['mass'] for bag in fixed)
    base_moment = sum(pieces[bag]['mass'] * arms[bag] for bag in fixed)
    roster = groups(world, flight)
    complete = [group for group in roster if all(bag in rack for bag in group['bags'])]
    best = None
    for mask in range(1 << len(complete)):
        chosen = [group for index, group in enumerate(complete) if mask & 1 << index]
        mass = base_mass + sum(pieces[bag]['mass'] for group in chosen for bag in group['bags'])
        if mass > unit['max_mass']:
            continue
        moment = base_moment + sum(pieces[bag]['mass'] * arms[bag]
                                   for group in chosen for bag in group['bags'])
        if not unit['center_min'] * mass <= moment <= unit['center_max'] * mass:
            continue
        score = (sum(group['urgent'] for group in chosen), mass)
        if best is None or score > best[0]:
            best = score, chosen
    chosen = best[1]
    keep = {bag for group in chosen for bag in group['bags']}
    membership = {bag: group for group in roster for bag in group['bags']}
    held = []
    for bag in sorted(rack - keep):
        group = membership[bag]
        reason = (GROUP_NOT_SELECTED if all(member in rack for member in group['bags'])
                  else MISSING_MEMBERS)
        del world.pieces[bag]
        world.bags[bag]['state'] = 'HELD'
        held.append(dict(bag=bag, group=group['id'], reason=reason))
        world.emit('GROUND_HOLD', flight=flight, bag=bag, group=group['id'], reason=reason)
    return dict(selected=[dict(id=group['id'], bags=list(group['bags']), urgent=group['urgent'])
                          for group in chosen],
                held=held)
