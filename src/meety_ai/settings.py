"""프로세스 설정. 공급자 API 키는 `.env`의 기존 이름(접두사 없음)을 그대로 읽는다."""

from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MEETY_",
        env_file=".env",
        env_file_encoding="utf-8",
        # LangSmith 등 SDK가 직접 읽는 환경변수는 앱 설정에서 무시한다.
        extra="ignore",
        # 설정 검증 오류에 비밀값 원문이 찍히지 않게 한다.
        hide_input_in_errors=True,
    )

    environment: Literal["local", "test", "staging", "production"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    sentry_dsn: SecretStr | None = None

    # 공급자 키는 MEETY_ 접두사를 쓰지 않으므로 환경변수 이름을 명시한다.
    # 값은 SecretStr이라 repr/str과 로그에 원문이 남지 않는다.
    # 단, ValidationError.errors()/json()은 include_input=False로 호출해야 원문이 빠진다.
    speechmatics_api_key: SecretStr | None = Field(
        default=None, validation_alias="SPEECHMATICS_API_KEY"
    )
    openrouter_api_key: SecretStr | None = Field(
        default=None, validation_alias="OPENROUTER_API_KEY"
    )
    modal_token_id: str | None = Field(default=None, validation_alias="MODAL_TOKEN_ID")
    modal_token_secret: SecretStr | None = Field(
        default=None, validation_alias="MODAL_TOKEN_SECRET"
    )
    backend_base_url: str = "http://localhost:8080"
    internal_api_key: SecretStr | None = Field(default=None, validation_alias="INTERNAL_API_KEY")
    chat_model: str = "openai/gpt-6-luna"
    chat_timeout_seconds: float = Field(default=60.0, gt=0)
    # BE도 180초에 끊으므로 AI가 먼저 정확한 실패 코드를 보내도록 더 짧게 둔다.
    assistant_timeout_seconds: float = Field(default=175.0, gt=0)

    summary_model: str = "openai/gpt-6-luna"
    summary_timeout_seconds: float = Field(default=180.0, gt=0)
    # Modal 함수 자체 제한(3600초)과 맞춘 SDK 호출 대기 시간이다.
    diarization_timeout_seconds: float = Field(default=3600.0, gt=0)
    # BE와 합의한 처리 제한 시간이며 Modal 콜드 스타트를 포함한다.
    speaker_embedding_timeout_seconds: float = Field(default=60.0, gt=0)


class LiveSettings(Settings):
    """실시간 서비스에 필요한 설정."""

    max_recording_connections: int = Field(default=20, gt=0)
    modal_stt_url: str = Field(pattern=r"^wss://[^\s]+$")
    modal_proxy_token_id: SecretStr = Field(validation_alias="MODAL_PROXY_TOKEN_ID")
    modal_proxy_token_secret: SecretStr = Field(validation_alias="MODAL_PROXY_TOKEN_SECRET")
    modal_stt_start_timeout_seconds: float = Field(default=240, gt=0)
    openrouter_api_key: SecretStr = Field(validation_alias="OPENROUTER_API_KEY")
    internal_api_key: SecretStr = Field(validation_alias="INTERNAL_API_KEY")
    stt_context_model: str = "openai/gpt-6-luna"
    stt_context_timeout_seconds: float = Field(default=30.0, gt=0)


class AnalysisSettings(Settings):
    """분석 서비스에 필요한 설정."""

    openrouter_api_key: SecretStr = Field(validation_alias="OPENROUTER_API_KEY")
    modal_token_id: str = Field(validation_alias="MODAL_TOKEN_ID")
    modal_token_secret: SecretStr = Field(validation_alias="MODAL_TOKEN_SECRET")
    # 비어 있으면 RabbitMQ 작업 수신을 시작하지 않는다. 인증 정보가 포함되므로 SecretStr로 둔다.
    rabbitmq_url: SecretStr | None = None
    # 큐별 prefetch는 해당 작업의 동시 실행 수 한도다.
    summary_prefetch: int = Field(default=4, gt=0)
    metric_prefetch: int = Field(default=4, gt=0)
    chat_prefetch: int = Field(default=8, gt=0)
    # 화자 분리는 L4 GPU에서 오래 실행되므로 적게 받는다.
    diarization_prefetch: int = Field(default=2, gt=0)
    speaker_embedding_prefetch: int = Field(default=4, gt=0)
    # 종료 시 실행 중인 작업을 기다리는 시간. 넘기면 요청은 미확인으로 남아 재전달된다.
    rabbitmq_shutdown_grace_seconds: float = Field(default=30.0, gt=0)
