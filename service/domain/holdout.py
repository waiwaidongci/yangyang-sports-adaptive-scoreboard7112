"""Segment holdout cohorts: sticky grouping, decommission impact and readback.

A stable assignment key (``scope:subject`` when the request carries the
audience/device number, otherwise ``scope:receipt``) maps to an edition
independent bucket. The first decision for a key persists its cohort in
``holdout_assignment``; retries and later publication epochs always read that
row back, so a number never changes group and a new version never regroups.

When an edition retires the control board, control-cohort keys keep their
cohort but the routing policy decides whether the picture is preserved
(``screen``: best admissible board, flagged as crossed cost) or the sample is
(``sample``: no exposure). The readback reports the affected audiences and
the exact cost of that decision.
"""
from ..errors import ServiceError
from . import events, live_sources, strategy
from .editions import active as active_edition
from .editions import get as get_edition
from .editions import identifier, integer


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS holdout_assignment(
        identity TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        segment TEXT NOT NULL,
        subject TEXT,
        bucket INTEGER NOT NULL CHECK(bucket BETWEEN 0 AND 9999),
        cohort TEXT NOT NULL CHECK(cohort IN ('control','treatment')),
        control_item TEXT,
        edition INTEGER NOT NULL,
        epoch INTEGER NOT NULL REFERENCES transition(epoch),
        assigned_at INTEGER NOT NULL
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS holdout_cohort_lookup '
              'ON holdout_assignment(scope,segment,cohort)')
    db.execute('CREATE INDEX IF NOT EXISTS receipt_holdout_groups '
              'ON dispatch_receipt(scope,epoch,segment,cohort)')
    db.execute('CREATE INDEX IF NOT EXISTS receipt_holdout_routes '
              'ON dispatch_receipt(scope,epoch,cohort,route)')


def resolve(db, request, active, policy, *, persist=True):
    """Return the sticky bucket/cohort for a request, creating the ledger row.

    The cohort is never recomputed for an existing identity: a later edition
    with a different ratio (or a retired control board) cannot move an
    audience between groups.
    """
    identity = policy.assignment_key(request)
    segment = policy.segment(request['input'])
    row = db.execute('SELECT * FROM holdout_assignment WHERE identity=?', (identity,)).fetchone()
    if row is not None:
        return {'identity': identity, 'bucket': row['bucket'], 'cohort': row['cohort'],
                'control_item': row['control_item'], 'subject': row['subject']}
    bucket = strategy.stable_bucket(identity)
    settings = active.get('settings') or {}
    cohort = strategy.cohort_of_bucket(bucket, settings.get('holdout_bp', 0))
    control_item = active.get('baseline') if cohort == strategy.COHORT_CONTROL else None
    if persist:
        db.execute('''INSERT INTO holdout_assignment
            (identity,scope,segment,subject,bucket,cohort,control_item,edition,epoch,assigned_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)''',
                   (identity, request['scope'], segment, request['input'].get('subject'),
                    bucket, cohort, control_item, active['edition'], active['epoch'], request['at']))
    return {'identity': identity, 'bucket': bucket, 'cohort': cohort,
            'control_item': control_item, 'subject': request['input'].get('subject')}


