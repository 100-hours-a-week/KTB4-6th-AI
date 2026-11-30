import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from meety_ai.chat.schemas import ChatAnswer, Citation
from meety_ai.messaging import consumer, tasks
from meety_ai.messaging.consumer import handle_message
from meety_ai.settings import Settings
from meety_ai.speaker_embedding.schemas import SpeakerEmbeddingResponse
from meety_ai.summary.chain import create_summary_chain

TOKEN = "f47ac10b-58cc-4372-a567-0e02b2c3d479"


def summary_request(**overrides):
    return {
        "schemaVersion": 1,
        "aiRequestId": 101,
        "processingToken": TOKEN,
        "requestType": "SUMMARY",
        "input": {
            "requestId": "101",
            "meetingId": 42,
            "title": "주간 개발 회의",
            "purpose": "진행 상황 공유",
            "note": "",
            "regenerationReason": None,
            "meetingStartedAt": "2026-11-09T10:00:00+09:00",
            "speakers": [],
            "segments": [
                {
                    "segmentId": 801,
                    "speakerId": 1,
                    "displayName": "이동훈",
                    "sequenceNumber": 1,
                    "content": "이번 주 배포 일정을 정하겠습니다.",
                    "startedAtMs": 0,
                    "endedAtMs": 2500,
                }
            ],
        },
        **overrides,
    }


def incoming(body: bytes, calls: list):
    """ack 호출을 발행 기록과 같은 목록에 남겨 호출 순서를 비교할 수 있게 한다."""
    return SimpleNamespace(
        body=body, redelivered=False, ack=AsyncMock(side_effect=lambda: calls.append("ack"))
    )


def recorder(calls: list):
    async def publish(body: bytes) -> None:
        calls.append(json.loads(body))

    return publish


def app_state(chain=None):
    return SimpleNamespace(
        summary_chain=chain or create_summary_chain(FakeListChatModel(responses=["# 요약"])),
        settings=Settings(_env_file=None),
    )


def failed(code: str) -> dict:
    return {
        "schemaVersion": 1,
        "aiRequestId": 101,
        "processingToken": TOKEN,
        "requestType": "SUMMARY",
        "eventType": "FAILED",
        "error": {"code": code},
    }


# 테스트 이름: test_summary_request_publishes_succeeded_and_acks
# 목적: 요약 요청에 같은 ID·토큰·유형의 SUCCEEDED를 발행하고, 발행 확인 뒤에만 ACK하는지 보호한다.
# 준비: 고정 응답 요약 chain, 발행 내용을 기록하는 가짜 publish, ack 호출을 기록하는 가짜 메시지.
# 실행: SUMMARY 요청 envelope를 handle_message에 전달한다.
# 기대 결과: 결과 1건 발행(eventType=SUCCEEDED, result.content, ID·토큰·유형 동일) 뒤 ack 1회.
# 실패 조건: 식별 필드 누락·변경, result 형식 변경, 발행 전 ACK 또는 ACK 누락.
async def test_summary_request_publishes_succeeded_and_acks():
    calls = []
    message = incoming(json.dumps(summary_request()).encode(), calls)

    await handle_message(message, tasks.SUMMARY, app_state(), recorder(calls))

    assert calls == [
        {
            "schemaVersion": 1,
            "aiRequestId": 101,
            "processingToken": TOKEN,
            "requestType": "SUMMARY",
            "eventType": "SUCCEEDED",
            "result": {"content": "# 요약"},
        },
        "ack",
    ]


# 테스트 이름: test_rejected_request_publishes_failed_and_acks
# 목적: 처리할 수 없는 요청을 미확인으로 남기지 않고 최종 실패 코드와 함께 돌려보내는지 보호한다.
# 준비: 잘못된 input, 지원하지 않는 schemaVersion, 다른 큐의 requestType 요청을 준비한다.
# 실행: 각 요청을 요약 작업의 handle_message에 전달한다.
# 기대 결과: FAILED / invalid_request 1건 발행 뒤 ack 1회.
# 실패 조건: 검증 오류가 예외로 새어 ACK되지 않거나, 다른 코드·식별 필드로 발행된다.
@pytest.mark.parametrize(
    "overrides",
    [
        {"input": {"audioUrl": "https://example.com/audio?signature=secret"}},
        {"schemaVersion": 2},
        {"requestType": "METRIC"},
    ],
    ids=["invalid_input", "unsupported_version", "wrong_request_type"],
)
async def test_rejected_request_publishes_failed_and_acks(overrides):
    calls = []
    message = incoming(json.dumps(summary_request(**overrides)).encode(), calls)

    await handle_message(message, tasks.SUMMARY, app_state(), recorder(calls))

    expected = failed("invalid_request")
    expected["requestType"] = overrides.get("requestType", "SUMMARY")
    assert calls == [expected, "ack"]


