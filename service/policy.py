"""Reconcile per-outlet handshake telemetry and select a compatible EV charger."""
from collections import defaultdict

PLUGS = ('CCS2', 'Type2', 'GBT-DC')
STATES = ('ready', 'charging', 'locked', 'unknown')


def number(value, field, minimum=0, maximum=2**40):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f'Invalid {field}')
    return value


def code(value, field):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 48:
        raise ValueError(f'{field} is required')
    return value.strip()


def enum(value, choices):
    if value not in choices:
        raise ValueError(f'Expected a value from {choices}')
    return value


def validate(row):
    data = {
        'id': code(row.get('id'), 'record'),
        'outlet': code(row.get('outlet'), 'outlet'),
        'station': code(row.get('station'), 'station'),
        'boot': number(row.get('boot'), 'connection generation'),
        'seq': number(row.get('seq'), 'sequence'),
        'seen': number(row.get('seen'), 'timestamp'),
        'schema': number(row.get('schema'), 'schema', 1, 100),
    }
    if data['schema'] == 1:
        state = enum(row.get('status'), ('free', 'busy', 'offline'))
        plug = enum(row.get('socket'), PLUGS)
        return data | {
            'state': {'free': 'ready', 'busy': 'charging', 'offline': 'locked'}[state],
            'plug': plug,
            'watts': number(row.get('tenth_kw'), 'tenths of kW', 0, 5000) * 100,
            'source': 'legacy',
        }
    if data['schema'] == 2:
        link = row.get('handshake')
        if not isinstance(link, dict):
            raise ValueError('Missing negotiated link')
        rated = number(link.get('rated_w'), 'rated watts', 1, 500000)
        upstream = number(link.get('limit_w'), 'upstream watts', 0, 500000)
        return data | {
            'state': enum(link.get('state'), STATES),
            'plug': enum(link.get('plug'), PLUGS),
            'watts': min(rated, upstream),
            'source': 'negotiated',
        }
    return data | {'state': 'unknown', 'source': 'unsupported', 'watts': 0, 'plug': None}


def query(body):
    fresh = number(body.get('fresh_s'), 'fresh seconds', 1, 300)
    grace = number(body.get('grace_s'), 'grace seconds', fresh, 900)
    demand = number(body.get('vehicle_w'), 'vehicle limit', 1, 500000)
    return {
        'station': code(body.get('station'), 'station'),
        'plug': enum(body.get('plug'), PLUGS),
        'at': number(body.get('at'), 'request time'),
        'fresh_s': fresh,
        'grace_s': grace,
        'vehicle_w': demand,
        'floor_w': number(body.get('floor_w'), 'minimum power', 1, demand),
    }


def head(frames):
    boot = max(frame['boot'] for frame in frames)
    connected = [frame for frame in frames if frame['boot'] == boot]
    sequence = max(frame['seq'] for frame in connected)
    latest = [frame for frame in connected if frame['seq'] == sequence]
    fingerprints = {(frame['state'], frame['watts'], frame['plug'], frame['schema'], frame['seen'])
                    for frame in latest}
    if len(fingerprints) > 1:
        return None, 'sequence_conflict'
    selected = min(latest, key=lambda frame: frame['id'])
    if any(frame['seen'] > selected['seen'] for frame in connected):
        return None, 'clock_regression'
    return selected, None


def compatibility(frame, request):
    if frame['source'] == 'unsupported':
        return None, 'unknown_schema'
    if frame['state'] != 'ready':
        return None, 'state_' + frame['state']
    if frame['plug'] != request['plug']:
        return None, 'connector_mismatch'
    power = min(frame['watts'], request['vehicle_w'])
    if power < request['floor_w']:
        return None, 'power_limit'
    age = request['at'] - frame['seen']
    if age > request['grace_s']:
        return None, 'expired'
    fresh = age <= request['fresh_s']
    return {
        'record': frame['id'],
        'outlet': frame['outlet'],
        'power_w': power if fresh else None,
        'mode': 'offer' if fresh else 'confirm_on_site',
        'source': frame['source'],
        'generation': frame['boot'],
        'sequence': frame['seq'],
        'age_s': age,
        'fresh_until': frame['seen'] + request['fresh_s'],
        'confirm_until': frame['seen'] + request['grace_s'],
        'plug': frame['plug'],
    }, None


def decide(rows, request):
    streams = defaultdict(list)
    for frame in rows:
        if frame['station'] == request['station'] and frame['seen'] <= request['at']:
            streams[frame['outlet']].append(frame)
    offers = []
    rejected = {}
    for outlet, frames in sorted(streams.items()):
        active, reason = head(frames)
        if reason:
            rejected[outlet] = reason
            continue
        candidate, reason = compatibility(active, request)
        if reason:
            rejected[outlet] = reason
        else:
            offers.append(candidate)
    if not offers:
        return {'used': [], 'mode': 'no_compatible_link', 'outlet': None, 'rejected': rejected}
    best = min(offers, key=lambda item: (item['mode'] != 'offer', -(item['power_w'] or 0),
                                        item['age_s'], item['outlet']))
    return {**best, 'used': [best['record']], 'rejected': rejected}
