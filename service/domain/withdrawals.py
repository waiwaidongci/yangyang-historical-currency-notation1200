"""Maintain corrective incident overlays separately from immutable releases."""
from dataclasses import dataclass
import datetime
import re

from ..errors import ServiceError
from . import journal

MONTH = re.compile(r'([0-9]{4})-(0[1-9]|1[0-2])\Z')


@dataclass(frozen=True)
class Incident:
    sequence: int
    code: str
    record: str
    effect: str
    cause: str
    release_sequence: int | None

    def explanation(self):
        return {'incident': self.code, 'sequence': self.sequence, 'effect': self.effect, 'cause': self.cause}


def month(value, label):
    if not isinstance(value, str) or not MONTH.fullmatch(value):
        raise ValueError(f'{label} must use a YYYY-MM month')
    return value


def current_month():
    return datetime.date.today().strftime('%Y-%m')


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS incident_event(
        sequence INTEGER PRIMARY KEY, incident TEXT NOT NULL,
        record TEXT NOT NULL, change TEXT NOT NULL CHECK(change IN ('flag','clear')),
        effect TEXT NOT NULL CHECK(effect IN ('block','warn')),
        cause TEXT NOT NULL, active_version INTEGER NOT NULL,
        month TEXT, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(incident,change)
    )''')
    existing = {row['name'] for row in db.execute('PRAGMA table_info(incident_event)')}
    if 'month' not in existing:  # upgrade databases created before monthly reporting
        db.execute('ALTER TABLE incident_event ADD COLUMN month TEXT')
    db.execute('CREATE INDEX IF NOT EXISTS list_incidents_by_record ON incident_event(record,sequence)')
    db.execute('''CREATE TABLE IF NOT EXISTS suspension_case(
        incident TEXT PRIMARY KEY, record TEXT NOT NULL, effect TEXT NOT NULL,
        flag_sequence INTEGER NOT NULL, flag_month TEXT NOT NULL,
        clear_sequence INTEGER, clear_month TEXT, open INTEGER NOT NULL DEFAULT 1
    ) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS cases_by_flag_month ON suspension_case(flag_month)')
    db.execute('CREATE INDEX IF NOT EXISTS cases_by_clear_month ON suspension_case(clear_month)')
    db.execute('''CREATE TABLE IF NOT EXISTS monthly_report(
        month TEXT PRIMARY KEY, incident_sequence INTEGER NOT NULL,
        closed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS report_correction(
        month TEXT NOT NULL, incident TEXT NOT NULL, change TEXT NOT NULL CHECK(change IN ('flag','clear')),
        event_sequence INTEGER NOT NULL, event_month TEXT NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(month,incident,change)
    ) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS corrections_by_month ON report_correction(month)')


def sequence(db):
    return db.execute('SELECT COALESCE(MAX(sequence), 0) FROM incident_event').fetchone()[0]


def current_incident(db, incident):
    rows = db.execute('''SELECT sequence,incident,record,change,effect,cause FROM incident_event
        WHERE incident=? ORDER BY sequence''', (incident,)).fetchall()
    if not rows:
        return None
    first = rows[0]
    return Incident(first['sequence'], first['incident'], first['record'], first['effect'], first['cause'],
                    rows[-1]['sequence'] if rows[-1]['change'] == 'clear' else None)


def event_month(db, data):
    return month(data['month'], 'month') if data.get('month') is not None else current_month()


def ensure_month_open(db, value):
    if db.execute('SELECT 1 FROM monthly_report WHERE month=?', (value,)).fetchone() is not None:
        raise ServiceError(409, 'month_closed', 'That month is already reconciled; post the event to an open month')


def validate_expected(db, data):
    expected = journal.integer(data.get('expected_incident_sequence'), 0, journal.MAX_SEQUENCE, 'expected_incident_sequence')
    latest = sequence(db)
    if expected != latest:
        raise ServiceError(409, 'incident_head_changed', 'Read the latest withdrawal events before adding a correction')
    return latest


def flag(db, data):
    incident = journal.identifier(data.get('incident'), 'incident')
    record = journal.identifier(data.get('record'), 'record')
    effect = data.get('effect', 'block')
    if effect not in ('warn', 'block'):
        raise ValueError('effect must be warn or block')
    cause = journal.text(data.get('cause'), 'cause', 200)
    monthly = event_month(db, data)
    ensure_month_open(db, monthly)
    latest = journal.current(db)
    old = current_incident(db, incident)
    if old is not None:
        if (old.record, old.effect, old.cause, old.release_sequence) == (record, effect, cause, None):
            flagged = db.execute('SELECT month FROM incident_event WHERE incident=? AND change=?',
                                 (incident, 'flag')).fetchone()
            return dict(old.explanation(), record=record, incident_sequence=sequence(db),
                        month=flagged['month'] if flagged is not None else None)
        raise ServiceError(409, 'incident_reused', 'An existing case is bound to different evidence or already cleared')
    next_sequence = validate_expected(db, data) + 1
    exists = db.execute('SELECT 1 FROM published_record WHERE record=? LIMIT 1', (record,)).fetchone()
    if exists is None:
        raise ServiceError(404, 'record_unknown', 'There is no published evidence with this identifier')
    db.execute('''INSERT INTO incident_event(sequence,incident,record,change,effect,cause,active_version,month)
        VALUES(?,?,?,'flag',?,?,?,?)''', (next_sequence, incident, record, effect, cause, latest, monthly))
    db.execute('''INSERT INTO suspension_case(incident,record,effect,flag_sequence,flag_month)
        VALUES(?,?,?,?,?)''', (incident, record, effect, next_sequence, monthly))
    return {'incident': incident, 'record': record, 'effect': effect, 'cause': cause,
            'sequence': next_sequence, 'incident_sequence': next_sequence, 'month': monthly}


def clear(db, data):
    incident = journal.identifier(data.get('incident'), 'incident')
    reason = journal.text(data.get('cause'), 'cause', 200)
    monthly = event_month(db, data)
    ensure_month_open(db, monthly)
    old = current_incident(db, incident)
    if old is None:
        raise ServiceError(404, 'incident_unknown', 'Corrective case not found')
    if old.release_sequence is not None:
        previous = db.execute('SELECT cause FROM incident_event WHERE sequence=?', (old.release_sequence,)).fetchone()[0]
        if previous != reason:
            raise ServiceError(409, 'duplicate_clear', 'A different resolution was already recorded')
        release = db.execute('SELECT month FROM incident_event WHERE sequence=?', (old.release_sequence,)).fetchone()
        correction_row = db.execute('''SELECT event_month FROM report_correction
            WHERE incident=? AND change='clear' AND event_sequence=?''',
                                    (incident, old.release_sequence)).fetchone()
        correction = None if correction_row is None else {
            'incident': incident, 'original_month': correction_row['event_month'], 'posted_to': release['month']}
        return {'incident': incident, 'cleared_at': old.release_sequence,
                'incident_sequence': sequence(db), 'month': release['month'], 'late_correction': correction}
    flagged = db.execute('SELECT month FROM incident_event WHERE incident=? AND change=?',
                         (incident, 'flag')).fetchone()
    if monthly < flagged['month']:
        raise ServiceError(422, 'month_out_of_order', 'A case cannot be cleared before the month it was suspended')
    next_sequence = validate_expected(db, data) + 1
    db.execute('''INSERT INTO incident_event(sequence,incident,record,change,effect,cause,active_version,month)
        VALUES(?,?,?,'clear',?,?,?,?)''', (next_sequence, incident, old.record, old.effect, reason,
                                           journal.current(db), monthly))
    db.execute('''UPDATE suspension_case SET clear_sequence=?,clear_month=?,open=0 WHERE incident=?''',
               (next_sequence, monthly, incident))
    correction = None
    if monthly > flagged['month'] and db.execute(
            'SELECT 1 FROM monthly_report WHERE month=?', (flagged['month'],)).fetchone() is not None:
        # The flag month was already issued with this case still open: the unsealing arrives
        # late and is carried into the current open period rather than rewriting the original.
        db.execute('''INSERT INTO report_correction(month,incident,change,event_sequence,event_month)
            VALUES(?,?, 'clear', ?,?)''', (monthly, incident, next_sequence, flagged['month']))
        correction = {'incident': incident, 'original_month': flagged['month'], 'posted_to': monthly}
    return {'incident': incident, 'cleared_at': next_sequence, 'incident_sequence': next_sequence,
            'month': monthly, 'late_correction': correction}


def active(db, as_of=None):
    cutoff = sequence(db) if as_of is None else as_of
    rows = db.execute('''SELECT f.sequence,f.incident,f.record,f.effect,f.cause
        FROM incident_event AS f WHERE f.change='flag' AND f.sequence<=? AND NOT EXISTS(
            SELECT 1 FROM incident_event AS c WHERE c.incident=f.incident AND c.change='clear' AND c.sequence<=?
        ) ORDER BY f.record, f.sequence''', (cutoff, cutoff))
    result = {}
    for row in rows:
        item = Incident(*row, release_sequence=None)
        result.setdefault(item.record, []).append(item)
    return result


def overlay(hits, incidents):
    visible, blocks = [], []
    for hit in hits:
        evidence = incidents.get(hit.id, [])
        hard = any(item.effect == 'block' for item in evidence)
        if hard:
            blocks.append({'id': hit.id, 'incidents': [item.explanation() for item in evidence]})
        else:
            visible.append((hit, [item.explanation() for item in evidence]))
    return visible, blocks


def changes(db, data):
    after = journal.integer(data.get('after', 0), 0, journal.MAX_SEQUENCE, 'after')
    size = journal.integer(data.get('limit', 25), 1, 150, 'limit')
    record = data.get('record')
    if record is not None:
        journal.identifier(record, 'record')
    entries = db.execute('''SELECT * FROM incident_event WHERE sequence>? AND (? IS NULL OR record=?)
        ORDER BY sequence LIMIT ?''', (after, record, record, size + 1)).fetchall()
    return {'incident_sequence': sequence(db), 'events': [dict(row) for row in entries[:size]],
            'next_after': entries[size - 1]['sequence'] if len(entries) > size else None}


def impact(db, data):
    from .postings import resolve_version
    version = resolve_version(db, data.get('version'))
    latest = sequence(db)
    before = journal.integer(data.get('before', 0), 0, latest, 'before')
    after = journal.integer(data.get('after', latest), before, latest, 'after')
    present = {row['record'] for row in db.execute('SELECT record FROM published_record WHERE version=?', (version,))}
    groups = [active(db, cutoff) for cutoff in (before, after)]
    formerly_blocked, now_blocked = (
        {record for record, notes in items.items() if record in present and any(note.effect == 'block' for note in notes)}
        for items in groups
    )
    now_warned = sorted(record for record, notes in groups[1].items()
                        if record in present and record not in now_blocked and any(note.effect == 'warn' for note in notes))
    return {'version': version, 'before': before, 'after': after, 'visible_again': sorted(formerly_blocked - now_blocked),
            'newly_withheld': sorted(now_blocked - formerly_blocked), 'withheld': sorted(now_blocked), 'warned': now_warned}


def close_month(db, data):
    """Freeze a reconciled month. Retrying an existing freeze returns the same record without adding one."""
    monthly = month(data.get('month'), 'month')
    frozen = db.execute('SELECT month,incident_sequence,closed_at FROM monthly_report WHERE month=?',
                        (monthly,)).fetchone()
    if frozen is not None:
        return {'month': monthly, 'closed': True, 'incident_sequence': frozen['incident_sequence'],
                'closed_at': frozen['closed_at'], 'already_closed': True}
    head = sequence(db)
    db.execute('INSERT INTO monthly_report(month,incident_sequence) VALUES(?,?)', (monthly, head))
    return {'month': monthly, 'closed': True, 'incident_sequence': head,
            'closed_at': db.execute('SELECT closed_at FROM monthly_report WHERE month=?', (monthly,)).fetchone()[0],
            'already_closed': False}


def _case_rows(db, where, parameter):
    return db.execute(f'''SELECT incident,record,effect,flag_sequence,flag_month,clear_sequence,clear_month,open
        FROM suspension_case WHERE {where} ORDER BY incident''', parameter).fetchall()


def _case_view(row, attribution_month):
    suspended_at_month_end = row['clear_month'] is None or row['clear_month'] > attribution_month
    return {'incident': row['incident'], 'record': row['record'], 'effect': row['effect'],
            'flag_month': row['flag_month'], 'clear_month': row['clear_month'],
            'status': 'suspended' if suspended_at_month_end else 'restored',
            'cross_month': row['clear_month'] is not None and row['clear_month'] != row['flag_month'],
            'attributed_month': attribution_month}


def monthly_report(db, data):
    """Reconcile suspension cases for one month. Frozen months keep the counts originally issued."""
    monthly = month(data.get('month'), 'month')
    frozen = db.execute('SELECT incident_sequence FROM monthly_report WHERE month=?', (monthly,)).fetchone()
    started = _case_rows(db, 'flag_month=?', (monthly,))
    restored = _case_rows(db, 'clear_month=?', (monthly,))
    still_open = _case_rows(db, 'flag_month<=? AND (clear_month IS NULL OR clear_month>?)', (monthly, monthly))
    carried = [row for row in still_open if row['flag_month'] < monthly]
    correction_rows = db.execute('''SELECT incident,change,event_sequence,event_month,recorded_at
        FROM report_correction WHERE month=? ORDER BY incident''', (monthly,)).fetchall()
    corrections = [dict(row) for row in correction_rows]
    late = [item for item in corrections if item['change'] == 'clear']
    return {
        'month': monthly,
        'closed': frozen is not None,
        'frozen_incident_sequence': None if frozen is None else frozen['incident_sequence'],
        'incident_sequence': sequence(db),
        'started_cases': len(started),
        'restored_cases': len(restored),
        'still_suspended_at_month_end': len(still_open),
        'carried_from_earlier_months': len(carried),
        'late_corrections': len(late),
        'reconciliation': {
            'fault_operator': {
                'month': monthly,
                'basis': 'flag_month',
                'cases': [_case_view(row, monthly) for row in started],
            },
            'restoration_operator': {
                'month': monthly,
                'basis': 'clear_month',
                'cases': [_case_view(row, monthly) for row in restored],
                'late_corrections': late,
            },
        },
        'corrections': corrections,
    }
