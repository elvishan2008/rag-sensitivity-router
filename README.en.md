# rag-sensitivity-router

[한국어](README.md) | **English**

A prototype **AI help panel** that sits next to the screens of a business application.
It **classifies the sensitivity of the question, the retrieved evidence and every tool result, and picks the answering model accordingly.**
Ordinary questions are answered by the Claude API; as soon as HR, personally identifiable or health information is involved,
nothing is sent out and a local LLM (Ollama Qwen) answers instead.

All domain rules (documents, sensitivity levels, question rules, identifiers, prompts, tools) live in a profile and in the host's
settings, so the sidecar moves to another system unchanged.
The demo uses quality-assurance (QA) shipment checks as its example domain. Every document and record is **synthetic**.
The demo UI and data are in Korean.

![panel](docs/panel.jpg)

## What it demonstrates

| Scenario | Behaviour |
|---|---|
| SOP question ("Can I close a shipment without approval?") | Vector search → Claude answers with numbered citations |
| Counting question ("How many failed in October?") | Claude **calls the host's existing query API as a tool**. Counts come from the tool's `count`/`summary`, not a top-k guess |
| User without the menu permission | The host rejects the tool call with 403 → the answer only says the data cannot be viewed, with no detour through documents |
| Another site's document | Filtered by permission metadata **before search**, so it never reaches the context (the number filtered goes to the audit log) |
| Deviation report containing disciplinary details | Question rules / evidence level say `restricted` → **forced to local Qwen** even when Claude was selected |
| Tool result containing personal data | The Claude tool loop **stops right before the result would be sent**; the local model answers from that result |
| Excluded document (`index: exclude`) | Never embedded, so no question can retrieve it |
| Document → structured draft (optional) | Extracts items from a source document as JSON and shows a table. The demo turns a test method into a specification |

Every question is appended to `sidecar/audit/rag-audit.jsonl`: who asked what, which evidence went to which model, and what was filtered out.

## Architecture

```mermaid
flowchart LR
  subgraph Browser
    P[AI help panel<br/>ragPanel.js]
  end
  subgraph Host["Host (mock business app, host/app.py)"]
    S[Session · menu permissions · site]
    G[Tool gateway<br/>/api/rag/tool/catalog · call]
  end
  subgraph Sidecar["Sidecar (127.0.0.1, sidecar/app.py)"]
    R[Retrieval<br/>site filter → similarity + identifier boost]
    C{Sensitivity<br/>question rules · evidence level · tool results}
    A[(Audit log JSONL)]
  end
  O[(Ollama<br/>bge-m3 embeddings · Qwen answers)]
  CL[Claude API]

  P -->|question| S -->|question + site + session cookie| R --> C
  C -->|public · internal| CL
  C -->|restricted and above| O
  CL -->|tool_use| G
  G -->|results under the user's permissions| C
  R -. embeddings .-> O
  C --> A
```

- **The sidecar lives outside the host.** The host application (Java/Spring or anything else) only checks the session and relays; retrieval, routing and auditing are in the Python sidecar. A different deployment only needs a different `profiles/<name>.json` (corpus paths, levels, question rules, prompts).
- **Tools are not defined in the sidecar.** The host publishes the tool list and re-checks the owning screen's menu permission and the user's site on every call. The sidecar only forwards the user's session cookie, so the AI can never see more than that user could see on screen.
- **Classification is deterministic and local.** It uses regex question rules and document front matter, so no data leaves the machine just to be classified.

## Running it

Requirements: Python 3.11+, [Ollama](https://ollama.com) (`bge-m3`, `qwen2.5:7b`), optionally an Anthropic API key.

```bash
ollama pull bge-m3 && ollama pull qwen2.5:7b
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example sidecar/.env && chmod 600 sidecar/.env   # set ANTHROPIC_API_KEY (without it, local model only)
.venv/bin/python sidecar/make_corpus.py                   # synthetic shipment records (already committed)

# terminal 1 — sidecar (builds the index on first start; a few minutes on CPU)
cd sidecar && ../.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8765 --http h11
# terminal 2 — mock host
cd host && ../.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>, switch users at the top right, and try the example questions in **AI 도움말** (AI help) at the bottom right.

| User | Site | Shipment-check menu | Sees |
|---|---|---|---|
| 김가람 (QA manager) | PLANT-A | yes | Plant A records and documents, tool queries |
| 이나래 (QC analyst) | PLANT-A | **no** | Documents are searchable, tool queries are rejected |
| 한도윤 (QA) | PLANT-B | yes | Plant B records and documents only |

## Files

```
sidecar/
  app.py              retrieval · classification · model routing · Claude tool loop · audit (FastAPI)
  tools_client.py     calls the host's tool gateway (forwards the session cookie only)
  make_corpus.py      synthetic shipment records (fixed seed)
  profiles/demo.json  domain settings (levels · question rules · records · identifiers · prompts · extraction)
  corpus/             synthetic SOP · deviation reports · test methods · shipment records (front matter sensitivity / site / index)
host/
  app.py              mock business app: sessions, shipment-check list, help relay, tool gateway
  static/             demo page (panel settings in window.RAG_PANEL), ragPanel.js/css
```

## Adapting it to another domain

The sidecar code stays as it is. Change three things:

1. **Profile** — create `sidecar/profiles/<name>.json` and select it with `RAG_PROFILE=<name>`.

   | Key | Meaning |
   |---|---|
   | `corpus_dir`, `index_dir` | Document folder and index folder |
   | `levels`, `level_labels`, `local_only_level` | Sensitivity scale, and the level from which answers stay on the local model |
   | `question_rules` | `[level, reason, regex]` — applied to the question and to tool-result values |
   | `records` | For `.txt` record files (one record per line): title regex, and boilerplate regex removed before embedding |
   | `identifier_pattern` | Document/record numbers in a question; matching chunks get a boost |
   | `system`, `tool_hint` | Answer prompt, and the instruction appended when tools are available |
   | `extract` (optional) | Structured extraction: source file glob, id regex, instruction, output columns |

2. **Documents** — put `sensitivity` (level), `site` (the organisational unit allowed to read it) and `index: exclude` in the front matter.
3. **Host** — implement three things: (1) check the session and relay to `/ask`, passing the user's `site` and session cookie; (2) expose existing screen queries as tools at `/api/rag/tool/catalog` and `/api/rag/tool/call`, checking the menu permission on every call; (3) set `window.RAG_PANEL` (title, hint, example questions) on the page and load `ragPanel.js`. `host/app.py` is a FastAPI reference implementation; in Spring or any other web framework the same three endpoints are enough.

## Design notes

- **Identifier boost**: numbers such as `DEMO-Q2607-058`, `LOT…` or `DV-…` are poorly served by vectors alone. Chunks containing an identifier from the question get +1.
- **Restricted chunks only on a strong match**: a loosely similar sensitive document should not slip into an unrelated question's context (and force the slow local route), so restricted chunks need similarity ≥ 0.75 or an identifier match.
- **Shipment records embed only their non-passing items.** Most of the six check items in each record are "pass", so embedding whole records yields nearly identical vectors.
- **Claude calls** use the `server-side-fallback` beta and `effort: low`. Answers are shown as plain text, so the prompt forbids Markdown.
- **Known limitations**: the local 7B model takes 1–2 minutes per question on CPU (longer on first load) and struggles with long contexts. Classification is regex-based; production use would add NER or a classifier. The audit log is an append-only file with no tamper protection.

## License

MIT
