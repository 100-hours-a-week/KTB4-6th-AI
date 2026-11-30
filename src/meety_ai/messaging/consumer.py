"""요청 큐를 구독해 작업을 실행하고, 결과 발행이 확인된 뒤에만 요청을 ACK한다."""

import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import aio_pika
import sentry_sdk
import structlog
from aio_pika.abc import AbstractIncomingMessage
from pydantic import ValidationError
from structlog.contextvars import bind_contextvars

from meety_ai.core.errors import TaskError
from meety_ai.messaging.envelope import SCHEMA_VERSION, TaskEvent, TaskRequest
from meety_ai.messaging.tasks import Task

logger = structlog.stdlib.get_logger(__name__)

RESPONSE_EXCHANGE = "meety.ai.response"
RESPONSE_ROUTING_KEY = "event"
PUBLISH_ATTEMPTS = 3
PUBLISH_TIMEOUT_SECONDS = 10

Publish = Callable[[bytes], Awaitable[None]]


async def _execute(task: Task, request: TaskRequest, state: Any) -> TaskEvent:
    """작업을 실행해 성공 또는 실패 결과를 만든다. 예외는 모두 실패 결과로 바꾼다."""
    try:
        if request.schema_version != SCHEMA_VERSION or request.request_type != task.request_type:
            raise TaskError("invalid_request", "지원하지 않는 메시지 버전 또는 작업 유형입니다.")
        try:
            # HTTP 본문과 같은 JSON 검증 규칙을 적용하도록 input을 JSON으로 되돌려 검증한다.
            payload = task.input_model.model_validate_json(json.dumps(request.input))
        except ValidationError as exc:
            # 오류 메시지에 presigned URL 등 입력 원문이 섞이므로 개수만 남긴다.
            logger.warning("task_invalid_input", error_count=exc.error_count())
            raise TaskError("invalid_request", "작업 입력 형식이 올바르지 않습니다.") from None
        if (meeting_id := getattr(payload, "meeting_id", None)) is not None:
            bind_contextvars(meeting_id=meeting_id)
        return TaskEvent.succeeded(request, await task.run(payload, state))
    except TaskError as error:
        return TaskEvent.failed(request, error.code)
    except Exception as exc:
        # 미확인으로 남기면 채널이 닫힐 때마다 재전달되므로 실패 결과로 돌려보낸다.
        sentry_sdk.capture_exception(exc)
        logger.error("task_unexpected_error", error_type=type(exc).__name__)
        return TaskEvent.failed(request, "internal_error")


async def handle_message(
    message: AbstractIncomingMessage, task: Task, state: Any, publish: Publish
) -> None:
    """요청 하나를 실행하고 결과를 발행한 뒤 원래 요청을 ACK한다."""
    try:
        request = TaskRequest.model_validate_json(message.body)
    except ValidationError as exc:
        # 결과를 돌려보낼 aiRequestId가 없다. DLQ가 생기기 전까지 ACK해 반복 수신을 막는다.
        sentry_sdk.capture_message("작업 요청의 공통 필드를 읽을 수 없습니다.", level="error")
        logger.error("task_invalid_envelope", queue=task.queue, error_count=exc.error_count())
        await message.ack()
        return
    bind_contextvars(
        ai_request_id=request.ai_request_id,
        request_type=request.request_type,
        redelivered=message.redelivered,
    )
    event = await _execute(task, request, state)
    body = event.to_bytes()
    for attempt in range(1, PUBLISH_ATTEMPTS + 1):
        try:
            await publish(body)
            break
        except Exception as exc:
            logger.warning(
                "task_result_publish_failed", attempt=attempt, error_type=type(exc).__name__
            )
            if attempt == PUBLISH_ATTEMPTS:
                # ACK하지 않아 채널 종료·ACK 타임아웃 뒤 재전달되게 한다(ADR-0016).
                sentry_sdk.capture_exception(exc)
                return
            await asyncio.sleep(attempt)
    await message.ack()
    logger.info("task_completed", event_type=event.event_type)


def _publisher(exchange: aio_pika.abc.AbstractExchange) -> Publish:
    async def publish(body: bytes) -> None:
        # 라우팅되지 않아 반환된 메시지는 on_return_raises로 PublishError가 된다.
        await exchange.publish(
            aio_pika.Message(
                body,
                content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            ),
            routing_key=RESPONSE_ROUTING_KEY,
            mandatory=True,
            timeout=PUBLISH_TIMEOUT_SECONDS,
        )

    return publish


@asynccontextmanager
async def run_consumers(
    url: str, tasks: list[tuple[Task, int]], state: Any, shutdown_grace_seconds: float
) -> AsyncGenerator[None, None]:
    """작업별 요청 큐를 구독하고, 종료 시 구독을 취소한 뒤 실행 중인 작업을 기다린다.

    Exchange·Queue는 Backend가 선언하므로 선언하지 않고 이름으로만 참조한다.
    """
    connection = await aio_pika.connect_robust(url)
    in_flight: set[asyncio.Task] = set()
    consumers = []
    try:
        publish_channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
        exchange = await publish_channel.get_exchange(RESPONSE_EXCHANGE, ensure=False)
        publish = _publisher(exchange)
        for task, prefetch in tasks:
            # 큐마다 채널을 나눠 한 큐의 ACK 타임아웃이 다른 큐의 요청을 재전달시키지 않게 한다.
            channel = await connection.channel()
            # prefetch가 이 큐의 동시 실행 수 한도다. aio-pika는 메시지마다 콜백 task를 만든다.
            await channel.set_qos(prefetch_count=prefetch)
            queue = await channel.get_queue(task.queue, ensure=False)

            async def on_message(message: AbstractIncomingMessage, task: Task = task) -> None:
                current = asyncio.current_task()
                in_flight.add(current)
                try:
                    with structlog.contextvars.bound_contextvars(queue=task.queue):
                        await handle_message(message, task, state, publish)
                finally:
                    in_flight.discard(current)

            consumers.append((queue, await queue.consume(on_message, no_ack=False)))
            logger.info("task_consumer_started", queue=task.queue, prefetch=prefetch)
        yield
    finally:
        for queue, tag in consumers:
            await queue.cancel(tag)
        if in_flight:
            # 유예 시간 안에 끝나지 않은 요청은 미확인으로 남아 재전달된다.
            _, pending = await asyncio.wait(in_flight, timeout=shutdown_grace_seconds)
            logger.info("task_consumers_stopping", unfinished=len(pending))
            for running in pending:
                running.cancel()
        await connection.close()
