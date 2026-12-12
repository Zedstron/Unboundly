import json
import math
import time
import uuid
from typing import Any, Protocol

from redis.asyncio import Redis

from app.core.logger import get_logger

logger = get_logger(__name__)

SCHEDULE_KEY = "persona:schedule"
INFLIGHT_KEY = "persona:schedule:inflight"

# A claimed task stays visible here until the worker acks it. If the process
# dies mid-task the lease expires and ``recover_inflight`` requeues it, so a
# transient crash cannot silently swallow a reply.
TASK_LEASE_SECONDS = 300
MAX_TASK_ATTEMPTS = 3

# Long-term memory is a bounded working set: cap the number of records per
# persona and let stale ones expire so search cost cannot grow without limit.
LONG_MEMORY_MAX_RECORDS = 500
LONG_MEMORY_TTL_SECONDS = 180 * 24 * 60 * 60

class Embeddings(Protocol):
    async def embed(self, text: str) -> list[float]: ...

class LongTermMemory:
    def __init__(self, redis: Redis, embeddings: Embeddings) -> None:
        self.redis = redis
        self.embeddings = embeddings

    async def save(self, key: str, memory: dict[str, Any]) -> None:
        embedding = await self.embeddings.embed(memory["content"])
        record = {**memory, "embedding": embedding}
        index_key = f"persona:memory:long:index:{key}"
        order_key = f"persona:memory:long:order:{key}"
        record_key = f"persona:memory:long:{key}:{uuid.uuid4().hex}"

        await self.redis.set(
            record_key,
            json.dumps(record),
            ex=LONG_MEMORY_TTL_SECONDS,
        )
        await self.redis.sadd(index_key, record_key)
        await self.redis.expire(index_key, LONG_MEMORY_TTL_SECONDS * 2)
        await self.redis.zadd(order_key, {record_key: time.time()})
        await self.redis.expire(order_key, LONG_MEMORY_TTL_SECONDS * 2)

        await self._trim(index_key, order_key)

    async def _trim(self, index_key: str, order_key: str) -> None:
        """Drop the oldest records once a persona exceeds the cap."""
        count = int(await self.redis.zcard(order_key))
        overflow = count - LONG_MEMORY_MAX_RECORDS
        if overflow <= 0:
            return

        oldest = await self.redis.zrange(order_key, 0, overflow - 1)
        if not oldest:
            return

        await self.redis.delete(*oldest)
        await self.redis.srem(index_key, *oldest)
        await self.redis.zrem(order_key, *oldest)

    async def search(self, key: str, query: str, limit: int = 10) -> list[dict[str, Any]]:
        query_vector = await self.embeddings.embed(query)
        keys = list(await self.redis.smembers(f"persona:memory:long:index:{key}"))

        if not keys:
            return []

        # Fetch all candidate records in one round trip instead of one GET per
        # memory. Scoring is still linear, but the cap above bounds it.
        raw_records = await self.redis.mget(keys)

        records = []
        for raw in raw_records:
            if not raw:
                continue

            try:
                record = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                continue

            vector = record.pop("embedding", [])
            score = self._cosine(query_vector, vector)
            records.append((score, record))

        return [record for _, record in sorted(records, reverse=True, key=lambda item: item[0])[:limit]]

    @staticmethod
    def _cosine(left: list[float], right: list[float]) -> float:
        if not left or len(left) != len(right):
            return 0.0

        denominator = math.sqrt(sum(value * value for value in left)) * math.sqrt(
            sum(value * value for value in right)
        )

        return sum(a * b for a, b in zip(left, right)) / denominator if denominator else 0.0

