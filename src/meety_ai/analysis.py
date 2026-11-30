"""분석 앱을 조립하고 HTTP 요청과 RabbitMQ 작업 요청을 처리한다."""

import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx
import structlog
from dotenv import load_dotenv
from fastapi import FastAPI
from langchain_openai import ChatOpenAI

from meety_ai.app import create_app
from meety_ai.assistant.router import AssistantNotReadyError, assistant_router, handle_not_ready
from meety_ai.chat.router import chat_router
from meety_ai.diarization.router import diarization_router
from meety_ai.messaging import tasks
from meety_ai.messaging.consumer import run_consumers
from meety_ai.metric.chain import create_metric_chain
from meety_ai.metric.router import metric_router
from meety_ai.settings import AnalysisSettings
from meety_ai.speaker_embedding.router import speaker_embedding_router
from meety_ai.summary.chain import create_summary_chain
from meety_ai.summary.router import summary_router

logger = structlog.stdlib.get_logger(__name__)


def create_analysis_app() -> FastAPI:
    # LangSmith SDK는 환경 변수만 읽으므로 .env의 LANGSMITH_* 값을 환경 변수로 올린다.
    load_dotenv()
    settings = AnalysisSettings()
    app = create_app("analysis", settings)
    common_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        async with common_lifespan(app):
            app.state.chat_model = ChatOpenAI(
                model=settings.chat_model,
                api_key=settings.openrouter_api_key,
                base_url="https://openrouter.ai/api/v1",
                timeout=settings.chat_timeout_seconds,
                max_retries=3,
            )
            app.state.assistant_model = ChatOpenAI(
                model=settings.chat_model,
                api_key=settings.openrouter_api_key,
                base_url="https://openrouter.ai/api/v1",
                timeout=settings.assistant_timeout_seconds,
                max_retries=3,
            )
            async with httpx.AsyncClient(
                base_url=settings.backend_base_url,
                headers={"X-Internal-Api-Key": settings.internal_api_key.get_secret_value()}
                if settings.internal_api_key
                else {},
                timeout=10,
            ) as backend_client:
                app.state.backend_client = backend_client
                if settings.rabbitmq_url is None:
                    logger.warning("task_consumers_disabled")
                    yield
                    return
                async with run_consumers(
                    settings.rabbitmq_url.get_secret_value(),
                    [
                        (tasks.SUMMARY, settings.summary_prefetch),
                        (tasks.METRIC, settings.metric_prefetch),
                        (tasks.CHAT, settings.chat_prefetch),
                        (tasks.DIARIZATION, settings.diarization_prefetch),
                        (tasks.SPEAKER_EMBEDDING, settings.speaker_embedding_prefetch),
                    ],
                    app.state,
                    settings.rabbitmq_shutdown_grace_seconds,
                ):
                    yield

    app.router.lifespan_context = lifespan
    # Modal SDK는 .env 파일이 아니라 환경 변수에서 토큰을 읽으므로 설정 값을 넘겨준다.
    os.environ["MODAL_TOKEN_ID"] = settings.modal_token_id
    os.environ["MODAL_TOKEN_SECRET"] = settings.modal_token_secret.get_secret_value()
    model = ChatOpenAI(
        model=settings.summary_model,
        api_key=settings.openrouter_api_key,
        base_url="https://openrouter.ai/api/v1",
        timeout=settings.summary_timeout_seconds,
        max_retries=0,
    )
    app.state.summary_chain = create_summary_chain(model)
    app.state.metric_chain = create_metric_chain(model)
    app.add_exception_handler(AssistantNotReadyError, handle_not_ready)
    app.include_router(assistant_router)
    app.include_router(chat_router)
    app.include_router(summary_router)
    app.include_router(diarization_router)
    app.include_router(metric_router)
    app.include_router(speaker_embedding_router)
    return app
