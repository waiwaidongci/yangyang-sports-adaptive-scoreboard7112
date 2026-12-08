"""Attribute feedback and report bounded samples by publication epoch."""
from ..errors import ServiceError
from .editions import get as get_edition
from .editions import identifier, integer


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS outcome(
        event TEXT PRIMARY KEY, receipt TEXT NOT NULL UNIQUE REFERENCES dispatch_receipt(receipt),
        label TEXT NOT NULL, at INTEGER NOT NULL, received INTEGER NOT NULL
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS receipts_by_epoch ON dispatch_receipt(scope,epoch,at,item)')


def attribute(db, data, policy):
    receipt = identifier(data['receipt'], 'receipt')
    event = identifier(data['event'], 'event')
    label = identifier(data['label'], 'label')
    if label not in policy.LABELS:
        raise ValueError('Unrecognized feedback label')
    at, received = integer(data['at'], 'at'), integer(data['received'], 'received')
    if received < at:
        raise ValueError('received must not precede at')
    related = db.execute('SELECT receipt,epoch,item,at,cohort FROM dispatch_receipt WHERE receipt=?', (receipt,)).fetchone()
    if related is None:
        raise ServiceError(404, 'unknown_receipt', 'Receipt does not exist')
    if related['item'] is None:
        raise ServiceError(409, 'unexposed_receipt', 'Nothing was exposed for this receipt')
    known = db.execute('SELECT * FROM outcome WHERE event=? OR receipt=?', (event, receipt)).fetchone()
    if known:
        if (event, receipt, at, label) != (known['event'], known['receipt'], known['at'], known['label']):
            raise ServiceError(409, 'outcome_clash', 'Only the first label is accepted')
        return {'recorded': False, 'item': related['item'], 'epoch': related['epoch'],
                'group': related['cohort'], 'cohort': related['cohort'], 'label': label}
    elapsed = at - related['at']
    if not 0 <= elapsed < policy.WINDOW:
        raise ServiceError(409, 'window_closed', 'Outcome is outside the receipt observation window')
    if received >= related['at'] + 2 * policy.WINDOW:
        raise ServiceError(409, 'ingest_closed', 'Feedback was received after the late arrival window')
    db.execute('INSERT INTO outcome VALUES(?,?,?,?,?)', (event, receipt, label, at, received))
    return {'recorded': True, 'item': related['item'], 'epoch': related['epoch'],
            'group': related['cohort'], 'cohort': related['cohort'], 'label': label}


def cohort_aggregates(db, scope, epoch, at, segment=None):
    """Set-based per-cohort readback over receipts joined to visible outcomes.

    A single grouped query keeps a whole-segment readback well under the
    two-second budget even with tens of thousands of exposures.
    """
    where = ['r.scope=:scope', 'r.epoch=:epoch', 'r.at<=:at']
    params = {'scope': scope, 'epoch': epoch, 'at': at, 'join_at': at}
    if segment:
        where.append('r.segment=:segment')
        params['segment'] = segment
    sql = f'''SELECT r.segment AS segment, r.cohort AS cohort, r.item AS item,
                     o.label AS label, COUNT(*) AS visits
              FROM dispatch_receipt r
              LEFT JOIN outcome o ON o.receipt=r.receipt AND o.received<=:join_at
              WHERE {' AND '.join(where)}
              GROUP BY r.segment, r.cohort, r.item, o.label'''
    aggregates = {}

    def bucket_for(cohort, seg=None):
        cohort_name = cohort or 'unassigned'
        cohort_bucket = aggregates.setdefault(cohort_name, _empty_cohort())
        target = cohort_bucket
        if seg is not None:
            target = cohort_bucket['segments'].setdefault(seg, _empty_cohort())
        return cohort_bucket, target

    for row in db.execute(sql, params):
        visits = row['visits']
        cohort_bucket, target = bucket_for(row['cohort'], row['segment'])
        for container in (cohort_bucket, target):
            container['requests'] += visits
            if row['item'] is not None:
                container['exposed'] += visits
            label = row['label']
            if row['item'] is not None and label is not None:
                container['labeled'] += visits
                container['counts'][label] = container['counts'].get(label, 0) + visits
            elif row['item'] is not None:
                container['pending'] += visits
        if row['item'] is not None:
            for container in (cohort_bucket['items'].setdefault(row['item'], _empty_item()),
                              target['items'].setdefault(row['item'], _empty_item())):
                container['exposures'] += visits
                if label is not None:
                    container['labeled'] += visits
                    container['counts'][label] = container['counts'].get(label, 0) + visits
                else:
                    container['pending'] += visits
    return aggregates


def _empty_cohort():
    return {'requests': 0, 'exposed': 0, 'unexposed': 0, 'labeled': 0, 'pending': 0,
            'counts': {}, 'items': {}, 'segments': {}}


def _empty_item():
    return {'exposures': 0, 'labeled': 0, 'pending': 0, 'counts': {}}


def _item_view(key, item, labels):
    return {'key': key, 'exposures': item['exposures'], 'labeled': item['labeled'],
            'pending': item['pending'],
            'counts': {label: item['counts'].get(label, 0) for label in labels}}


def cohort_view(agg, labels, min_sample=None):
    """Serialize one cohort aggregate with raw and shrinkage good rates."""
    counts = {label: agg['counts'].get(label, 0) for label in labels}
    good = counts.get(labels[0], 0)
    bad = sum(counts.get(label, 0) for label in labels[1:])
    labeled = agg['labeled']
    view = {
        'requests': agg['requests'], 'exposed': agg['exposed'],
        'unexposed': agg['requests'] - agg['exposed'],
        'labeled': labeled, 'pending': agg['pending'], 'counts': counts,
        'good_rate': round(good / labeled, 6) if labeled else None,
        'rate': round(rate(counts, labels, 1, 2), 6),
        'items': [_item_view(key, item, labels) for key, item in sorted(agg['items'].items())],
        'segments': {segment: {
            'requests': seg['requests'], 'exposed': seg['exposed'],
            'unexposed': seg['requests'] - seg['exposed'], 'labeled': seg['labeled'],
            'pending': seg['pending'],
            'counts': {label: seg['counts'].get(label, 0) for label in labels},
            'items': [_item_view(key, item, labels) for key, item in sorted(seg['items'].items())],
        } for segment, seg in sorted(agg['segments'].items())},
    }
    if min_sample is not None:
        view['min_sample'] = min_sample
        view['sample_ready'] = labeled >= min_sample
    return view


def current(db, scope, epoch, at):
    rows = db.execute('''SELECT r.item,r.segment,o.label,count(*) AS visits
        FROM dispatch_receipt r LEFT JOIN outcome o ON r.receipt=o.receipt AND o.received<=?
        WHERE r.scope=? AND r.epoch=? AND r.at<=? AND r.item IS NOT NULL
        GROUP BY r.item,r.segment,o.label''', (at, scope, epoch, at))
    counts = {}
    for row in rows:
        item = counts.setdefault(row['item'], {'all': {}, 'segments': {}})
        key = row['label'] or 'pending'
        overall = item['all']
        segment = item['segments'].setdefault(row['segment'], {})
        overall[key] = overall.get(key, 0) + row['visits']
        segment[key] = row['visits']
    return counts


def rate(counts, labels, prior_good, prior_bad):
    successes = counts.get(labels[0], 0)
    losses = sum(counts.get(key, 0) for key in labels[1:])
    return (successes + prior_good) / (successes + losses + prior_good + prior_bad)


def summary(db, data, policy):
    scope = identifier(data['scope'], 'scope')
    at = integer(data['at'], 'at')
    epoch = integer(data['epoch'], 'epoch', 1)
    if db.execute('SELECT 1 FROM transition WHERE epoch=?', (epoch,)).fetchone() is None:
        raise ServiceError(404, 'unknown_epoch', 'The requested publication epoch has not existed')
    totals = []
    for key, row in sorted(current(db, scope, epoch, at).items()):
        buckets = row['all']
        labels = {label: buckets.get(label, 0) for label in policy.LABELS}
        pending = buckets.get('pending', 0)
        totals.append({'key': key, 'labeled': sum(labels.values()), 'pending': pending,
                       'counts': labels, 'segments': row['segments']})
    edition_row = db.execute('SELECT edition FROM transition WHERE epoch=?', (epoch,)).fetchone()
    min_sample = None
    if edition_row is not None:
        min_sample = get_edition(db, edition_row['edition']).get('settings', {}).get('min_sample')
    group_agg = cohort_aggregates(db, scope, epoch, at)
    groups = {cohort: cohort_view(agg, policy.LABELS, min_sample)
              for cohort, agg in sorted(group_agg.items())}
    return {'scope': scope, 'epoch': epoch, 'totals': totals, 'groups': groups}


def sample(db, data, policy):
    scope = identifier(data['scope'], 'scope')
    epoch = integer(data['epoch'], 'epoch', 1)
    at = integer(data['at'], 'at')
    after = integer(data.get('after', 0), 'after')
    limit = integer(data.get('limit', 25), 'limit', 1, 100)
    rows = db.execute('''SELECT r.seq,r.receipt,r.item,r.segment,r.at,r.epoch,r.cohort AS "group",
        o.label,o.received
        FROM dispatch_receipt r LEFT JOIN outcome o ON r.receipt=o.receipt AND o.received<=?
        WHERE r.scope=? AND r.epoch=? AND r.at<=? AND r.seq>? AND r.item IS NOT NULL
        ORDER BY r.seq LIMIT ?''', (at, scope, epoch, at, after, limit + 1)).fetchall()
    disclosed = []
    for row in rows[:limit]:
        item = dict(row)
        item['state'] = ('labeled' if item['label'] else 'unknown' if at >= item['at'] + policy.WINDOW else 'pending')
        disclosed.append(item)
    return {'items': disclosed, 'next': disclosed[-1]['seq'] if len(rows) > limit else None, 'as_of': at}


def timeline(db, data):
    receipt = identifier(data['receipt'], 'receipt')
    item = db.execute('''SELECT r.receipt,r.epoch,r.segment,r.item,r.cohort AS "group",r.at AS exposed_at,
        o.event,o.label,o.at AS outcome_at,o.received
        FROM dispatch_receipt r LEFT JOIN outcome o ON r.receipt=o.receipt WHERE r.receipt=?''', (receipt,)).fetchone()
    if item is None:
        raise ServiceError(404, 'unknown_receipt', 'Receipt does not exist')
    return {'timeline': dict(item)}


def segment_rate(counts, segment, labels):
    overall = counts.get('all', {})
    selected = counts.get('segments', {}).get(segment, {})
    base = rate(overall, labels, 1, 2)
    maturity = sum(selected.get(name, 0) for name in labels)
    raw = selected.get(labels[0], 0)
    return (raw + 4 * base) / (maturity + 4), maturity


def unresolved(db, data, policy):
    scope = identifier(data['scope'], 'scope')
    since = integer(data.get('since', 0), 'since')
    until = integer(data['until'], 'until')
    if since > until:
        raise ValueError('since must not follow until')
    limit = integer(data.get('limit', 20), 'limit', 1, 100)
    rows = db.execute('''SELECT r.receipt,r.item,r.segment,r.epoch,r.at,
        r.at+? AS feedback_ends, r.at+? AS late_ends
        FROM dispatch_receipt r LEFT JOIN outcome o ON o.receipt=r.receipt AND o.received<=?
        WHERE r.at BETWEEN ? AND ? AND r.scope=? AND r.item IS NOT NULL AND o.event IS NULL
        ORDER BY r.at ASC, r.seq ASC LIMIT ?''', (policy.WINDOW, 2 * policy.WINDOW, until, since, until, scope, limit + 1))
    results = []
    for row in rows:
        item = dict(row)
        if until >= item['late_ends']:
            item['state'] = 'closed_without_label'
        elif until >= item['feedback_ends']:
            item['state'] = 'late_only'
        else:
            item['state'] = 'open'
        results.append(item)
    return {'cutoff': until, 'scope': scope, 'items': results[:limit], 'truncated': len(results) > limit}