class ShortTermMemory:
    def __init__(self, client: Redis) -> None:
        self.redis = client

    async def save_short_memory(
        self,
        key: str,
        memory: dict[str, Any],
        ttl: int = 4 * 60 * 60,
    ) -> None:
        key = f"persona:memory:short:{key}"
        await self.redis.rpush(key, json.dumps(memory))
        await self.redis.ltrim(key, -1000, -1)
        await self.redis.expire(key, ttl)

    async def get_short_memories(self, key: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self.redis.lrange(f"persona:memory:short:{key}", -limit, -1)
        return [json.loads(row) for row in rows]

    async def set_json(self, key: str, value: dict[str, Any], ttl: int | None = None) -> None:
        await self.redis.set(key, json.dumps(value))
        if ttl is not None:
            await self.redis.expire(key, ttl)

    async def get_json(self, key: str) -> dict[str, Any] | None:
        value = await self.redis.get(key)
        return json.loads(value) if value else None

    async def get_persona_state(self, persona_id: str) -> dict[str, Any] | None:
        return await self.get_json(f"persona:state:{persona_id}")

    async def set_persona_state(self, persona_id: str, state: dict[str, Any]) -> None:
        await self.set_json(f"persona:state:{persona_id}", state)

    async def delete_persona_state(self, persona_id: str) -> None:
        await self.redis.delete(f"persona:state:{persona_id}")

    async def get_presence(self, persona_id: str) -> dict[str, Any] | None:
        return await self.get_json(f"persona:presence:{persona_id}")

    async def set_presence(self, persona_id: str, presence: dict[str, Any]) -> None:
        await self.set_json(f"persona:presence:{persona_id}", presence)

    async def publish_typing(self, persona_id: str, conversation_id: str, flag: bool) -> None:
        if flag:
            try:
                from app.infrastructure.sqlite import mark_messages_seen
                seen_ids = await mark_messages_seen(conversation_id, persona_id=persona_id)
                if seen_ids:
                    channel = f"persona:out:{persona_id}:{conversation_id}"
                    for mid in seen_ids:
                        await self.redis.publish(
                            channel,
                            json.dumps({
                                "type": "status",
                                "persona_id": persona_id,
                                "conversation_id": conversation_id,
                                "message_id": mid,
                                "status": "seen",
                            }),
                        )
            except Exception:
                pass

        await self.redis.publish(
            f"persona:out:{persona_id}:{conversation_id}",
            json.dumps({
                "type": "typing",
                "persona_id": persona_id,
                "conversation_id": conversation_id,
                "flag": flag,
            }),
        )

    async def schedule(self, key: str, payload: dict[str, Any], due_at: float) -> None:
        item = json.dumps({"id": uuid.uuid4().hex, "key": key, "payload": payload})
        await self.redis.zadd(SCHEDULE_KEY, {item: due_at})

    async def due(self, now: float | None = None, limit: int = 50) -> list[dict[str, Any]]:
        now = now or time.time()
        rows = await self.redis.zrangebyscore(SCHEDULE_KEY, 0, now, start=0, num=limit)

        due_items = []
        for row in rows:
            # Claim each exact item.  The old zremrangebyscore call removed
            # every due task, including tasks beyond ``limit`` and tasks
            # added by another worker between the read and delete.
            if not await self.redis.zrem(SCHEDULE_KEY, row):
                continue

            try:
                item = json.loads(row)
            except (TypeError, json.JSONDecodeError):
                logger.warning("Discarding malformed scheduled task: %r", row)
                continue

            if not isinstance(item, dict):
                continue

            # Keep a lease on the claimed task until it is acked. The raw JSON
            # is retained so ack/retry can address the exact zset member.
            item["_raw"] = row
            await self.redis.zadd(INFLIGHT_KEY, {row: now + TASK_LEASE_SECONDS})
            due_items.append(item)

        return due_items

    async def ack(self, item: dict[str, Any]) -> None:
        """Mark a claimed task as finished so its lease is released."""
        raw = item.get("_raw")
        if raw:
            await self.redis.zrem(INFLIGHT_KEY, raw)

    async def retry(
        self,
        item: dict[str, Any],
        delay: float = 60.0,
        now: float | None = None,
    ) -> bool:
        """Release a failed task and requeue it with backoff.

        Returns False when the attempt budget is exhausted (the task is then
        dropped rather than retried forever).
        """
        now = now or time.time()
        raw = item.get("_raw")
        if raw:
            await self.redis.zrem(INFLIGHT_KEY, raw)

        payload = dict(item.get("payload") or {})
        attempts = int(payload.get("_attempts", 0)) + 1
        if attempts > MAX_TASK_ATTEMPTS:
            logger.error(
                "Dropping scheduled task after %s attempts: key=%s payload=%s",
                MAX_TASK_ATTEMPTS,
                item.get("key"),
                payload,
            )
            return False

        payload["_attempts"] = attempts
        await self.schedule(item.get("key", "reply_pending"), payload, now + delay)
        return True

    async def recover_inflight(self, now: float | None = None, limit: int = 50) -> int:
        """Requeue tasks whose lease expired because the worker died."""
        now = now or time.time()
        rows = await self.redis.zrangebyscore(INFLIGHT_KEY, 0, now, start=0, num=limit)

        recovered = 0
        for raw in rows:
            if not await self.redis.zrem(INFLIGHT_KEY, raw):
                continue

            try:
                item = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                continue

            if not isinstance(item, dict):
                continue

            payload = dict(item.get("payload") or {})
            attempts = int(payload.get("_attempts", 0)) + 1
            if attempts > MAX_TASK_ATTEMPTS:
                logger.error(
                    "Dropping expired task after %s attempts: key=%s",
                    MAX_TASK_ATTEMPTS,
                    item.get("key"),
                )
                continue

            payload["_attempts"] = attempts
            await self.schedule(item.get("key", "reply_pending"), payload, now)
            recovered += 1

        if recovered:
            logger.warning("Recovered %s expired scheduled task(s)", recovered)

        return recovered

    async def record_contact_message(
        self,
        persona_id: str,
        contact_id: str,
        now: float | None = None,
        retention: int = 24 * 60 * 60,
    ) -> None:
        """Record one inbound message for the contact's rolling activity window."""
        now = now or time.time()
        key = f"persona:activity:{persona_id}:{contact_id}"
        member = f"{now:.6f}:{uuid.uuid4().hex}"
        await self.redis.zadd(key, {member: now})
        await self.redis.zremrangebyscore(key, 0, now - retention)
        await self.redis.expire(key, retention * 2)

    async def get_contact_activity(self, persona_id: str, contact_id: str) -> dict[str, int]:
        """Rolling inbound-message counts used by pester detection."""
        now = time.time()
        key = f"persona:activity:{persona_id}:{contact_id}"

        async def count(seconds: int) -> int:
            return int(await self.redis.zcount(key, now - seconds, now))

        return {
            "burst_2m": await count(2 * 60),
            "sustained_10m": await count(10 * 60),
            "hourly": await count(60 * 60),
            "daily": await count(24 * 60 * 60),
        }

    async def claim_confide(
        self,
        persona_id: str,
        offender_id: str,
        confidant_id: str,
        ttl: int,
    ) -> bool:
        """Reserve the single vent slot for one (offender, confidant) pair."""
        key = f"persona:confide:{persona_id}:{offender_id}:{confidant_id}"
        return bool(await self.redis.set(key, "1", ex=ttl, nx=True))

    async def claim_confide_global(self, persona_id: str, ttl: int) -> bool:
        """Persona-wide cooldown so it never becomes a serial complainer."""
        key = f"persona:confide:global:{persona_id}"
        return bool(await self.redis.set(key, "1", ex=ttl, nx=True))

    async def release_confide(self, persona_id: str, offender_id: str, confidant_id: str) -> None:
        await self.redis.delete(f"persona:confide:{persona_id}:{offender_id}:{confidant_id}")

    async def claim_reply(self, persona_id: str, user_message_id: int, ttl: int = 24 * 60 * 60) -> bool:
        """Reserve the single reply slot for an inbound message.

        Both the live ingestion path and the unread-message sweep can decide
        to reply to the same stored message. Without this claim they each
        enqueue a ``reply_pending`` task and the persona answers twice.
        """
        key = f"persona:reply:queued:{persona_id}:{user_message_id}"
        return bool(await self.redis.set(key, "1", ex=ttl, nx=True))

    async def claim_follow_up(self, persona_id: str, conversation_id: str, ttl: int) -> bool:
        key = f"persona:follow-up:pending:{persona_id}:{conversation_id}"
        return bool(await self.redis.set(key, "1", ex=ttl, nx=True))

    async def reserve_daily_follow_up(self, key: str, budget: int) -> bool:
        """Reserve one daily initiation slot before queuing its task."""
        count = await self.redis.incr(key)
        if count == 1:
            await self.redis.expire(key, 2 * 24 * 60 * 60)
        if count <= budget:
            return True
        await self.redis.decr(key)
        return False

    async def release_follow_up_claim(self, persona_id: str, conversation_id: str) -> None:
        await self.redis.delete(f"persona:follow-up:pending:{persona_id}:{conversation_id}")
