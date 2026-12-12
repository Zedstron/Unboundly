import asyncio
import json
import time

from redis.asyncio import Redis

from app.api.routes import service, services
from app.core.logger import get_logger
from app.infrastructure.memory import ShortTermMemory
from app.infrastructure.sqlite import (
    get_external_id,
    get_last_user_message,
    mark_message_seen,
    save_message,
    set_external_id,
)
from app.services.bridges.models import Operation
from app.services.bridges.registry import registry

logger = get_logger(__name__)


async def bridge_signal(session: str, operation: Operation, source = None, **kwargs):
    logger.debug(
        "bridge_signal session=%s operation=%s source=%s fields=%s",
        session,
        operation,
        source,
        sorted(kwargs),
    )
    if source and source != "local":
        future = registry.get(source).signal(session, operation, **kwargs)

        if future is None:
            logger.debug("Identity Bridge in corrupt state; skipping operation=%s", operation)
            return None

        return await future

    return None


def transport_message_id(result) -> str | None:
    if isinstance(result, str):
        return result

    if not isinstance(result, dict):
        return None

    candidate = result.get("id") or result.get("messageId")
    if isinstance(candidate, dict):
        candidate = candidate.get("_serialized") or candidate.get("id")

    return str(candidate) if candidate is not None else None

async def publish_presence(redis: Redis, persona_id: str, presence: dict) -> None:
    logger.debug(f"[publish_presence] Publishing presence for persona_id={persona_id}, presence={presence}")
    try:
        await redis.publish(
            f"persona:presence:{persona_id}",
            json.dumps({
                "type": "presence",
                "persona_id": persona_id,
                **presence,
            }),
        )
        logger.info(f"[publish_presence] Successfully published presence for persona_id={persona_id}")
    except Exception:
        logger.exception(f"[publish_presence] Error publishing presence for persona_id={persona_id}")