def _epoch_edition(db, epoch):
    row = db.execute('SELECT edition FROM transition WHERE epoch=?', (epoch,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_epoch', 'The requested publication epoch has not existed')
    return get_edition(db, row['edition'])


def register_counts(db, scope, segment=None):
    sql = 'SELECT cohort, COUNT(*) AS assignments FROM holdout_assignment WHERE scope=?'
    args = [scope]
    if segment:
        sql += ' AND segment=?'
        args.append(segment)
    sql += ' GROUP BY cohort'
    counts = {strategy.COHORT_CONTROL: 0, strategy.COHORT_TREATMENT: 0}
    for row in db.execute(sql, args):
        counts[row['cohort']] = row['assignments']
    return counts


def control_boards(db, scope, at, active, segment=None):
    """Status of every board a control cohort was originally bound to."""
    sql = '''SELECT DISTINCT control_item FROM holdout_assignment
             WHERE scope=? AND cohort=? AND control_item IS NOT NULL'''
    args = [scope, strategy.COHORT_CONTROL]
    if segment:
        sql += ' AND segment=?'
        args.append(segment)
    boards = []
    for row in db.execute(sql, args):
        key = row['control_item']
        state = live_sources.view(db, scope, key, at, active['ttl'])
        boards.append({'key': key, 'in_active_edition': key in active['entries'],
                       'source_state': state['state'], 'generation': state.get('generation')})
    return sorted(boards, key=lambda item: item['key'])


def impact(db, data, policy, active):
    """Affected original control audiences and the cost of the fallback call."""
    scope = identifier(data['scope'], 'scope')
    at = integer(data['at'], 'at')
    epoch = integer(data.get('impact_epoch', data.get('epoch', active['epoch'])), 'epoch', 1)
    segment = identifier(data['segment'], 'segment') if data.get('segment') else None
    limit = integer(data.get('limit', 200), 'limit', 1, 1000)
    edition = _epoch_edition(db, epoch)
    policy_mode = (edition.get('settings') or {}).get('holdout_fallback', strategy.FALLBACK_SCREEN)
    where = ['r.scope=:scope', 'r.epoch=:epoch', 'r.at<=:at', "r.cohort='control'",
             "r.route IN ('screen_fallback','control_withheld','no_admissible_board')"]
    params = {'scope': scope, 'epoch': epoch, 'at': at}
    if segment:
        where.append('r.segment=:segment')
        params['segment'] = segment
    rows = db.execute(f'''SELECT r.identity AS identity, h.subject AS subject, r.segment AS segment,
            r.receipt AS receipt, r.at AS at, r.route AS route, r.item AS selected
        FROM dispatch_receipt r
        LEFT JOIN holdout_assignment h ON h.identity=r.identity
        WHERE {' AND '.join(where)}
        ORDER BY r.at ASC, r.seq ASC''', params).fetchall()
    totals = {'screen_fallback': 0, 'control_withheld': 0, 'no_admissible_board': 0}
    viewers = {}
    for row in rows:
        totals[row['route']] = totals.get(row['route'], 0) + 1
        viewers[row['identity']] = dict(row)  # ordered ASC -> latest decision wins
    listed = list(viewers.values())[-limit:]
    affected_viewers = len(viewers)
    rerouted_viewers = sum(1 for item in viewers.values() if item['route'] == 'screen_fallback')
    withheld_viewers = sum(1 for item in viewers.values() if item['route'] == 'control_withheld')
    no_board_viewers = sum(1 for item in viewers.values() if item['route'] == 'no_admissible_board')
    settings = active.get('settings') or {}
    return {
        'scope': scope, 'epoch': epoch, 'edition': edition['edition'], 'at': at,
        'segment': segment, 'policy': policy_mode,
        'control_register': register_counts(db, scope, segment).get(strategy.COHORT_CONTROL, 0),
        'affected_viewers': affected_viewers,
        'affected_requests': len(rows),
        'rerouted_viewers': rerouted_viewers,
        'withheld_viewers': withheld_viewers,
        'unavailable_viewers': no_board_viewers,
        'rerouted_requests': totals['screen_fallback'],
        'withheld_requests': totals['control_withheld'],
        'unavailable_requests': totals['no_admissible_board'],
        'viewers': listed,
        'truncated': affected_viewers > limit,
        'control_boards': control_boards(db, scope, at, active, segment),
        'cost': {
            'preserve_picture': strategy.FALLBACK_SCREEN,
            'preserve_sample': strategy.FALLBACK_SAMPLE,
            'applied': policy_mode,
            'screen_crossed_exposures': totals['screen_fallback'],
            'screen_crossed_viewers': rerouted_viewers,
            'sample_withheld_impressions': totals['control_withheld'],
            'sample_withheld_viewers': withheld_viewers,
            'no_admissible_board_exposures': totals['no_admissible_board'],
            'lost_impressions': totals['control_withheld'] + totals['no_admissible_board'],
            'budget': settings.get('budget'),
            'min_sample': settings.get('min_sample'),
        },
    }


def _comparison(groups, min_sample):
    """Point the operator at which cohort reads better once samples mature."""
    control = groups[strategy.COHORT_CONTROL]
    treatment = groups[strategy.COHORT_TREATMENT]
    c_rate, t_rate = control['good_rate'], treatment['good_rate']
    delta = round(c_rate - t_rate, 6) if c_rate is not None and t_rate is not None else None
    if delta is None:
        better = None
    elif delta > 0:
        better = strategy.COHORT_CONTROL
    elif delta < 0:
        better = strategy.COHORT_TREATMENT
    else:
        better = 'tie'
    return {
        'metric': strategy.LABELS[0], 'min_sample': min_sample,
        'control': {'labeled': control['labeled'], 'good_rate': c_rate,
                    'shrunk_rate': control['rate'], 'sample_ready': control.get('sample_ready')},
        'treatment': {'labeled': treatment['labeled'], 'good_rate': t_rate,
                      'shrunk_rate': treatment['rate'], 'sample_ready': treatment.get('sample_ready')},
        'delta_control_minus_treatment': delta, 'better_group': better,
        'readback_ready': bool(control.get('sample_ready') and treatment.get('sample_ready')),
    }


def report(db, data, policy, *, section='all'):
    scope = identifier(data['scope'], 'scope')
    at = integer(data['at'], 'at')
    active = active_edition(db)
    epoch = integer(data.get('epoch', active['epoch']), 'epoch', 1)
    segment = identifier(data['segment'], 'segment') if data.get('segment') else None
    edition = _epoch_edition(db, epoch)
    settings = edition.get('settings') or {}
    aggregates = events.cohort_aggregates(db, scope, epoch, at, segment)
    groups = {}
    for cohort in (strategy.COHORT_CONTROL, strategy.COHORT_TREATMENT):
        agg = aggregates.get(cohort)
        if agg is None:
            agg = events._empty_cohort()
        groups[cohort] = events.cohort_view(agg, policy.LABELS, settings.get('min_sample'))
    # Cohorts that only appear on legacy rows (should not happen post-migration).
    for cohort, agg in aggregates.items():
        if cohort not in groups:
            groups[cohort] = events.cohort_view(agg, policy.LABELS, settings.get('min_sample'))
    result = {
        'scope': scope, 'epoch': epoch, 'edition': edition['edition'], 'at': at,
        'segment': segment, 'holdout_bp': settings.get('holdout_bp', 0),
        'fallback_policy': settings.get('holdout_fallback', strategy.FALLBACK_SCREEN),
        'register': register_counts(db, scope, segment),
        'groups': groups,
        'comparison': _comparison(groups, settings.get('min_sample')),
    }
    if section in ('all', 'impact'):
        result['impact'] = impact(db, data, policy, active)
    if section == 'impact':
        return {'scope': scope, 'epoch': epoch, 'at': at, 'impact': result['impact']}
    return result
