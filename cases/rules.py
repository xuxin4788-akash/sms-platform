"""Closed, declarative schemas. All amounts and rates use integer arithmetic."""

import json
import re

MAX = 2**63 - 1
FIELDS = set(
    'external_case_id debtor_name phone identity dpd bucket principal total_due currency assigned_date due_date raw_agent_ref external_tx_id paid_amount paid_at paid_date_ve '
    'work_date_ve department team_group assigned_count assigned_amount followed_count collected_count '
    'collected_amount extension_count extension_amount reported_rate'.split()
)
DATES = ('%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y', '%d-%m-%Y', '%Y/%m/%d')
COMPOSITE = ['external_case_id', 'paid_date_ve', 'paid_amount_micros']


def require(value):
    if not value:
        raise ValueError('invalid rule')


def integer(value, upper=MAX):
    require(type(value) is int and 0 <= value <= upper)
    return value


def label(value):
    require(isinstance(value, str) and 0 < len(value.strip()) <= 120 and '\0' not in value)
    return value.strip()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def depth(value, n=1):
    if isinstance(value, (dict, list)):
        require(n <= 6)
        for item in value.values() if isinstance(value, dict) else value:
            depth(item, n + 1)


def ranges(items, bonus=False):
    require(isinstance(items, list) and 0 < len(items) <= 100)
    last = -1
    for item in items:
        require(isinstance(item, dict))
        if bonus:
            require(set(item) == {'min', 'max', 'rate_bps', 'flat_bonus_micros'})
            integer(item['rate_bps'], 10000)
            integer(item['flat_bonus_micros'])
            low, high = item['min'], item['max']
        else:
            require(set(item) == {'name', 'min_dpd', 'max_dpd'})
            label(item['name'])
            low, high = item['min_dpd'], item['max_dpd']
        require(last < integer(low) <= integer(high))
        last = high


def mapping(s):
    require(
        set(s)
        <= set(
            'columns ignored_columns sheet_name header_row skip_summary_rows date_formats decimal_sep default_currency bucket_ranges repayment_dedup_fields match_extension include_extensions'.split()
        )
    )
    cols = s.get('columns', {})
    require(isinstance(cols, dict) and set(cols) <= FIELDS)
    ignored = s.get('ignored_columns', [])
    require(isinstance(ignored, list) and len(ignored) <= len(FIELDS))
    require(all(isinstance(k, str) and k in FIELDS and k not in cols for k in ignored))
    require(len(set(ignored)) == len(ignored))
    for v in cols.values():
        if isinstance(v, list):
            require(0 < len(v) <= 30)
            for alias in v:
                label(alias)
        else:
            label(v)
    if 'sheet_name' in s:
        label(s['sheet_name'])
    require(integer(s.get('header_row', 1), 50000) > 0)
    for key in ('skip_summary_rows', 'match_extension', 'include_extensions'):
        require(type(s.get(key, False)) is bool)
    dates = s.get('date_formats', list(DATES))
    require(isinstance(dates, list) and dates and all(d in DATES for d in dates))
    require(s.get('decimal_sep', '.') in ('.', ','))
    currency = s.get('default_currency', 'USD')
    require(isinstance(currency, str) and re.fullmatch('[A-Z]{3}', currency))
    if 'bucket_ranges' in s:
        ranges(s['bucket_ranges'])
    require(s.get('repayment_dedup_fields', COMPOSITE) in (['external_tx_id'], COMPOSITE))


METRICS = dict(
    collected_amount='collected_amount_micros',
    amount_recovery_rate='recovery_rate_bps',
    collected_count='collected_count',
    count_recovery_rate='count_recovery_rate_bps',
)


BONUS_CURRENCY = {'ve': 'USDT', 'bo': 'BOB'}


def signed(value):
    require(type(value) is int and -MAX <= value <= MAX)
    return value


class DuplicateInterval(ValueError):
    """A new rule must not shadow a saved client/stage/country combination."""


def intervals(spec, *, stored=False):
    require(set(spec) == {'mode', 'entries'})
    entries = spec['entries']
    require(isinstance(entries, list) and 1 <= len(entries) <= 200)
    seen = set()
    for entry in entries:
        require(
            isinstance(entry, dict)
            and set(entry) - {'tl_mode', 'tl_rate_bps'} == {'bucket', 'country', 'metric', 'tiers'}
        )
        mode = entry.get('tl_mode', 'fixed' if stored else None)
        if not stored:
            if entry['country'] == 'bo':
                require(mode == 'percent' and entry.get('tl_rate_bps') == 1000)
            else:
                require(mode == 'fixed')
        require(mode in ('percent', 'fixed'))
        if mode == 'percent':
            integer(entry.get('tl_rate_bps'), 10000)
        else:
            require('tl_rate_bps' not in entry)
        key = label(entry['bucket']), entry['country']
        require(key[0] == entry['bucket'] and key[1] in ('ve', 'bo'))
        if key in seen:
            raise DuplicateInterval
        seen.add(key)
        require(isinstance(entry['metric'], str) and entry['metric'] in METRICS)
        tiers = entry['tiers']
        require(isinstance(tiers, list) and 1 <= len(tiers) <= 100)
        previous = None
        for tier in tiers:
            require(
                isinstance(tier, dict)
                and set(tier) - {'tl_bonus_micros'} == {'min', 'min_op', 'max', 'max_op', 'bonus_micros'}
            )
            lo, hi = tier['min'], tier['max']
            left, right = tier['min_op'], tier['max_op']
            require(lo is not None or hi is not None)
            for value, op, valid in ((lo, left, ('>=', '>')), (hi, right, ('<=', '<'))):
                if value is None:
                    require(op is None)
                else:
                    integer(value)
                    require(op in valid)
            if lo is not None and hi is not None:
                require(lo < hi or (lo == hi and left == '>=' and right == '<='))
            if previous:
                end = previous['max']
                require(
                    end is not None
                    and lo is not None
                    and (end < lo or (end == lo and (previous['max_op'] == '<' or left == '>')))
                )
            previous = tier
            signed(tier['bonus_micros'])
            if 'tl_bonus_micros' in tier:
                require(mode == 'fixed')
                signed(tier['tl_bonus_micros'])


