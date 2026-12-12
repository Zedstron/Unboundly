import asyncio
import json

from app.infrastructure.memory import ShortTermMemory


class FakeRedis:
    def __init__(self):
        self.zsets = {}

    async def zadd(self, key, values):
        members = self.zsets.setdefault(key, {})
        members.update(values)

    async def zrangebyscore(self, key, minimum, maximum, start=0, num=None):
        members = self.zsets.setdefault(key, {})
        rows = [row for row, score in members.items() if minimum <= score <= maximum]
        rows.sort(key=members.get)
        return rows[start : start + num]

    async def zrem(self, key, row):
        return int(self.zsets.setdefault(key, {}).pop(row, None) is not None)


async def _due_claims_only_the_returned_jobs():
    redis = FakeRedis()
    memory = ShortTermMemory(redis)

    await memory.schedule("reply", {"conversation_id": "a"}, 1)
    await memory.schedule("reply", {"conversation_id": "b"}, 1)
    await memory.schedule("reply", {"conversation_id": "c"}, 1)

    first = await memory.due(now=1, limit=2)
    remaining = await memory.due(now=1, limit=2)

    assert len(first) == 2
    assert len(remaining) == 1
    assert {item["payload"]["conversation_id"] for item in first + remaining} == {"a", "b", "c"}


def test_due_claims_only_the_returned_jobs():
    asyncio.run(_due_claims_only_the_returned_jobs())


async def _schedule_keeps_identical_payloads_as_distinct_jobs():
    redis = FakeRedis()
    memory = ShortTermMemory(redis)

    await memory.schedule("reply", {"conversation_id": "a"}, 1)
    await memory.schedule("reply", {"conversation_id": "a"}, 2)

    rows = [json.loads(row) for row in redis.zsets["persona:schedule"]]
    assert len(rows) == 2
    assert rows[0]["id"] != rows[1]["id"]


def test_schedule_keeps_identical_payloads_as_distinct_jobs():
    asyncio.run(_schedule_keeps_identical_payloads_as_distinct_jobs())


async def _acked_jobs_leave_the_inflight_lease():
    redis = FakeRedis()
    memory = ShortTermMemory(redis)

    await memory.schedule("reply", {"conversation_id": "a"}, 1)
    first = await memory.due(now=1)

    assert len(first) == 1
    assert redis.zsets["persona:schedule:inflight"]

    await memory.ack(first[0])
    assert redis.zsets["persona:schedule:inflight"] == {}


def test_acked_jobs_leave_the_inflight_lease():
    asyncio.run(_acked_jobs_leave_the_inflight_lease())


async def _failed_jobs_are_requeued_with_an_attempt_count():
    redis = FakeRedis()
    memory = ShortTermMemory(redis)

    await memory.schedule("reply", {"conversation_id": "a"}, 1)
    first = await memory.due(now=1)

    assert await memory.retry(first[0], delay=0, now=1) is True
    second = await memory.due(now=2)

    assert len(second) == 1
    assert second[0]["payload"]["_attempts"] == 1


def test_failed_jobs_are_requeued_with_an_attempt_count():
    asyncio.run(_failed_jobs_are_requeued_with_an_attempt_count())
