"""The job queue (table ``jobs``).

Life of a job:  queued --claim--> running --complete--> done
                                  running --fail-->     queued (retry later, exponential backoff)
                                  running --fail-->     dead   (attempts used up, or retry=False)
                running with an expired lease (worker died) is claimable again; on its last attempt
                it goes dead instead.

* ``enqueue`` with a ``dedupe_key`` creates the job at most once per business, ever (the key stays
  taken after the job is done: a webhook redelivered next week is still a duplicate).
* ``claim`` uses ``SELECT ... FOR UPDATE SKIP LOCKED``: concurrent workers never claim the same job.
  Each claim sets a fresh ``claim_token``; ``complete``/``fail`` must present it, so a worker whose
  lease expired cannot finish a job someone else re-claimed.
* ``claim`` is the one system-wide read: it takes ``ALL_BUSINESSES`` (explicitly) or one business id.
* ``last_error`` holds a short reason (exception type), never payload or message text.
* Payloads hold as little personal data as possible (NDPA):
    - ``complete`` drops the message text and profile name from an ``inbound_message`` payload
      (``TRANSIENT_KEYS``): they are needed only until the job is done;
    - ``redact_finished_before`` (the worker's housekeeping, JOB_PAYLOAD_RETENTION_DAYS) reduces done
      and dead jobs older than the cutoff to ``SAFE_PAYLOAD_KEYS`` (ids only, no phone);
    - ``redact_for_customer`` (``admin delete-customer``) does the same at once for every job of that
      customer (matched on ``customer_id`` or the WhatsApp ``wa_id``), whatever its status.
"""

from __future__ import annotations

import dataclasses
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, NamedTuple, Protocol

from ..db import Database
from .base import BusinessScope, Clock, aware, check_bid, check_scope, short_error, utcnow

JOB_KINDS = ("inbound_message", "send_followup", "send_reminder", "payment_confirmation")
JOB_STATUSES = ("queued", "running", "done", "dead")
FINISHED_STATUSES = ("done", "dead")
# Removed from an inbound_message payload when the job completes.
TRANSIENT_KEYS = ("text", "name")
# All a redacted payload keeps: ids and codes, never a phone number, name or text.
SAFE_PAYLOAD_KEYS = ("message_id", "kind", "action", "order_id", "reminder_id", "customer_id",
                     "timestamp")


def redact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in (payload or {}).items() if k in SAFE_PAYLOAD_KEYS}
    out["redacted"] = True
    return out