def interval_tier(spec, sample):
    require(isinstance(sample, dict) and set(sample) <= {'bucket', 'country', *METRICS.values()})
    country = sample.get('country')
    if country not in ('ve', 'bo'):
        return None
    bucket = label(sample.get('bucket'))
    for field in METRICS.values():
        integer(sample.get(field, 0))
    entry = next((e for e in spec['entries'] if e['bucket'] == bucket and e['country'] == country), None)
    if not entry:
        return None
    tier = match_tier(entry, sample.get(METRICS[entry['metric']], 0))
    return (entry['metric'], tier) if tier else None


def match_tier(entry, value):
    for t in entry['tiers']:
        if t['min'] is not None and (value < t['min'] or value == t['min'] and t['min_op'] == '>'):
            continue
        if t['max'] is not None and (value > t['max'] or value == t['max'] and t['max_op'] == '<'):
            continue
        return t
    return None


def interval_bonus(spec, sample):
    match = interval_tier(spec, sample)
    return signed(match[1]['bonus_micros']) if match else 0


def validate(kind, spec, *, stored=False):
    if isinstance(spec, str):
        require(len(spec.encode()) <= 32768)
        spec = json.loads(spec)
    require(isinstance(spec, dict))
    depth(spec)
    require(len(encode(spec).encode()) <= 32768)
    if kind == 'import_mapping':
        mapping(spec)
    elif kind == 'priority_scoring':
        require(
            set(spec) == {'dpd_weights', 'amount_weights', 'no_touch_days_bonus', 'promise_overdue_bonus'}
        )
        for key in ('dpd_weights', 'amount_weights'):
            weights = spec[key]
            require(isinstance(weights, dict) and weights)
            for k, v in weights.items():
                require(re.fullmatch(r'[\w.-]+', label(k)))
                integer(v)
        integer(spec['no_touch_days_bonus'])
        integer(spec['promise_overdue_bonus'])
    elif kind == 'bonus_tiers' and spec.get('mode') == 'interval':
        intervals(spec, stored=stored)
    elif kind == 'bonus_tiers':
        require(
            set(spec) == {'metric', 'buckets'} and spec['metric'] in ('recovery_rate', 'collected_amount')
        )
        buckets = spec['buckets']
        require(isinstance(buckets, dict) and buckets)
        for key, items in buckets.items():
            label(key)
            ranges(items, True)
    else:
        raise ValueError('kind')
    return spec


def simulate(spec, sample):
    if spec.get('mode') == 'interval':
        return interval_bonus(spec, sample)
    require(
        isinstance(sample, dict) and set(sample) <= {'bucket', 'collected_amount_micros', 'recovery_rate_bps'}
    )
    tiers = spec['buckets'].get(label(sample.get('bucket')))
    require(tiers)
    amount = integer(sample.get('collected_amount_micros'))
    metric = (
        amount if spec['metric'] == 'collected_amount' else integer(sample.get('recovery_rate_bps'), 10000)
    )
    for tier in tiers:
        if tier['min'] <= metric <= tier['max']:
            return integer(amount * tier['rate_bps'] // 10000 + tier['flat_bonus_micros'])
    return 0


def apply_target_reduction(entry, reduction_bps):
    """Shift rate bounds in points and scale other bounds, never the rewards."""
    if not reduction_bps:
        return entry
    integer(reduction_bps, 10000)

    def shift(value):
        if value is None:
            return None
        if entry['metric'] in ('amount_recovery_rate', 'count_recovery_rate'):
            return value - reduction_bps
        return value * (10000 - reduction_bps) // 10000

    tiers = []
    for t in entry['tiers']:
        lo, hi = shift(t['min']), shift(t['max'])
        op = t['min_op']
        if hi is not None and (hi < 0 or hi == 0 and t['max_op'] == '<'):
            continue
        if lo is not None and lo <= 0:
            lo, op = 0, '>' if t['min'] else op
        # Scaling can collapse a gap onto a previously inclusive endpoint.
        if tiers and tiers[-1]['max'] == lo and tiers[-1]['max_op'] == '<=':
            op = '>'
        if lo is not None and hi is not None and (
            lo > hi or lo == hi and (op != '>=' or t['max_op'] != '<=')
        ):
            continue
        tiers.append(dict(t, min=lo, max=hi, min_op=op))
    return dict(entry, tiers=tiers)
