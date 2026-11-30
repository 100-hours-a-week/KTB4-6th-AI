"""요청·결과 메시지의 공통 필드를 정의한다."""

from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints

from meety_ai.core.schemas import Message, NonNegativeInt

RequestType = Literal["SUMMARY", "DIARIZATION", "METRIC", "CHAT", "SPEAKER_EMBEDDING"]
SCHEMA_VERSION = 1


class TaskRequest(Message):
    # 지원하지 않는 버전에도 실패 결과를 돌려보낼 수 있도록 값 검사는 처리 단계에서 한다.
    schema_version: int
    ai_request_id: NonNegativeInt
    processing_token: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    request_type: RequestType
    input: dict[str, Any]


class EventError(Message):
    code: str


class TaskEvent(Message):
    schema_version: int = SCHEMA_VERSION
    ai_request_id: NonNegativeInt
    processing_token: str
    request_type: RequestType
    event_type: Literal["SUCCEEDED", "FAILED"]
    result: dict[str, Any] | None = Field(default=None, exclude_if=lambda value: value is None)
    error: EventError | None = Field(default=None, exclude_if=lambda value: value is None)

    @classmethod
    def succeeded(cls, request: TaskRequest, result: dict[str, Any]) -> "TaskEvent":
        return cls(**_identity(request), event_type="SUCCEEDED", result=result)

    @classmethod
    def failed(cls, request: TaskRequest, code: str) -> "TaskEvent":
        return cls(**_identity(request), event_type="FAILED", error=EventError(code=code))

    def to_bytes(self) -> bytes:
        return self.model_dump_json(by_alias=True).encode()


def _identity(request: TaskRequest) -> dict[str, Any]:
    """요청의 작업 ID·토큰·유형을 결과에 그대로 옮긴다."""
    return {
        "ai_request_id": request.ai_request_id,
        "processing_token": request.processing_token,
        "request_type": request.request_type,
    }