def completed_payload(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    if kind != "inbound_message":
        return payload
    return {k: v for k, v in (payload or {}).items() if k not in TRANSIENT_KEYS}


def _belongs(payload: dict[str, Any], customer_id: str | None, wa_id: str | None) -> bool:
    p = payload or {}
    return bool((customer_id and p.get("customer_id") == customer_id)
                or (wa_id and str(p.get("wa_id") or "") == wa_id))


@dataclass(frozen=True)
class Job:
    id: int
    business_id: str
    kind: str
    payload: dict[str, Any] = field(repr=False)  # may hold customer text: never log it
    run_at: datetime
    attempts: int
    max_attempts: int
    status: str
    locked_until: datetime | None = None
    locked_by: str | None = None
    claim_token: str | None = None
    last_error: str | None = None
    dedupe_key: str | None = None
    created_at: datetime | None = None


class EnqueueResult(NamedTuple):
    job_id: int
    created: bool  # False: a job with this dedupe_key already existed (nothing new queued)


class JobRepo(Protocol):
    async def enqueue(self, business_id: str, kind: str, payload: dict[str, Any], *,
                      run_at: datetime | None = None, dedupe_key: str | None = None,
                      max_attempts: int | None = None) -> EnqueueResult: ...
    async def claim(self, scope: BusinessScope, worker_id: str, *, limit: int = 1,
                    lease_s: float = 120) -> list[Job]: ...
    async def complete(self, business_id: str, job_id: int, claim_token: str) -> bool: ...
    async def fail(self, business_id: str, job_id: int, claim_token: str, error: str | None, *,
                   retry: bool = True) -> str | None: ...
    async def get(self, business_id: str, job_id: int) -> Job | None: ...
    async def list(self, business_id: str, status: str | None = None) -> list[Job]: ...
    async def redact_for_customer(self, business_id: str, *, customer_id: str | None = None,
                                  wa_id: str | None = None) -> int:
        """Erasure: reduce every job payload of this customer (any status) to SAFE_PAYLOAD_KEYS.
        Returns how many jobs changed."""
        ...
    async def redact_finished_before(self, scope: BusinessScope, before: datetime) -> int:
        """Housekeeping: reduce done/dead jobs created before ``before`` to SAFE_PAYLOAD_KEYS."""
        ...


def backoff_delay(attempts: int, base_s: float, max_s: float) -> float:
    """Seconds to wait before the next try after ``attempts`` failed tries: base, 2x, 4x ... capped."""
    return float(min(max_s, base_s * (2 ** max(0, attempts - 1))))


def _check_kind(kind: str) -> str:
    if kind not in JOB_KINDS:
        raise ValueError("unknown job kind")
    return kind


class _Config:
    def __init__(self, clock: Clock, max_attempts: int, backoff_base_s: float,
                 backoff_max_s: float) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self.clock = clock
        self.max_attempts = max_attempts
        self.base = backoff_base_s
        self.cap = backoff_max_s


# --------------------------------------------------------------------------- in memory


class InMemoryJobRepo(_Config):
    def __init__(self, clock: Clock = utcnow, max_attempts: int = 5, backoff_base_s: float = 30,
                 backoff_max_s: float = 3600) -> None:
        super().__init__(clock, max_attempts, backoff_base_s, backoff_max_s)
        self._rows: dict[int, Job] = {}
        self._dedupe: dict[tuple[str, str], int] = {}
        self._next = 1

    async def enqueue(self, business_id: str, kind: str, payload: dict[str, Any], *,
                      run_at: datetime | None = None, dedupe_key: str | None = None,
                      max_attempts: int | None = None) -> EnqueueResult:
        bid = check_bid(business_id)
        _check_kind(kind)
        if dedupe_key is not None and (bid, dedupe_key) in self._dedupe:
            return EnqueueResult(self._dedupe[(bid, dedupe_key)], False)
        now = self.clock()
        job = Job(self._next, bid, kind, dict(payload), aware(run_at) if run_at else now, 0,
                  max_attempts or self.max_attempts, "queued", dedupe_key=dedupe_key, created_at=now)
        self._rows[job.id] = job
        self._next += 1
        if dedupe_key is not None:
            self._dedupe[(bid, dedupe_key)] = job.id
        return EnqueueResult(job.id, True)

    async def claim(self, scope: BusinessScope, worker_id: str, *, limit: int = 1,
                    lease_s: float = 120) -> list[Job]:
        bid = check_scope(scope)
        now = self.clock()
        mine = [j for j in self._rows.values() if bid is None or j.business_id == bid]
        for j in mine:  # lease expired on the last attempt: give up
            if (j.status == "running" and j.locked_until and j.locked_until <= now
                    and j.attempts >= j.max_attempts):
                self._rows[j.id] = dataclasses.replace(
                    j, status="dead", locked_until=None, claim_token=None, last_error="lease_expired")
        ready = sorted(
            (j for j in (self._rows[x.id] for x in mine)
             if (j.status == "queued" and j.run_at <= now)
             or (j.status == "running" and j.locked_until and j.locked_until <= now)),
            key=lambda j: (j.run_at, j.id))[:max(0, limit)]
        out = []
        for j in ready:
            j = dataclasses.replace(j, status="running", attempts=j.attempts + 1, locked_by=worker_id,
                                    locked_until=now + timedelta(seconds=lease_s),
                                    claim_token=uuid.uuid4().hex)
            self._rows[j.id] = j
            out.append(j)
        return out

    def _owned(self, bid: str, job_id: int, token: str) -> Job | None:
        j = self._rows.get(job_id)
        if j is None or j.business_id != bid or j.status != "running" or j.claim_token != token:
            return None
        return j

    async def complete(self, business_id: str, job_id: int, claim_token: str) -> bool:
        j = self._owned(check_bid(business_id), job_id, claim_token)
        if j is None:
            return False
        self._rows[job_id] = dataclasses.replace(j, status="done", locked_until=None, claim_token=None,
                                                 payload=completed_payload(j.kind, j.payload))
        return True

    async def fail(self, business_id: str, job_id: int, claim_token: str, error: str | None, *,
                   retry: bool = True) -> str | None:
        j = self._owned(check_bid(business_id), job_id, claim_token)
        if j is None:
            return None
        err = short_error(error)
        if not retry or j.attempts >= j.max_attempts:
            self._rows[job_id] = dataclasses.replace(j, status="dead", locked_until=None,
                                                     claim_token=None, last_error=err)
            return "dead"
        delay = backoff_delay(j.attempts, self.base, self.cap)
        self._rows[job_id] = dataclasses.replace(
            j, status="queued", locked_until=None, claim_token=None, last_error=err,
            run_at=self.clock() + timedelta(seconds=delay))
        return "queued"

    async def get(self, business_id: str, job_id: int) -> Job | None:
        j = self._rows.get(job_id)
        return j if j is not None and j.business_id == check_bid(business_id) else None

    async def list(self, business_id: str, status: str | None = None) -> list[Job]:
        bid = check_bid(business_id)
        return sorted((j for j in self._rows.values()
                       if j.business_id == bid and (status is None or j.status == status)),
                      key=lambda j: j.id)

    async def redact_for_customer(self, business_id: str, *, customer_id: str | None = None,
                                  wa_id: str | None = None) -> int:
        bid = check_bid(business_id)
        n = 0
        for j in list(self._rows.values()):
            if j.business_id == bid and _belongs(j.payload, customer_id, wa_id):
                self._rows[j.id] = dataclasses.replace(j, payload=redact_payload(j.payload))
                n += 1
        return n

    async def redact_finished_before(self, scope: BusinessScope, before: datetime) -> int:
        bid = check_scope(scope)
        aware(before)
        n = 0
        for j in list(self._rows.values()):
            if ((bid is None or j.business_id == bid) and j.status in FINISHED_STATUSES
                    and j.created_at is not None and j.created_at < before
                    and not (j.payload or {}).get("redacted")):
                self._rows[j.id] = dataclasses.replace(j, payload=redact_payload(j.payload))
                n += 1
        return n


# --------------------------------------------------------------------------- postgres

_COLS = ("id, business_id, kind, payload, run_at, attempts, max_attempts, status, locked_until, "
         "locked_by, claim_token, last_error, dedupe_key, created_at")
_JCOLS = ", ".join(f"j.{c.strip()}" for c in _COLS.split(","))


def _row(r: Any) -> Job | None:
    return None if r is None else Job(**dict(r))


def _redact_sql(param: int) -> str:
    """SQL for the payload reduced to the keys in text[] parameter ``$param``, marked redacted."""
    return ("(coalesce((select jsonb_object_agg(e.key, e.value) from jsonb_each(payload) e"
            f" where e.key = any(${param}::text[])), '{{}}'::jsonb) || '{{\"redacted\": true}}'::jsonb)")


class PostgresJobRepo(_Config):
    def __init__(self, db: Database, clock: Clock = utcnow, max_attempts: int = 5,
                 backoff_base_s: float = 30, backoff_max_s: float = 3600) -> None:
        super().__init__(clock, max_attempts, backoff_base_s, backoff_max_s)
        self._db = db

    async def enqueue(self, business_id: str, kind: str, payload: dict[str, Any], *,
                      run_at: datetime | None = None, dedupe_key: str | None = None,
                      max_attempts: int | None = None) -> EnqueueResult:
        bid = check_bid(business_id)
        _check_kind(kind)
        now = self.clock()
        async with self._db.acquire() as conn:
            r = await conn.fetchrow(
                "insert into jobs (business_id, kind, payload, run_at, max_attempts, dedupe_key,"
                " created_at, updated_at) values ($1,$2,$3,$4,$5,$6,$7,$7)"
                " on conflict (business_id, dedupe_key) do nothing returning id",
                bid, kind, payload, aware(run_at) if run_at else now,
                max_attempts or self.max_attempts, dedupe_key, now)
            if r is not None:
                return EnqueueResult(r["id"], True)
            r = await conn.fetchrow("select id from jobs where business_id=$1 and dedupe_key=$2",
                                    bid, dedupe_key)
        return EnqueueResult(r["id"], False)

    async def claim(self, scope: BusinessScope, worker_id: str, *, limit: int = 1,
                    lease_s: float = 120) -> list[Job]:
        bid = check_scope(scope)
        now = self.clock()
        if limit <= 0:
            return []
        async with self._db.transaction() as conn:
            # Lease expired on the final attempt: the job is dead, never run again.
            await conn.execute(
                "update jobs set status='dead', locked_until=null, claim_token=null,"
                " last_error='lease_expired', updated_at=$1"
                " where status='running' and locked_until <= $1 and attempts >= max_attempts"
                " and ($2::text is null or business_id=$2)", now, bid)
            rows = await conn.fetch(
                f"""
                with picked as (
                    select id from jobs
                    where (($2::text is null) or business_id = $2)
                      and ((status = 'queued' and run_at <= $1)
                           or (status = 'running' and locked_until <= $1))
                    order by run_at, id
                    limit $3
                    for update skip locked
                )
                update jobs j set status='running', attempts=j.attempts + 1, locked_by=$4,
                       locked_until=$1 + make_interval(secs => $5), claim_token=gen_random_uuid()::text,
                       updated_at=$1
                from picked where j.id = picked.id
                returning {_JCOLS}
                """, now, bid, limit, worker_id, float(lease_s))
        return sorted((_row(r) for r in rows), key=lambda j: (j.run_at, j.id))  # type: ignore[union-attr,return-value]

    async def complete(self, business_id: str, job_id: int, claim_token: str) -> bool:
        async with self._db.acquire() as conn:
            res = await conn.execute(
                "update jobs set status='done', locked_until=null, claim_token=null, updated_at=$4,"
                " payload = case when kind='inbound_message' then payload - 'text' - 'name'"
                " else payload end"
                " where business_id=$1 and id=$2 and status='running' and claim_token=$3",
                check_bid(business_id), job_id, claim_token, self.clock())
        return res.endswith(" 1")

    async def fail(self, business_id: str, job_id: int, claim_token: str, error: str | None, *,
                   retry: bool = True) -> str | None:
        bid = check_bid(business_id)
        now = self.clock()
        async with self._db.transaction() as conn:
            r = await conn.fetchrow(
                "select attempts, max_attempts from jobs where business_id=$1 and id=$2"
                " and status='running' and claim_token=$3 for update", bid, job_id, claim_token)
            if r is None:
                return None
            if not retry or r["attempts"] >= r["max_attempts"]:
                status, run_at = "dead", None
            else:
                status = "queued"
                run_at = now + timedelta(seconds=backoff_delay(r["attempts"], self.base, self.cap))
            await conn.execute(
                "update jobs set status=$3, run_at=coalesce($4, run_at), locked_until=null,"
                " claim_token=null, last_error=$5, updated_at=$6 where business_id=$1 and id=$2",
                bid, job_id, status, run_at, short_error(error), now)
        return status

    async def get(self, business_id: str, job_id: int) -> Job | None:
        async with self._db.acquire() as conn:
            return _row(await conn.fetchrow(
                f"select {_COLS} from jobs where business_id=$1 and id=$2", check_bid(business_id), job_id))

    async def list(self, business_id: str, status: str | None = None) -> list[Job]:
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                f"select {_COLS} from jobs where business_id=$1 and ($2::text is null or status=$2)"
                f" order by id", check_bid(business_id), status)
        return [_row(r) for r in rows]  # type: ignore[misc]

    async def redact_for_customer(self, business_id: str, *, customer_id: str | None = None,
                                  wa_id: str | None = None) -> int:
        bid = check_bid(business_id)
        if not customer_id and not wa_id:
            return 0
        async with self._db.acquire() as conn:
            res = await conn.execute(
                f"update jobs set payload = {_redact_sql(5)}, updated_at=$4 where business_id=$1"
                " and (($2::text is not null and payload->>'customer_id' = $2)"
                " or ($3::text is not null and payload->>'wa_id' = $3))",
                bid, customer_id, wa_id, self.clock(), list(SAFE_PAYLOAD_KEYS))
        return int(res.split()[-1])

    async def redact_finished_before(self, scope: BusinessScope, before: datetime) -> int:
        bid = check_scope(scope)
        async with self._db.acquire() as conn:
            res = await conn.execute(
                f"update jobs set payload = {_redact_sql(3)}"
                " where ($1::text is null or business_id=$1) and status in ('done','dead')"
                " and created_at < $2 and not coalesce((payload->>'redacted')::boolean, false)",
                bid, aware(before), list(SAFE_PAYLOAD_KEYS))
        return int(res.split()[-1])