async def worker_task(redis: Redis) -> None:
    life_tick_at = 0.0
    unread_sweep_at: dict[str, float] = {}
    logger.info("[worker_task] Worker task started")
    try:
        memory = ShortTermMemory(redis)

        while True:
            try:
                now = asyncio.get_running_loop().time()

                if now >= life_tick_at:
                    logger.debug(f"[worker_task] Running life_tick at {now}")

                    for conversation_service in services():
                        persona_id = conversation_service.persona["id"]
                        logger.debug(f"[worker_task/life_tick] Processing life_tick for persona_id={persona_id}")
                        
                        try:
                            result = await conversation_service.life_tick()
                            logger.debug(f"[worker_task/life_tick] life_tick result for persona_id={persona_id}: changed={result['changed']}, became_online={result['became_online']}")

                            if result["changed"]:
                                logger.info(f"[worker_task/life_tick] Presence changed for persona_id={persona_id}, publishing update")
                                await publish_presence(redis, persona_id, result["presence"])
                                try:
                                    # TODO: possibly decide per bridge type e.g. online in insta but not in whatsapp, for now its always insta
                                    # Also thread_id needed which is not currently being handeled
                                    # await bridge_signal(persona_id, Operation.SET_ONLINE, source="instagram", online=bool(result["presence"].get("online")))
                                    pass
                                except Exception:
                                    logger.exception("Failed to update online presence for persona_id=%s", persona_id)

                            if result["became_online"] or (
                                bool(result["presence"].get("online"))
                                and now - unread_sweep_at.get(persona_id, 0.0) >= 30
                            ):
                                unread_sweep_at[persona_id] = now
                                logger.info("[worker_task/life_tick] Sweeping unread messages for persona_id=%s", persona_id)
                                unread_actions = await conversation_service.process_unread_messages()
                                logger.debug(f"[worker_task/life_tick] Processing {len(unread_actions)} unread message actions for persona_id={persona_id}")
                                
                                for action in unread_actions:
                                    channel = f"persona:out:{conversation_service.persona['id']}:{action['conversation_id']}"
                                    logger.debug(f"[worker_task/life_tick] Processing seen status for message_id={action['message_id']}, conversation_id={action['conversation_id']}")

                                    # mark seen in local db for persistence
                                    await mark_message_seen(action["conversation_id"], action["message_id"])

                                    source = action.get("source")
                                    if source and source != "local":
                                        # mark seen in actual identity bridge e.g. Whatsapp|Instagram
                                        await bridge_signal(persona_id, Operation.MARK_SEEN, source=source, chat_id=action['conversation_id'], message_id=action["message_id"])
                                    else:
                                        # mark seen in local UI (Realtime pub/sub)
                                        await redis.publish(channel, json.dumps({
                                            "type": "status",
                                            "persona_id": conversation_service.persona["id"],
                                            "conversation_id": action["conversation_id"],
                                            "message_id": action["message_id"],
                                            "status": "seen",
                                        }))

                            scheduled = await conversation_service.schedule_self_follow_ups()
                            if scheduled:
                                logger.info("[worker_task/life_tick] Scheduled %s self follow-up(s) for persona_id=%s", scheduled, persona_id)

                            # Promises the persona made ("I'll message you tonight")
                            # are claimed and delivered according to its own rhythm.
                            try:
                                due_commitments = await conversation_service.process_due_commitments()
                                if due_commitments:
                                    logger.info("[worker_task/life_tick] Queued %s due commitment(s) for persona_id=%s", due_commitments, persona_id)
                            except Exception:
                                logger.exception("[worker_task/life_tick] Commitment processing failed for persona_id=%s", persona_id)

                        except Exception:
                            logger.exception(f"[worker_task/life_tick] Error processing life_tick for persona_id={persona_id}")

                    life_tick_at = now + 30
                    logger.debug(f"[worker_task] Next life_tick scheduled for {life_tick_at}")

                logger.debug("[worker_task] Fetching due tasks from memory")
                # Requeue anything whose worker died mid-task before claiming
                # new work, so a crash does not permanently lose a reply.
                try:
                    await memory.recover_inflight()
                except Exception:
                    logger.exception("[worker_task] Failed to recover in-flight tasks")

                due_items = await memory.due(limit=50)
                logger.debug(f"[worker_task] Got {len(due_items)} due tasks from memory")
                
                for item in due_items:
                    payload = item["payload"]
                    item_key = item["key"]
                    retry_task = False
                    logger.debug(f"[worker_task/process_due_item] Processing task: key={item_key}, payload={payload}")

                    try:
                        if item_key == "presence_offline":
                            logger.info("[worker_task/presence_offline] Ignoring legacy presence timeout")
                            continue

                        logger.debug(f"[worker_task/reply] Getting conversation service for persona_id={payload['persona_id']}")
                        conversation_service = service(payload["persona_id"])

                        persona_id = payload["persona_id"]
                        conversation_id = payload["conversation_id"]
                        source = payload.get("source")
                        commitment_id = payload.get("commitment_id")

                        if item_key == "commitment_reply":
                            # Fire-time presence gate: only keep a promise when the
                            # persona is actually available; otherwise requeue it
                            # inside its window or let it expire.
                            presence = await conversation_service.get_presence()
                            if not presence.get("online") or presence.get("busy"):
                                if commitment_id:
                                    await conversation_service.settle_commitment(int(commitment_id), False)
                                logger.info("[worker_task/commitment] Persona unavailable; deferred follow-up id=%s", commitment_id)
                                continue

                        if "memory" in item_key:
                            # Memory-only task: store what the user said without replying.
                            logger.debug(f"[worker_task/memory] Storing memories for conversation_id={conversation_id}, persona_id={persona_id}")
                            await conversation_service.remember_message(
                                conversation_id,
                                text=payload.get("text"),
                                sender_id=payload.get("sender_id"),
                                sender_name=payload.get("sender_name"),
                                user_message_id=payload.get("user_message_id"),
                                source=source,
                            )
                            continue

                        if "reply" in item_key:
                            user_mid = payload.get("user_message_id")
                            logger.debug(f"[worker_task/reply] Marking conversation messages as seen: conversation_id={conversation_id}, user_message_id={user_mid}")
                            try:
                                await conversation_service.mark_conversation_seen(
                                    conversation_id,
                                    source=source,
                                    up_to_message_id=int(user_mid) if user_mid is not None else None,
                                )
                            except Exception:
                                logger.exception("Failed to mark conversation seen: conversation_id=%s", conversation_id)

                        # Always generate fresh. A pre-set text on a replayed
                        # task is what caused echoed replies (the user's own
                        # words being sent back as the persona's message).
                        try:
                            start_time = time.time()
                            response = await conversation_service.generate_reply(
                                conversation_id,
                                initiative=payload.get("trigger"),
                                source=source,
                                sender_id=payload.get("sender_id"),
                                sender_name=payload.get("sender_name"),
                                reply_to_message_id=payload.get("reply_to_message_id"),
                                reply_to_text=payload.get("reply_to_text"),
                                confide_context=payload.get("confide_context"),
                                commitment_context=payload.get("commitment_context"),
                            )
                            elapsed = time.time() - start_time
                            logger.info(f"[worker_task/reply] Response generated fresh in {elapsed:.2f}s: conversation_id={conversation_id}, type={response.type}, text_length={len(response.text or '')}")
                        except Exception:
                            logger.exception(f"[worker_task/reply] Error generating reply for conversation_id={conversation_id}")
                            # Never send a canned fallback: if generation fails,
                            # retry the task instead of risking an echo. A
                            # commitment has its own durable retry schedule, so
                            # settling it is enough there.
                            if commitment_id:
                                await conversation_service.settle_commitment(int(commitment_id), False)
                            else:
                                retry_task = True
                            continue

                        # Resolve the provider message id to quote for a reply.
                        # ``payload`` may already carry the inbound id for a
                        # normal turn; autonomous follow-ups fall back to the
                        # conversation's last user message.
                        target_external_id = payload.get("reply_to_external_id")
                        if response.type == "reply" and not target_external_id:
                            target_external_id = await get_external_id(
                                payload.get("user_message_id")
                            ) if payload.get("user_message_id") else None
                        if response.type == "reply" and not target_external_id:
                            last_user_message = await get_last_user_message(persona_id, conversation_id)
                            target_external_id = (last_user_message or {}).get("external_id")

                        try:
                            await conversation_service.mark_conversation_seen(conversation_id, source=source)
                        except Exception:
                            logger.exception("Failed to mark conversation seen after bot reply: conversation_id=%s", conversation_id)

                        if response.type == "reaction":
                            # A reaction has no text of its own; it targets the
                            # inbound message. Nothing is stored as a bot text.
                            # Bridges address messages by their provider id,
                            # while the local UI uses our own database id.
                            if source and source != "local":
                                reaction_target = payload.get("reply_to_external_id") or target_external_id
                                if not reaction_target:
                                    last_user_message = await get_last_user_message(persona_id, conversation_id)
                                    reaction_target = (last_user_message or {}).get("external_id")
                            else:
                                reaction_target = payload.get("user_message_id")
                                if not reaction_target:
                                    last_user_message = await get_last_user_message(persona_id, conversation_id)
                                    reaction_target = (last_user_message or {}).get("id")

                            if not reaction_target:
                                logger.warning("[worker_task/reaction] No target message id available; skipping reaction: conversation_id=%s", conversation_id)
                                continue

                            if source and source != "local":
                                try:
                                    await bridge_signal(
                                        payload["persona_id"],
                                        Operation.SEND_REACTION,
                                        source=source,
                                        message_id=reaction_target,
                                        reaction=response.reaction,
                                        chat_id=conversation_id,
                                    )
                                except Exception:
                                    logger.exception("Failed to send reaction through bridge %s: conversation_id=%s", source, conversation_id)
                            else:
                                channel = f"persona:out:{payload['persona_id']}:{conversation_id}"
                                await redis.publish(channel, json.dumps({
                                    "type": "reaction",
                                    "persona_id": payload["persona_id"],
                                    "conversation_id": conversation_id,
                                    "target_message_id": reaction_target,
                                    "reaction": response.reaction,
                                }))
                            # A reaction still answers the message, so a pending
                            # promise is considered kept. Without this the
                            # commitment stayed claimed and stale recovery
                            # re-delivered it as a duplicate.
                            if commitment_id:
                                await conversation_service.settle_commitment(int(commitment_id), True)
                            continue

                        bot_text = response.text or ""
                        quoted_message_id = None
                        if response.type == "reply" and target_external_id:
                            quoted_message_id = target_external_id
                        elif response.type == "reply":
                            # Quoting was requested but no provider id is known;
                            # degrade to a normal text message rather than fail.
                            logger.warning("[worker_task/reply] Quote requested but no external message id found; sending plain text: conversation_id=%s", conversation_id)

                        logger.debug(f"[worker_task/reply] Saving bot message: persona_id={persona_id}, conversation_id={conversation_id}, text_length={len(bot_text)}")
                        bot_message_id = await save_message(payload['persona_id'], conversation_id, 'bot', bot_text, 'seen', source=source)
                        logger.info(f"[worker_task/reply] Bot message saved: message_id={bot_message_id}, conversation_id={conversation_id}")

                        if source and source != "local":
                            # Route reply directly to bridge
                            try:
                                result = await bridge_signal(
                                    payload["persona_id"],
                                    Operation.SEND_MESSAGE,
                                    source=source,
                                    to=conversation_id,
                                    text=bot_text,
                                    quoted_message_id=quoted_message_id,
                                )
                                external_id = transport_message_id(result)
                                if external_id:
                                    await set_external_id(bot_message_id, source, external_id)
                            except Exception:
                                logger.exception("Failed to send bot message through bridge %s: conversation_id=%s", source, conversation_id)
                        else:
                            # Route reply to local UI pub/sub
                            channel = f"persona:out:{payload['persona_id']}:{conversation_id}"
                            logger.debug(f"[worker_task/reply] Publishing bot message to UI: channel={channel}, message_id={bot_message_id}")

                            await redis.publish(channel, json.dumps({
                                "type": "message",
                                "persona_id": payload["persona_id"],
                                "conversation_id": conversation_id,
                                "message_id": bot_message_id,
                                "text": bot_text,
                                "reply_to_message_id": quoted_message_id,
                            }))
                            logger.debug(f"[worker_task/reply] Bot message published: conversation_id={conversation_id}")

                        # The promise (if this was one) was kept.
                        if commitment_id:
                            await conversation_service.settle_commitment(int(commitment_id), True)

                        # The reply may itself contain a new promise; record it so
                        # the persona follows through on what it just said.
                        if response.commitment is not None:
                            await conversation_service.schedule_commitment(
                                conversation_id,
                                response.commitment,
                                source=source,
                                sender_id=payload.get("sender_id"),
                                sender_name=payload.get("sender_name"),
                            )


                    except Exception:
                        retry_task = True
                        logger.exception(f"[worker_task/process_due_item] Error processing item key={item_key}")
                    finally:
                        try:
                            if retry_task:
                                await memory.retry(item)
                            else:
                                await memory.ack(item)
                        except Exception:
                            logger.exception(
                                "[worker_task/process_due_item] Failed to finalize task key=%s",
                                item_key,
                            )

                logger.debug("[worker_task] Sleeping for 1 second before next iteration")
                await asyncio.sleep(1)
                
            except Exception:
                logger.exception("[worker_task] Unexpected error in worker loop")
                await asyncio.sleep(1)
                
    except asyncio.CancelledError:
        logger.info("[worker_task] Worker task cancelled")
    except Exception:
        logger.exception("[worker_task] Fatal error in worker task")
