# ADR-0016: 분석·회의 QnA 작업을 RabbitMQ로 받고 결과를 RabbitMQ로 반환한다

## Status

Proposed — 2026-11-30

BE와 메시지·오류 코드 명세를 확인하면 Accepted로 바꾼다. 요약·화자 분리·지표·회의 QnA·음성 임베딩 재생성의 전송 방식에 한해 [ADR-0003](0003-backend-ai-analysis-http-200.md)과 [ADR-0010](0010-backend-ai-chatbot-http-200.md)을 대체한다. 작업을 회의 분석 AI(analysis)에서 실행한다는 [ADR-0004](0004-ai-service-deployment-boundaries.md)·ADR-0010의 배포 경계는 유지한다. 전역 채팅 스트리밍은 이 ADR의 범위가 아니며 HTTP로 남는다.

---

## Context

ADR-0003과 ADR-0010은 Backend가 analysis의 HTTP API를 호출하고 작업이 끝날 때까지 기다려 최종 결과를 HTTP 200으로 받도록 결정했다. 두 ADR은 그 대가로 다음 비용을 감수했다.

- 작업이 끝날 때까지 Backend의 호출 스레드와 Backend–AI HTTP 연결을 점유한다.
- 처리 시간이 Backend·AI·프록시 타임아웃을 넘으면 같은 요청으로 결과를 전달할 수 없다. 화자 분리는 긴 회의에서 최대 3600초(`diarization_timeout_seconds`)까지 걸릴 수 있다.
- 재시도 여부를 HTTP 상태 코드로 판단하므로, 연결이 끊긴 경우와 작업이 실패한 경우를 구분하기 어렵다.

