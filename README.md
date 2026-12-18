# rag-sensitivity-router

**한국어** | [English](README.en.md)

업무 시스템 화면에 붙이는 **AI 도움말 패널** 프로토타입입니다.
질문과 근거 자료, 도구 조회 결과의 **민감 등급을 판정해 답변 모델을 고릅니다.**
일반 질문은 Claude API가 답하고, 인사·개인 식별·건강 정보가 섞이면 외부로 보내지 않고 로컬 LLM(Ollama Qwen)이 답합니다.

> A sensitivity-routing RAG sidecar for an in-app help panel: permission-filtered retrieval, tool calls that run with the
> user's own session, and automatic fallback to a local model whenever the question, evidence or a tool result is restricted.

도메인 규칙(문서, 등급, 질문 규칙, 식별자, 프롬프트, 도구)은 모두 프로필과 호스트 쪽 설정이라 다른 시스템에 그대로 옮길 수 있습니다.
데모는 품질보증(QA) 출하 점검을 예시 도메인으로 쓰며, 모든 문서와 데이터는 **가상 데이터**입니다.

![panel](docs/panel.jpg)

## 무엇을 보여 주나

| 시나리오 | 동작 |
|---|---|
| SOP 질문 ("결재 없이 출하 종료할 수 있어?") | 벡터 검색 → Claude 가 근거 번호를 달아 답변 |
| 집계 질문 ("10월 부적합 몇 건?") | Claude 가 **호스트의 조회 API를 도구로 호출**. 건수는 top-k 추정이 아니라 도구 결과의 `count`·`summary` |
| 메뉴 권한 없는 사용자 | 도구 호출이 호스트에서 403 → "권한이 없어 조회할 수 없습니다"만 답하고 문서로 우회하지 않음 |
| 다른 사업장 문서 | **검색 전에** 권한 메타데이터로 걸러 컨텍스트에 아예 들어가지 않음 (걸러진 후보 수는 감사 로그에) |
| 인사·징계 정보가 담긴 일탈 보고서 | 질문 규칙·근거 등급이 `restricted` → Claude 를 골랐어도 **로컬 Qwen 으로 강제** |
| 도구 결과에 개인 식별 정보 | Claude 도구 루프를 **결과 전송 직전에 중단**하고 로컬 모델이 그 결과로 답변 |
| 색인 제외 문서 (`index: exclude`) | 임베딩 자체를 하지 않아 어떤 질문으로도 검색되지 않음 |
| 문서 → 구조화 초안 (선택) | 원문 문서에서 항목을 JSON 으로 뽑아 표로. 데모는 시험법 → 규격서 |

모든 질문은 `sidecar/audit/rag-audit.jsonl` 에 남습니다. 누가 무엇을 물었는지, 어떤 근거가 어느 모델로 갔는지, 무엇이 걸러졌는지가 기록됩니다.

## 구조

```mermaid
flowchart LR
  subgraph Browser
    P[AI 도움말 패널<br/>ragPanel.js]
  end
  subgraph Host["호스트 (가상 업무 시스템, host/app.py)"]
    S[세션·메뉴 권한·사업장]
    G[도구 관문<br/>/api/rag/tool/catalog · call]
  end
  subgraph Sidecar["사이드카 (127.0.0.1, sidecar/app.py)"]
    R[검색<br/>사업장 필터 → 유사도 + 식별자 가중]
    C{민감 등급 판정<br/>질문 규칙 · 근거 등급 · 도구 결과}
    A[(감사 로그 JSONL)]
  end
  O[(Ollama<br/>bge-m3 임베딩 · Qwen 답변)]
  CL[Claude API]

  P -->|질문| S -->|질문 + site + 세션 쿠키| R --> C
  C -->|공개·내부| CL
  C -->|제한 이상| O
  CL -->|tool_use| G
  G -->|사용자 권한으로 조회한 결과| C
  R -. 임베딩 .-> O
  C --> A
```

- **사이드카는 호스트 밖에 둡니다.** 호스트 앱(Java/Spring 등)은 세션 확인과 중계만 하고, 검색·라우팅·감사는 Python 사이드카가 맡습니다. 고객사가 달라지면 `profiles/<이름>.json`(코퍼스 경로, 등급, 질문 규칙, 프롬프트)만 바꿉니다.
- **도구는 사이드카에 정의하지 않습니다.** 호스트가 도구 목록을 내려 주고, 호출마다 그 화면의 메뉴 권한과 사업장을 다시 검사합니다. 사이드카는 사용자 세션 쿠키만 전달하므로, AI 는 그 사용자가 화면에서 볼 수 있는 것 이상을 볼 수 없습니다.
- **등급 판정은 결정적이고 로컬에서만 합니다.** 정규식 질문 규칙과 문서 앞머리 메타데이터를 쓰기 때문에, 판정하려고 데이터를 외부로 보내는 일이 없습니다.

## 실행