# 테스트 이름: test_unexpected_error_publishes_internal_error_and_acks
# 목적: TaskError가 아닌 예외도 실패 결과로 돌려보내 같은 요청이 재전달 루프에 빠지지 않게 한다.
# 준비: 호출 시 RuntimeError를 던지는 요약 chain.
# 실행: 정상 요약 요청을 handle_message에 전달한다.
# 기대 결과: FAILED / internal_error 1건 발행 뒤 ack 1회.
# 실패 조건: 예외가 전파돼 발행·ACK가 없거나 다른 코드로 발행된다.
async def test_unexpected_error_publishes_internal_error_and_acks():
    calls = []
    chain = SimpleNamespace(ainvoke=AsyncMock(side_effect=RuntimeError("예상하지 못한 오류")))
    message = incoming(json.dumps(summary_request()).encode(), calls)

    await handle_message(message, tasks.SUMMARY, app_state(chain), recorder(calls))

    assert calls == [failed("internal_error"), "ack"]


# 테스트 이름: test_unreadable_envelope_acks_without_publishing
# 목적: 결과를 돌려보낼 식별자가 없는 요청을 DLQ 도입 전까지 ACK해 반복 수신을 막는지 보호한다.
# 준비: JSON이 아닌 본문과 aiRequestId가 없는 본문.
# 실행: 각 본문을 handle_message에 전달한다.
# 기대 결과: 발행 없이 ack 1회.
# 실패 조건: 예외로 ACK되지 않거나, 식별자 없는 결과를 발행한다.
@pytest.mark.parametrize(
    "body",
    [b"{not json", json.dumps({**summary_request(), "aiRequestId": None}).encode()],
    ids=["not_json", "missing_id"],
)
async def test_unreadable_envelope_acks_without_publishing(body):
    calls = []

    await handle_message(incoming(body, calls), tasks.SUMMARY, app_state(), recorder(calls))

    assert calls == ["ack"]


# 테스트 이름: test_publish_failure_leaves_request_unacked
# 목적: 결과 발행을 확인하지 못하면 원래 요청을 ACK하지 않아 재전달되게 하는지 보호한다.
# 준비: 항상 실패하는 publish, 재시도 대기를 없앤 asyncio.sleep.
# 실행: 정상 요약 요청을 handle_message에 전달한다.
# 기대 결과: 정해진 횟수만큼 발행을 시도하고 ack는 호출하지 않는다.
# 실패 조건: 발행 실패 뒤 ACK하거나, 재시도 없이 포기하거나, 예외가 전파된다.
async def test_publish_failure_leaves_request_unacked(monkeypatch):
    monkeypatch.setattr(consumer.asyncio, "sleep", AsyncMock())
    publish = AsyncMock(side_effect=ConnectionError("발행 실패"))
    message = incoming(json.dumps(summary_request()).encode(), [])

    await handle_message(message, tasks.SUMMARY, app_state(), publish)

    assert publish.await_count == consumer.PUBLISH_ATTEMPTS
    message.ack.assert_not_awaited()


def envelope(request_type: str, input_: dict) -> bytes:
    return json.dumps(
        {
            "schemaVersion": 1,
            "aiRequestId": 101,
            "processingToken": TOKEN,
            "requestType": request_type,
            "input": input_,
        }
    ).encode()


async def fake_diarize(audio_url, timeout_seconds):
    return [{"speaker_id": 1, "start_ms": 0, "end_ms": 2500}]


def speaker_embedding(model_version: str):
    async def embed(audio_url, timeout_seconds):
        return SpeakerEmbeddingResponse(model_version=model_version, embedding=[0.12, -0.34])

    return embed


AUDIO_URL = "https://example.com/audio?signature=secret"
SEGMENT = {"segmentId": 801, "content": "배포는 금요일입니다.", "startedAtMs": 0, "endedAtMs": 2500}