Backend는 AI 작업을 RabbitMQ로 발행하고 결과를 RabbitMQ로 받는 구조로 전환하기로 했다([#158](https://github.com/100-hours-a-week/KTB4-6th-AI/issues/158)). Exchange·Queue·Binding은 Backend가 Quorum Queue로 선언하며, 같은 Queue를 다른 인자로 다시 선언하면 `PRECONDITION_FAILED`가 발생한다. 작업 상태·재시도·최종 실패·크레딧 복구와 결과 저장은 계속 Backend가 소유한다.

이 ADR은 AI 쪽의 요청 수신·실행 한도·결과 발행·ACK 시점·실패와 중복 전달 처리를 결정한다.

---

## Decision Drivers

- **결과를 RabbitMQ에 넘긴 뒤에만 요청을 완료로 처리할 수 있는가?** AI가 중단되거나 결과 발행에 실패해도 요청이 사라지지 않아야 한다.
- **기존 AI 처리 로직을 그대로 재사용할 수 있는가?** 각 작업의 `run_*` 함수가 입력을 받아 결과를 반환하고 실패를 `TaskError`로 전달하므로, 전송 경로만 교체한다.
- **AI에 영구 상태를 추가하지 않는가?** ADR-0003·0010과 같이 AI는 job 저장소나 결과 보관소를 두지 않고, 상태와 재시도 판단은 Backend가 맡는다.
- **긴 작업이 다른 작업의 수신과 ACK에 영향을 주지 않는가?** 화자 분리의 긴 실행이나 채널 종료가 다른 큐의 미확인 요청을 함께 재전달시키지 않아야 한다.
- **추측성 복잡도를 늘리지 않는가?** 드문 장애에 대비한 보관·중복 방지 장치보다 재전달 후 재계산을 택할 수 있으면 단순한 쪽을 고른다.

---

## Considered Options

### 1. 동기 HTTP 200을 유지한다

ADR-0003·0010의 방식을 유지한다. 구현 변경은 없지만, Context에 적은 연결 점유·타임아웃·재시도 판단 문제가 남는다. Backend가 RabbitMQ 기반 작업 관리로 전환하므로 AI만 HTTP를 유지하면 Backend가 큐 소비와 HTTP 호출을 잇는 중계 worker를 따로 두어야 한다.

### 2. RabbitMQ 요청 큐를 구독하고 결과를 응답 Exchange로 발행한다

Backend가 `meety.ai.request` Direct Exchange에 작업을 발행하면, AI는 작업별 요청 큐를 수동 ACK로 구독한다. 실행 결과를 `meety.ai.response` Exchange로 발행하고, Publisher Confirm과 정상 라우팅을 확인한 뒤에만 원래 요청을 ACK한다.

**장점**

- AI가 중단되면 미확인 요청을 broker가 다시 전달하므로, AI에 별도 보관소 없이 요청 유실을 막는다.
- Backend가 결과를 기다리며 연결을 점유하지 않는다. 긴 화자 분리도 HTTP 타임아웃에 묶이지 않는다.
- 실행 실패를 `error.code`로 전달하므로 Backend가 전송 실패와 작업 실패를 구분해 재시도를 판단할 수 있다.
- `prefetch`로 AI 인스턴스가 받아 갈 작업량을 조절할 수 있다.

**단점**

- RabbitMQ 연결·채널·Consumer 수명과 재연결을 AI가 관리해야 한다.
- 결과 발행 확인 전에 AI가 중단되거나 ACK 타임아웃이 지나면 같은 작업을 다시 실행한다. LLM·GPU 비용이 중복될 수 있다.
- ACK 타임아웃을 작업별 최대 실행 시간에 맞춰 Cloud와 협의해야 한다.

### 3. HTTP 202로 접수하고 callback 또는 polling으로 결과를 전달한다

ADR-0003·0010에서 검토한 대안이다. AI가 job 상태와 결과 보존, 결과 전달 재시도를 소유해야 하므로 AI에 영구 상태를 두지 않는다는 기준에 맞지 않는다. Backend가 이미 RabbitMQ를 도입하므로 같은 신뢰성을 위해 별도 경로를 만들 이유가 없다.

---

## Decision

**요약·화자 분리·지표·회의 QnA·음성 임베딩 재생성은 작업별 RabbitMQ 요청 큐에서 받아 실행하고, 성공·실패 결과를 공통 응답 Exchange로 발행한다. 결과의 Publisher Confirm과 정상 라우팅을 확인한 뒤에만 원래 요청을 ACK한다.**

### 큐와 실행 위치

| 작업 | 요청 큐 | `requestType` |
| --- | --- | --- |
| 요약 | `meety.ai.summary.request` | `SUMMARY` |
| 화자 분리 | `meety.ai.diarization.request` | `DIARIZATION` |
| 지표 생성 | `meety.ai.metric.request` | `METRIC` |
| 회의 QnA | `meety.ai.chat.request` | `CHAT` |
| 음성 임베딩 재생성 | `meety.ai.speaker-embedding.request` | `SPEAKER_EMBEDDING` |

- 결과는 `meety.ai.response` Direct Exchange에 Routing Key `event`로 발행한다. 목적 큐는 `meety.ai.response.events`다.
- AI는 Exchange·Queue·Binding을 선언하지 않고 구독과 발행만 한다.
- Consumer는 analysis 앱의 lifespan에서 시작한다. 챗봇 모델·Backend 조회 클라이언트·요약·지표 chain 등 기존 앱 자원을 그대로 쓰고, live에는 Consumer를 두지 않는다.
- 큐마다 채널을 따로 연다. 한 큐의 ACK 타임아웃으로 채널이 닫혀도 다른 큐의 미확인 요청은 재전달되지 않는다.
- 큐별 동시 실행 수는 그 큐의 `prefetch`로 제한한다. Consumer는 미확인 메시지 수만큼 동시에 처리하므로 큐별 세마포어를 따로 두지 않는다. GPU를 쓰는 작업은 화자 분리뿐이므로, 여러 Consumer가 공유하는 실행 한도는 지금 두지 않는다.

### 메시지 형식

메시지는 camelCase JSON이다. 공통 필드는 `schemaVersion`(현재 1), `aiRequestId`, `processingToken`, `requestType`이며, 요청의 작업별 입력은 `input`에 담는다. `input`은 기존 HTTP 요청 본문과 같은 스키마로 검증한다.

- 결과에는 요청의 `aiRequestId`·`processingToken`·`requestType`을 그대로 담는다. AI는 `processingToken`을 만들거나 바꾸지 않는다.
- 성공하면 `eventType: "SUCCEEDED"`와 `result`를, 실패하면 `eventType: "FAILED"`와 `error.code`를 보낸다. `STARTED`는 보내지 않는다.
- 요약 `result`는 기존 Markdown 응답을 `{"content": ...}`로 감싼다. 회의 QnA `result`는 `answer`·`citations`만 담는다. 나머지 작업은 기존 HTTP 응답 본문과 같다.
- 음성 임베딩의 `input.targetModelVersion`은 선택 필드다. 값이 있고 실제로 사용한 모델 버전과 다르면 `model_version_mismatch`로 실패를 보낸다. 배포된 모델은 하나이므로 이 값으로 모델을 고르지는 않는다. 여러 모델을 함께 운영하게 되면 이 값으로 호출할 모델을 선택하며, 메시지 형식은 바뀌지 않는다.

### 처리 순서와 ACK

```text
요청 수신 (수동 ACK)
→ 공통 필드 검증 ─ 실패: ACK 후 Sentry 기록
→ input 검증 ─ 실패: FAILED / invalid_request 발행
→ AI 작업 실행
   ├ 성공: SUCCEEDED 발행
   ├ TaskError: FAILED / 해당 code 발행
   └ 예상하지 못한 예외: FAILED / internal_error 발행
→ persistent(delivery_mode=2)·mandatory로 발행, Publisher Confirm·라우팅 확인
→ 원래 요청 ACK
```

- 수신하거나 실행을 시작할 때 ACK하지 않는다.
- `basic.return`으로 돌아온 결과는 Confirm ACK가 와도 발행 실패로 본다.
- 예상하지 못한 예외도 `FAILED`로 보낸다. 미확인 상태로 두면 채널이 닫힐 때마다 같은 요청이 재전달되기 때문이다.
- 공통 필드를 읽을 수 없는 요청은 결과를 돌려보낼 `aiRequestId`가 없으므로 ACK하고 Sentry에 기록한다. 요청용 DLX·DLQ가 생기면 `nack(requeue=false)`로 바꾼다.
- AI는 `nack(requeue=true)`나 자체 재시도 예약을 하지 않는다. `FAILED`는 이번 실행의 실패 알림이며, 재시도와 최종 실패 판단은 Backend가 한다.
- 검증 오류와 로그에는 입력 원문을 남기지 않는다. presigned URL이 포함될 수 있기 때문이다.

### 오류 코드

기존 HTTP 상태의 재시도 기준(`429`·`5xx`는 재시도, 그 외 `4xx`는 최종 실패)을 `error.code`로 옮긴다. 아래 분류는 Backend와 확인한다.

| 분류 | 코드 |
| --- | --- |
| 재시도 가능 | `timeout`, `provider_failed`, `call_failed`, `download_failed`, `inference_failed`, `invalid_response`, `unknown`, `retrieval_failed`, `generation_failed`, `execution_limit_exceeded`, `model_version_mismatch`, `internal_error` |
| 최종 실패 | `invalid_request`, `decode_failed`, `invalid_audio`, `forbidden` |

`internal_error`·`model_version_mismatch`는 새로 추가하는 코드다.

### 장애와 중복 전달

- **결과 발행 실패:** 결과를 디스크나 별도 저장소에 보관하지 않는다. 메모리에서 짧게 재발행을 시도하고, 끝내 확인하지 못하면 원래 요청을 ACK하지 않는다. 채널이 닫히거나 ACK 타임아웃이 지나면 broker가 요청을 재전달하고 AI가 다시 실행한다.
- **같은 `aiRequestId`·`processingToken`의 재전달:** AI는 실행 중복을 막지 않는다. 결과 반영의 중복은 Backend가 막는다. AI는 재전달 여부(`redelivered`)를 로그에 남긴다.
- **종료:** 종료 신호를 받으면 구독을 취소하고, 실행 중인 작업을 정해진 유예 시간까지 기다린 뒤 연결을 닫는다. 끝내지 못한 요청은 미확인 상태로 남아 재전달된다.
- **ACK 타임아웃:** `수신 후 내부 대기 + AI 실행 + 결과 발행·확인 + 여유`를 기준으로 Cloud가 큐별 Policy로 정한다. RabbitMQ 기본값은 30분이다. 화자 분리 제한 시간 3600초는 이 값보다 길기 때문에, 화자 분리 큐의 Policy를 적용하기 전에는 긴 회의가 타임아웃·재전달을 반복할 수 있다. 운영 전환 전에 화자 분리 큐의 Policy를 먼저 확정한다.

### 전환

기존 HTTP 엔드포인트는 Backend가 RabbitMQ 경로로 전환할 때까지 함께 유지하고, 전환이 끝나면 제거한다.

---

## Consequences

### Positive

- AI가 중단·재시작돼도 결과를 넘기지 못한 요청은 broker가 다시 전달한다.
- Backend가 AI 작업 동안 스레드와 HTTP 연결을 점유하지 않으며, 긴 화자 분리가 HTTP 타임아웃에 묶이지 않는다.
- Backend가 `error.code`로 재시도와 최종 실패를 판단할 수 있다.
- 기존 `run_*` 함수와 요청·응답 스키마를 그대로 쓰므로 AI 처리 로직은 바뀌지 않는다.
- AI에 job 저장소나 결과 보관소가 필요 없다.

### Negative

- AI가 RabbitMQ 연결·채널·Consumer의 수명과 재연결을 관리해야 한다.
- 결과 발행 실패·AI 중단·ACK 타임아웃 시 같은 작업을 다시 실행해 LLM·GPU 비용이 중복될 수 있다. 타임아웃으로 재전달돼도 이미 실행 중인 연산은 멈추지 않는다.
- 작업별 최대 실행 시간과 ACK 타임아웃을 Cloud Policy와 계속 맞춰야 한다.
- 전환 기간에는 HTTP와 RabbitMQ 두 경로를 함께 유지한다.
- Consumer가 analysis 프로세스에서 실행되므로 전역 채팅 HTTP와 CPU·메모리·외부 공급자 자원을 공유한다.

---

## Reconsideration Conditions

- 재전달에 따른 중복 실행이 LLM·GPU 비용이나 처리 지연에 의미 있는 영향을 주면, `aiRequestId`·`processingToken` 기준의 실행 중복 방지나 결과 재사용을 검토한다.
- 결과 발행 실패가 반복돼 재계산 비용이 커지면 결과 보관·재발행 방식을 검토한다.
- 처리할 수 없는 요청이 반복 수신되면 요청용 DLX·DLQ와 `nack(requeue=false)`를 적용한다.
- 여러 Consumer가 같은 GPU·외부 공급자 한도를 공유하게 되면 서버 전체 실행 한도를 추가한다.
- Consumer의 자원 사용이 전역 채팅 응답에 영향을 주면 Consumer를 별도 worker 프로세스로 분리한다.
