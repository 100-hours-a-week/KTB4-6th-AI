"""요청 큐와 기존 AI 작업 함수를 연결한다."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog

from meety_ai.chat.agent import generate_answer
from meety_ai.chat.router import chat_ready
from meety_ai.chat.schemas import ChatRequest
from meety_ai.core.errors import TaskError
from meety_ai.core.schemas import Message
from meety_ai.diarization.router import diarize, run_diarization
from meety_ai.diarization.schemas import DiarizationRequest
from meety_ai.messaging.envelope import RequestType
from meety_ai.metric.router import run_metric
from meety_ai.metric.schemas import MetricRequest
from meety_ai.speaker_embedding.router import embed_speaker
from meety_ai.speaker_embedding.schemas import SpeakerEmbeddingTaskRequest
from meety_ai.summary.router import run_summary
from meety_ai.summary.schemas import SummaryRequest

logger = structlog.stdlib.get_logger(__name__)


@dataclass(frozen=True)
class Task:
    request_type: RequestType
    queue: str
    input_model: type[Message]
    # 검증된 input과 앱 상태를 받아 결과 메시지의 result를 반환한다. 실패는 TaskError로 전달한다.
    run: Callable[[Any, Any], Awaitable[dict[str, Any]]]


def _dump(model: Message, **kwargs: Any) -> dict[str, Any]:
    return model.model_dump(by_alias=True, mode="json", **kwargs)


async def _summary(payload: SummaryRequest, state: Any) -> dict[str, Any]:
    markdown = await run_summary(payload, state.summary_chain, model=state.settings.summary_model)
    return {"content": markdown}


async def _metric(payload: MetricRequest, state: Any) -> dict[str, Any]:
    return _dump(await run_metric(payload, state.metric_chain))


async def _chat(payload: ChatRequest, state: Any) -> dict[str, Any]:
    if not chat_ready(state):
        raise TaskError("generation_failed", "챗봇 서버 설정이 준비되지 않았습니다.")
    answer = await generate_answer(
        payload,
        state.chat_model,
        state.backend_client,
        timeout_seconds=state.settings.chat_timeout_seconds,
    )
    # HTTP 응답과 같이 근거 유형에 해당하지 않는 ID(null)는 뺀다.
    return _dump(answer, exclude_none=True)


async def _diarization(payload: DiarizationRequest, state: Any) -> dict[str, Any]:
    response = await run_diarization(
        payload,
        state.settings.diarization_timeout_seconds,
        # 부하테스트 진입점은 app.state에 가짜 화자 분리를 넣는다.
        getattr(state, "diarize", diarize),
    )
    # 판단할 수 없는 구간의 speakerId는 null로 유지해야 하므로 None을 빼지 않는다.
    return _dump(response)


async def _speaker_embedding(payload: SpeakerEmbeddingTaskRequest, state: Any) -> dict[str, Any]:
    response = await embed_speaker(
        payload.audio_url, state.settings.speaker_embedding_timeout_seconds
    )
    target = payload.target_model_version
    if target is not None and response.model_version != target:
        # 배포된 모델은 하나뿐이라 고를 수 없으므로, 기대와 다르면 재시도할 수 있는 실패로 알린다.
        logger.warning(
            "speaker_embedding_model_mismatch",
            target_model_version=target,
            model_version=response.model_version,
        )
        raise TaskError("model_version_mismatch", "요청한 모델 버전과 배포된 모델이 다릅니다.")
    return _dump(response)


SUMMARY = Task("SUMMARY", "meety.ai.summary.request", SummaryRequest, _summary)
METRIC = Task("METRIC", "meety.ai.metric.request", MetricRequest, _metric)
CHAT = Task("CHAT", "meety.ai.chat.request", ChatRequest, _chat)
DIARIZATION = Task("DIARIZATION", "meety.ai.diarization.request", DiarizationRequest, _diarization)
SPEAKER_EMBEDDING = Task(
    "SPEAKER_EMBEDDING",
    "meety.ai.speaker-embedding.request",
    SpeakerEmbeddingTaskRequest,
    _speaker_embedding,
)