# 테스트 이름: test_task_publishes_result_in_contract_shape
# 목적: 지표·챗봇·화자 분리·음성 임베딩 요청이 기존 HTTP 응답과 같은 result로 발행되는지 보호한다.
# 준비: LLM·Modal 호출을 고정 결과로 대체하고, 화자 미확인 구간·근거 ID null을 포함한다.
# 실행: 작업별 요청 envelope를 해당 작업의 handle_message에 전달한다.
# 기대 결과: SUCCEEDED와 이슈 #158 형식의 result 발행 뒤 ack 1회.
# 실패 조건: 화자 분리의 speakerId null이 빠지거나, 챗봇 근거의 null ID가 남거나, 형식이 달라진다.
@pytest.mark.parametrize(
    "task,input_,expected",
    [
        (
            tasks.METRIC,
            {"requestId": "101", "meetingId": 42, "summary": "배포 논의", "segments": []},
            {
                "requestId": "101",
                "meetingId": 42,
                "offTopic": {"durationMs": None},
                "agendas": None,
            },
        ),
        (
            tasks.CHAT,
            {
                "aiRequestId": 101,
                "meetingId": 42,
                "teamId": 1,
                "question": "배포 일정은?",
                "conversationHistory": [],
                "transcriptSegments": [],
            },
            {
                "answer": "**금요일**입니다.",
                "citations": [{"sourceType": "transcript", "meetingId": 42, "segmentId": 801}],
            },
        ),
        (
            tasks.DIARIZATION,
            {
                "requestId": "101",
                "meetingId": 42,
                "audioUrl": AUDIO_URL,
                "segments": [
                    SEGMENT,
                    {**SEGMENT, "segmentId": 802, "startedAtMs": 9000, "endedAtMs": 9500},
                ],
            },
            {
                "meetingId": 42,
                "segments": [
                    {**SEGMENT, "speakerId": 1},
                    {
                        **SEGMENT,
                        "segmentId": 802,
                        "startedAtMs": 9000,
                        "endedAtMs": 9500,
                        "speakerId": None,
                    },
                ],
            },
        ),
        (
            tasks.SPEAKER_EMBEDDING,
            {"audioUrl": AUDIO_URL, "targetModelVersion": "speaker-model-v2"},
            {"modelVersion": "speaker-model-v2", "embedding": [0.12, -0.34]},
        ),
    ],
    ids=["metric", "chat", "diarization", "speaker_embedding"],
)
async def test_task_publishes_result_in_contract_shape(monkeypatch, task, input_, expected):
    answer = ChatAnswer(
        answer="**금요일**입니다.",
        citations=[Citation(source_type="transcript", meeting_id=42, segment_id=801)],
    )
    monkeypatch.setattr(tasks, "generate_answer", AsyncMock(return_value=answer))
    monkeypatch.setattr(tasks, "embed_speaker", speaker_embedding("speaker-model-v2"))
    state = app_state()
    # 전사가 없는 지표 요청은 chain을 호출하지 않는다.
    state.metric_chain = None
    state.chat_model = object()
    state.backend_client = object()
    state.diarize = fake_diarize
    calls = []

    await handle_message(
        incoming(envelope(task.request_type, input_), calls), task, state, recorder(calls)
    )

    assert calls == [
        {
            "schemaVersion": 1,
            "aiRequestId": 101,
            "processingToken": TOKEN,
            "requestType": task.request_type,
            "eventType": "SUCCEEDED",
            "result": expected,
        },
        "ack",
    ]


# 테스트 이름: test_speaker_embedding_model_mismatch_publishes_failed
# 목적: 모델 교체 중 기대와 다른 모델로 계산한 벡터를 성공으로 돌려보내지 않는지 보호한다.
# 준비: v1을 반환하는 임베딩 호출과 targetModelVersion=v2 요청.
# 실행: 음성 임베딩 요청을 handle_message에 전달한다.
# 기대 결과: FAILED / model_version_mismatch 발행 뒤 ack 1회.
# 실패 조건: 다른 버전의 벡터를 SUCCEEDED로 발행하거나 다른 코드로 실패한다.
async def test_speaker_embedding_model_mismatch_publishes_failed(monkeypatch):
    monkeypatch.setattr(tasks, "embed_speaker", speaker_embedding("speaker-model-v1"))
    calls = []
    body = envelope(
        "SPEAKER_EMBEDDING", {"audioUrl": AUDIO_URL, "targetModelVersion": "speaker-model-v2"}
    )

    await handle_message(
        incoming(body, calls), tasks.SPEAKER_EMBEDDING, app_state(), recorder(calls)
    )

    expected = failed("model_version_mismatch")
    expected["requestType"] = "SPEAKER_EMBEDDING"
    assert calls == [expected, "ack"]
