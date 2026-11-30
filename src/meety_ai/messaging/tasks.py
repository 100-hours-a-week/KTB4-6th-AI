"""요청 큐와 기존 AI 작업 함수를 연결한다."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from meety_ai.core.schemas import Message
from meety_ai.messaging.envelope import RequestType
from meety_ai.summary.router import run_summary
from meety_ai.summary.schemas import SummaryRequest


@dataclass(frozen=True)
class Task:
    request_type: RequestType
    queue: str
    input_model: type[Message]
    # 검증된 input과 앱 상태를 받아 결과 메시지의 result를 반환한다. 실패는 TaskError로 전달한다.
    run: Callable[[Any, Any], Awaitable[dict[str, Any]]]


async def _summary(payload: SummaryRequest, state: Any) -> dict[str, Any]:
    markdown = await run_summary(payload, state.summary_chain, model=state.settings.summary_model)
    return {"content": markdown}


SUMMARY = Task(
    request_type="SUMMARY",
    queue="meety.ai.summary.request",
    input_model=SummaryRequest,
    run=_summary,
)
