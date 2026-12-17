"""Tiny storage layer. MemoryDB is used by the tests; SupabaseDB by the real app.
Both expose the same four methods, so the rest of the code never touches Supabase directly."""
import copy
import re
import threading
import uuid
from datetime import datetime, timezone


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_TS = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}(?::?\d{2})?)?$")


def parse_ts(value) -> datetime:
    """Parse the timestamp formats Postgres/Supabase return (any fraction length, +00, Z, space separator).
    datetime.fromisoformat alone fails on several of these before Python 3.11."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    m = _TS.match(str(value).strip())
    if not m:
        raise ValueError(f"unreadable timestamp: {value!r}")
    day, clock, frac, tz = m.groups()
    frac = (frac or "0")[:6].ljust(6, "0")
    if not tz or tz == "Z":
        tz = "+00:00"
    elif len(tz) == 3:
        tz += ":00"
    elif len(tz) == 5:
        tz = tz[:3] + ":" + tz[3:]
    return datetime.fromisoformat(f"{day}T{clock}.{frac}{tz}")


UNIQUE = {"videos": "youtube_id", "telegram_links": "tg_user_id", "link_tokens": "token_hash"}


class MemoryDB:
    def __init__(self):
        self.t: dict[str, list[dict]] = {}
        self.lock = threading.RLock()

    @staticmethod
    def _match(row, where, in_):
        if any(row.get(k) != v for k, v in (where or {}).items()):
            return False
        return not in_ or row.get(in_[0]) in set(in_[1])

    def insert(self, table, row):
        with self.lock:
            rows = self.t.setdefault(table, [])
            col = UNIQUE.get(table)
            if col and any(r.get(col) == row.get(col) for r in rows):
                raise ValueError(f"duplicate {table}.{col}")
            new = {"id": str(uuid.uuid4()), "created_at": now_iso(), **copy.deepcopy(row)}
            rows.append(new)
            return copy.deepcopy(new)

    def select(self, table, where=None, in_=None, order=None, desc=False, limit=None, cols=None):
        with self.lock:
            if in_ and not in_[1]:
                return []
            rows = [r for r in self.t.get(table, []) if self._match(r, where, in_)]
            if order:
                rows = sorted(reversed(rows) if desc else rows, key=lambda r: str(r.get(order)), reverse=desc)
            rows = copy.deepcopy(rows[:limit] if limit else rows)
            if cols:
                keep = [c.strip() for c in cols.split(",")]
                rows = [{k: r[k] for k in keep if k in r} for r in rows]
            return rows

    def update(self, table, where, values):
        with self.lock:
            hit = [r for r in self.t.get(table, []) if self._match(r, where, None)]
            for r in hit:
                r.update(copy.deepcopy(values))
            return copy.deepcopy(hit)

    def delete(self, table, where, in_=None):
        with self.lock:
            if in_ and not in_[1]:
                return
            rows = self.t.get(table, [])
            self.t[table] = [r for r in rows if not self._match(r, where, in_)]


class SupabaseDB:
    def __init__(self, client):
        self.c = client

    @staticmethod
    def _filter(q, where, in_=None):
        for k, v in (where or {}).items():
            q = q.is_(k, "null") if v is None else q.eq(k, v)
        if in_:
            q = q.in_(in_[0], list(in_[1]))
        return q

    def insert(self, table, row):
        return self.c.table(table).insert(row).execute().data[0]

    def select(self, table, where=None, in_=None, order=None, desc=False, limit=None, cols=None):
        if in_ and not in_[1]:
            return []
        q = self._filter(self.c.table(table).select(cols or "*"), where, in_)
        if order:
            q = q.order(order, desc=desc)
        if limit:
            q = q.limit(limit)
        return q.execute().data

    def update(self, table, where, values):
        return self._filter(self.c.table(table).update(values), where).execute().data

    def delete(self, table, where, in_=None):
        if in_ and not in_[1]:
            return
        self._filter(self.c.table(table).delete(), where, in_).execute()