필요한 것: Python 3.11+, [Ollama](https://ollama.com) (`bge-m3`, `qwen2.5:7b`), 선택으로 Anthropic API 키.

```bash
ollama pull bge-m3 && ollama pull qwen2.5:7b
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example sidecar/.env && chmod 600 sidecar/.env   # ANTHROPIC_API_KEY 입력 (없으면 로컬 모델만)
.venv/bin/python sidecar/make_corpus.py                   # 가상 출하 기록 생성 (이미 들어 있음)

# 터미널 1 — 사이드카 (첫 기동 때 색인 생성, CPU 에서 수 분)
cd sidecar && ../.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8765 --http h11
# 터미널 2 — 가상 호스트
cd host && ../.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000
```

<http://127.0.0.1:8000> 을 열고 오른쪽 위에서 사용자를 바꿔 가며 오른쪽 아래 **AI 도움말**의 예시 질문을 눌러 보세요.

| 사용자 | 사업장 | 출하 점검 메뉴 | 보이는 것 |
|---|---|---|---|
| 김가람 (QA 관리자) | PLANT-A | 있음 | A 공장 기록·문서, 도구 조회 |
| 이나래 (QC 분석자) | PLANT-A | **없음** | 문서는 검색되지만 도구 조회는 거절 |
| 한도윤 (QA 담당) | PLANT-B | 있음 | B 공장 기록·문서만 |

## 파일

```
sidecar/
  app.py            검색·등급 판정·모델 라우팅·Claude 도구 루프·감사 (FastAPI)
  tools_client.py   호스트 도구 관문 호출 (세션 쿠키 전달만)
  make_corpus.py    가상 출하 기록 생성 (seed 고정)
  profiles/demo.json  도메인 설정 (등급·질문 규칙·레코드·식별자·프롬프트·추출)
  corpus/           가상 SOP·일탈 보고서·시험법·출하 기록 (앞머리 sensitivity / site / index)
host/
  app.py            가상 업무 시스템: 세션, 출하 점검 목록, 도움말 중계, 도구 관문
  static/           데모 화면(window.RAG_PANEL 로 패널 설정), ragPanel.js/css
```

## 다른 도메인에 적용하기

사이드카 코드는 고치지 않습니다. 아래 세 곳만 바꿉니다.

1. **프로필** `sidecar/profiles/<이름>.json` 을 만들고 `RAG_PROFILE=<이름>` 으로 고릅니다.

   | 키 | 뜻 |
   |---|---|
   | `corpus_dir`, `index_dir` | 문서 폴더와 색인 폴더 |
   | `levels`, `level_labels`, `local_only_level` | 민감 등급 체계와, 이 등급부터 로컬 모델로 보내는 기준 |
   | `question_rules` | `[등급, 사유, 정규식]` — 질문과 도구 결과 값에 같이 적용 |
   | `records` | `.txt` 레코드 파일(한 줄 한 건)의 제목 정규식, 임베딩 전 지울 상용구 정규식 |
   | `identifier_pattern` | 질문 속 문서·레코드 번호. 일치하는 청크에 가중치 |
   | `system`, `tool_hint` | 답변 프롬프트, 도구가 있을 때 덧붙일 지시 |
   | `extract` (선택) | 구조화 추출: 대상 파일 glob, id 정규식, 지시, 출력 열 |

2. **문서** 앞머리에 `sensitivity`(등급), `site`(볼 수 있는 조직 단위), `index: exclude`(색인 제외)를 씁니다.
3. **호스트**에서 세 가지를 구현합니다. ① 세션을 확인하고 `/ask` 로 중계하면서 사용자의 `site` 와 세션 쿠키를 넘긴다. ② `/api/rag/tool/catalog` 와 `/api/rag/tool/call` 에서 기존 화면 조회를 도구로 내보내고, 호출마다 메뉴 권한을 검사한다. ③ 페이지에서 `window.RAG_PANEL`(제목·안내·예시 질문)을 정하고 `ragPanel.js` 를 읽는다. `host/app.py` 가 FastAPI 로 쓴 참고 구현이고, Spring 같은 다른 웹 프레임워크에서도 같은 엔드포인트 세 개만 만들면 됩니다.

## 설계 메모

- **식별자 가중**: `DEMO-Q2607-058`, `LOT…`, `DV-…` 같은 번호는 벡터만으로는 잘 못 찾습니다. 질문에 든 식별자가 일치하는 청크에 +1을 더합니다.
- **제한 청크는 강하게 일치할 때만**: 어렴풋이 비슷한 민감 문서가 엉뚱한 질문의 컨텍스트에 끼어 로컬로 강제되지 않도록, 유사도 0.75 이상(또는 식별자 일치)일 때만 넣습니다.
- **출하 기록은 '적합이 아닌 항목'만 임베딩**합니다. 기록마다 6개 항목 중 대부분이 "적합"이라 그대로 임베딩하면 벡터가 거의 같아집니다.
- **Claude 호출**은 `server-side-fallback` 베타와 `effort: low` 를 씁니다. 답은 화면에 일반 텍스트로 보이므로 마크다운을 쓰지 않게 지시합니다.
- **알려진 한계**: 로컬 7B 모델은 CPU 에서 질문 하나에 1~2분이 걸리고(첫 적재는 더 길게) 긴 컨텍스트에 약합니다. 등급 규칙은 정규식이라 실제 운영에는 NER·분류 모델을 함께 써야 합니다. 감사 로그는 append-only 파일일 뿐 위변조 방지가 없습니다.

## License

MIT
