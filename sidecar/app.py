"""Sensitivity-routing RAG sidecar for an in-app help panel.

Embeddings: local Ollama (bge-m3). Answers: Claude API, or a local Ollama model (Qwen) when the question,
its evidence or a tool result is classified as restricted - that data never leaves the machine.
Runs on 127.0.0.1 only; the host application proxies to it after its own session check and forwards the
user's site (permission filter key) and session cookie (for tool calls back to the host).
"""
import json
import logging
import os
import re
from pathlib import Path

import time
import anthropic
import httpx
import numpy as np
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

HERE = Path(__file__).parent
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
load_dotenv(HERE / ".env")  # ANTHROPIC_API_KEY (chmod 600); may also set RAG_PROFILE

# customer profile: corpus/index paths, models, sensitivity levels and rules, prompts (profiles/<name>.json)
PROFILE_NAME = os.environ.get("RAG_PROFILE", "demo")
PROFILE = json.loads((HERE / "profiles" / f"{PROFILE_NAME}.json").read_text(encoding="utf-8"))
CORPUS = HERE / PROFILE["corpus_dir"]
INDEX = HERE / PROFILE["index_dir"]
EMBED_MODEL = PROFILE["embed_model"]
CLAUDE_MODEL = PROFILE["claude_model"]
TOP_K = PROFILE["top_k"]
log = logging.getLogger("rag")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

SYSTEM = PROFILE["system"]
TOOL_HINT = PROFILE.get("tool_hint", "")  # appended to the system prompt when the host offers tools


# ---------- corpus, sensitivity metadata and index ----------
# Each corpus file may start with front matter:
#   ---
#   sensitivity: public | internal | restricted | secret
#   site: PLANT-A         (site whose users may read it; absent = every user)
#   index: exclude        (never embedded - the sensitive area stays out of the vector store)
#   ---
# Defaults: shipment records (.txt) = internal, other docs = public.
LEVELS = PROFILE["levels"]
LOCAL_ONLY_LEVEL = LEVELS[PROFILE["local_only_level"]]  # this level and above never goes to the external model
RESTRICTED_MIN_SCORE = PROFILE["restricted_min_score"]  # cosine; identifier hits add 1.0
LEVEL_LABEL = PROFILE["level_labels"]
# record files (.txt, one record per line): regex whose group 1 is the record id (chunk title),
# and an optional regex removed before embedding (boilerplate every record shares)
RECORD_TITLE = PROFILE.get("records", {}).get("title_pattern")
RECORD_STRIP = PROFILE.get("records", {}).get("embed_strip_pattern")
# exact identifiers in a question (document and record numbers) - vectors alone miss them
IDENTIFIER = PROFILE.get("identifier_pattern")
INDEX_VERSION = 2  # bump when chunk metadata changes so an old index is rebuilt
EXCLUDED = []  # files skipped by `index: exclude`, shown in /health


def front_matter(text):
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not m:
        return {}, text
    meta = dict(re.findall(r"(?m)^(\w+):\s*(\S+)\s*$", m.group(1)))
    return meta, text[m.end():]


def chunk_corpus():
    chunks = []
    EXCLUDED.clear()
    for path in sorted(CORPUS.iterdir()):
        meta, text = front_matter(path.read_text(encoding="utf-8"))
        if meta.get("index") == "exclude":
            EXCLUDED.append(path.name)
            continue
        level = meta.get("sensitivity", "internal" if path.suffix == ".txt" else "public")
        site = meta.get("site")
        start = len(chunks)
        if path.suffix == ".txt":  # one record per line
            for line in text.splitlines():
                if line.strip():
                    rec = re.search(RECORD_TITLE, line) if RECORD_TITLE else None
                    # records that differ only in a few fields embed better without the boilerplate they share
                    key = re.sub(RECORD_STRIP, "", line.strip()) if RECORD_STRIP else line.strip()
                    chunks.append({"source": path.name, "title": rec.group(1) if rec else path.stem,
                                   "text": line.strip(), "embed": key})
            for c in chunks[start:]:
                c.update(sensitivity=level, site=site)
            continue
        doc_title = text.splitlines()[0].lstrip("# ").strip()
        for sec in re.split(r"(?m)^(?=#{2,3} )", text):
            sec = sec.strip()
            if not sec or sec.startswith("# "):
                continue
            head = sec.splitlines()[0].lstrip("# ").strip()
            # long sections: split on paragraphs into ~1200 char pieces
            buf = ""
            for para in re.split(r"\n\s*\n", sec):
                if buf and len(buf) + len(para) > 1200:
                    chunks.append({"source": path.name, "title": f"{doc_title} > {head}", "text": buf.strip()})
                    buf = f"({head} 계속)\n"
                buf += para + "\n\n"
            if buf.strip():
                chunks.append({"source": path.name, "title": f"{doc_title} > {head}", "text": buf.strip()})
        for c in chunks[start:]:
            c.update(sensitivity=level, site=site)
    return chunks


def embed(texts):
    vecs = []
    with httpx.Client(timeout=300) as http:
        for i in range(0, len(texts), 16):
            r = http.post(f"{OLLAMA}/api/embed", json={"model": EMBED_MODEL, "input": texts[i:i + 16]})
            r.raise_for_status()
            vecs.extend(r.json()["embeddings"])
    arr = np.asarray(vecs, dtype=np.float32)
    return arr / np.linalg.norm(arr, axis=1, keepdims=True)


def build_index():
    chunks = chunk_corpus()
    vecs = embed([c.get("embed") or f"{c['title']}\n{c['text']}" for c in chunks])
    INDEX.mkdir(exist_ok=True)
    np.save(INDEX / "vectors.npy", vecs)
    (INDEX / "chunks.json").write_text(json.dumps(chunks, ensure_ascii=False), encoding="utf-8")
    (INDEX / "meta.json").write_text(json.dumps({"version": INDEX_VERSION, "excluded": EXCLUDED}, ensure_ascii=False), encoding="utf-8")
    log.info("indexed %d chunks, excluded files %s", len(chunks), EXCLUDED)
    return chunks, vecs


def load_index():
    meta_path = INDEX / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    if not (INDEX / "vectors.npy").exists() or meta.get("version") != INDEX_VERSION:
        return build_index()
    EXCLUDED[:] = meta.get("excluded", [])
    return json.loads((INDEX / "chunks.json").read_text(encoding="utf-8")), np.load(INDEX / "vectors.npy")


CHUNKS, VECS = load_index()


def can_read(chunk, site):
    """Permission metadata check. A chunk tied to a site is readable only by users of that site."""
    return not chunk.get("site") or chunk["site"] == site


def search(question, k=TOP_K, site=None):
    """Returns (hits, blocked). The permission filter runs before ranking, so chunks the user may not read
    never reach the context. `blocked` = chunks that would have ranked in the top k without the filter
    (titles only, for the audit log and the demo panel)."""
    q = embed([question])[0]
    scores = VECS @ q
    for ident in set(re.findall(IDENTIFIER, question)) if IDENTIFIER else ():
        for i, c in enumerate(CHUNKS):
            if ident in c["text"] or ident in c["title"]:  # title carries the document name, so every section of a report matches
                scores[i] += 1.0
    allowed = np.array([can_read(c, site) for c in CHUNKS])
    unfiltered = np.argsort(-scores)[:k]
    blocked = [{"title": CHUNKS[i]["title"], "site": CHUNKS[i].get("site"), "sensitivity": CHUNKS[i].get("sensitivity")}
               for i in unfiltered if not allowed[i]]
    # restricted chunks enter the context only on a strong match: a loosely similar sensitive document
    # should not be exposed (nor force the slow local route) for an unrelated question
    strong = np.array([LEVELS.get(c.get("sensitivity"), 0) < LOCAL_ONLY_LEVEL for c in CHUNKS]) | (scores >= RESTRICTED_MIN_SCORE)
    scores = np.where(allowed & strong, scores, -np.inf)
    order = [i for i in np.argsort(-scores)[:k] if np.isfinite(scores[i])]
    return [dict(CHUNKS[i], score=float(scores[i])) for i in order], blocked  # score > 1 = identifier hit


# question-side rules: deterministic and local, so the classification itself never leaves the machine
QUESTION_RULES = [tuple(r) for r in PROFILE["question_rules"]]


def classify(question, hits):
    """Effective sensitivity = max(question rules, chunks that will go into the context)."""
    reasons, level = [], "public"
    for lv, why, pattern in QUESTION_RULES:
        if re.search(pattern, question):
            reasons.append(f"질문: {why}")
            level = max(level, lv, key=LEVELS.get)
    for n, h in enumerate(hits, 1):
        lv = h.get("sensitivity", "public")
        if LEVELS[lv] >= LOCAL_ONLY_LEVEL:
            reasons.append(f"근거 [{n}] {LEVEL_LABEL[lv]} 등급")
        level = max(level, lv, key=LEVELS.get)
    return level, reasons


AUDIT = HERE / "audit" / "rag-audit.jsonl"


def audit(entry):
    """Append-only JSONL: who asked what, which evidence went to which model, what was filtered out."""
    AUDIT.parent.mkdir(exist_ok=True)
    entry = {"id": time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}",
             "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **entry}
    with AUDIT.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry["id"]


# ---------- Claude ----------

_client = None


def claude():
    global _client
    if _client is None:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            load_dotenv(HERE / ".env", override=True)  # the key may be added while the sidecar runs
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return None
        _client = anthropic.Anthropic()
    return _client


LOCAL_MODEL = os.environ.get("LOCAL_LLM_MODEL", "qwen2.5:7b")  # local answer model (Ollama), selectable per request


TOOL_CONTEXT_MAX = 6000  # chars of tool output handed to the CPU-bound local model


def answer_local(question, hits, model=None, tool_results=None):
    # results the external model was not allowed to see go first, as numbered evidence the small model will use
    docs = [(f"도구 조회({t.get('menu') or t['tool']}) 조건 " + ", ".join(f"{k}={v}" for k, v in (t.get("input") or {}).items()),
             json.dumps(t["out"].get("rows", t["out"]), ensure_ascii=False)[:TOOL_CONTEXT_MAX]) for t in tool_results or []]
    docs += [(h["title"], h["text"]) for h in hits]
    context = "\n\n".join(f"[{n}] ({title})\n{text}" for n, (title, text) in enumerate(docs, 1))
    try:
        r = httpx.post(f"{OLLAMA}/api/chat", timeout=900, json={
            "model": model or LOCAL_MODEL, "stream": False, "keep_alive": "60m",  # cold load on this CPU is 1-3 min; keep it warm through the demo
            "options": {"temperature": 0.2, "num_ctx": 8192},
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": f"<context>\n{context}\n</context>\n\n질문: {question}"}]})
        r.raise_for_status()
    except httpx.HTTPError as e:
        log.error("ollama chat failed: %s", e)
        return None, "local-error"
    d = r.json()
    log.info("local usage in=%s out=%s", d.get("prompt_eval_count"), d.get("eval_count"))
    return d["message"]["content"].strip(), "ok"


HOST_URL = os.environ.get("HOST_URL", "http://127.0.0.1:8000")
import tools_client  # tool list and permission checks live in the host (catalog/call); the sidecar only forwards the session


def classify_tool(out):
    """Tool results are live host data, so they get the same rules as the question.
    Default 'internal'; a hit on the personal/HR/health rules in any value makes it 'restricted'.
    Only values are checked (keys are fixed column labels)."""
    if out.get("error"):
        return "public", []
    values = []

    def walk(v):
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif v is not None:
            values.append(str(v))
    walk(out.get("rows", out))
    text = "\n".join(values)
    level, reasons = "internal", []
    for lv, why, pattern in QUESTION_RULES:
        if re.search(pattern, text):
            reasons.append(why)
            level = max(level, lv, key=LEVELS.get)
    return level, reasons


class SensitiveToolResult(Exception):
    """Raised inside the Claude tool loop when a result is restricted: the loop stops before the result is sent."""

    def __init__(self, results):
        super().__init__("restricted tool result")
        self.results = results


def run_tool(name, args, cookie):
    return tools_client.run(HOST_URL, name, args, cookie)


def answer(question, hits, cookie=None, trace=None):
    client = claude()
    if client is None:
        return None, "no-key"
    context = "\n\n".join(f"[{n}] ({h['title']})\n{h['text']}" for n, h in enumerate(hits, 1))
    msgs = [{"role": "user", "content": f"<context>\n{context}\n</context>\n\n질문: {question}"}]
    tools = tools_client.catalog(HOST_URL, cookie) if cookie else []
    prior = []  # tool results already sent (all below the local-only line)
    try:
        for _ in range(6):
            resp = client.beta.messages.create(
                model=CLAUDE_MODEL,
                max_tokens=4000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={"effort": "low"},
                system=SYSTEM + (TOOL_HINT if tools else ""),
                messages=msgs,
                **({"tools": tools} if tools else {}),
            )
            if resp.stop_reason != "tool_use":
                break
            msgs.append({"role": "assistant", "content": resp.content})
            results, fetched, sensitive = [], [], False
            for b in resp.content:
                if b.type == "tool_use":
                    out = run_tool(b.name, b.input, cookie)
                    level, why = classify_tool(out)
                    sensitive = sensitive or LEVELS[level] >= LOCAL_ONLY_LEVEL
                    fetched.append({"tool": b.name, "input": b.input, "menu": out.get("menu"), "out": out, "level": level, "reasons": why})
                    if trace is not None:
                        trace.append({"tool": b.name, "input": b.input, "rows": out.get("count"), "error": out.get("error"),
                                      "denied": out.get("denied", False), "menu": out.get("menu"),
                                      "level": level, "reasons": why, "sent_to_claude": False})
                    results.append({"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(out, ensure_ascii=False),
                                    **({"is_error": True} if out.get("error") else {})})
            if sensitive:  # none of this round's results go to Claude; earlier rounds were all below the line
                raise SensitiveToolResult(fetched + prior)
            if trace is not None:
                for t in trace[len(trace) - len(fetched):]:
                    t["sent_to_claude"] = True
            prior += fetched
            msgs.append({"role": "user", "content": results})
    except anthropic.AuthenticationError:
        return None, "auth-error"
    except anthropic.RateLimitError:
        return None, "rate-limited"
    except anthropic.APIStatusError as e:
        log.error("claude api %s: %s", e.status_code, e.message)
        return None, f"api-error-{e.status_code}"
    except anthropic.APIConnectionError:
        return None, "network-error"
    if resp.stop_reason == "refusal":
        return None, "refusal"
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    log.info("claude usage in=%s out=%s", resp.usage.input_tokens, resp.usage.output_tokens)
    return text, "ok"


app = FastAPI(title="Sensitivity-routing RAG sidecar")

# ---------- structured extraction (optional, profile "extract") ----------
# Turns one source document into a JSON draft (e.g. a test method into a specification table).
# The profile names the source files, how to find their id, the instruction, the prompt and the output columns.

EXTRACT = PROFILE.get("extract")


def extract_files():
    return sorted(CORPUS.glob(EXTRACT["glob"])) if EXTRACT else []


def parse_json(text):
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0)) if m else None


def extract_draft(source_id, llm):
    path = next((p for p in extract_files() if source_id in p.read_text(encoding="utf-8")), None)
    if path is None:
        return None, "no-source"
    doc = path.read_text(encoding="utf-8")
    user = f"<source>\n{doc}\n</source>\n\n{EXTRACT['instruction']}"
    if llm and llm != "claude":
        r = httpx.post(f"{OLLAMA}/api/chat", timeout=900, json={
            "model": LOCAL_MODEL if llm == "local" else llm, "stream": False, "format": "json",
            "options": {"temperature": 0.1, "num_ctx": 8192},
            "messages": [{"role": "system", "content": EXTRACT["system"]}, {"role": "user", "content": user}]})
        r.raise_for_status()
        raw = r.json()["message"]["content"]
    else:
        client = claude()
        if client is None:
            return None, "no-key"
        resp = client.beta.messages.create(
            model=CLAUDE_MODEL, max_tokens=4000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": "low"}, system=EXTRACT["system"], messages=[{"role": "user", "content": user}])
        raw = "".join(b.text for b in resp.content if b.type == "text")
    try:
        data = parse_json(raw)
    except json.JSONDecodeError:
        data = None
    return (data, "ok") if data else (None, "bad-json")


class Extract(BaseModel):
    source: str = Field(min_length=1, max_length=60)
    user: str | None = None
    llm: str | None = None


@app.post("/extract/sources")
def extract_sources():
    """Panel config for the extraction row: label, output columns and the selectable sources ([] = hide the row)."""
    if not EXTRACT:
        return {"sources": []}
    out = []
    for p in extract_files():
        text = p.read_text(encoding="utf-8")
        m = re.search(EXTRACT["id_pattern"], text)
        if m:
            out.append({"id": m.group(0), "title": text.splitlines()[0].lstrip("# ").strip()})
    return {"label": EXTRACT["label"], "button": EXTRACT["button"], "columns": EXTRACT["columns"], "sources": out}


@app.post("/extract")
def extract(body: Extract):
    t0 = time.time()
    try:
        data, status = extract_draft(body.source, body.llm)
    except httpx.HTTPError as e:
        log.error("extract llm failed: %s", e)
        data, status = None, "local-error"
    log.info("extract user=%s source=%s llm=%s status=%s", body.user, body.source, body.llm, status)
    audit({"kind": "extract", "user": body.user, "source": body.source, "llm": body.llm or "claude", "status": status,
           "seconds": round(time.time() - t0, 1)})
    return {"status": status, "llm": body.llm or "claude", "seconds": round(time.time() - t0, 1), "draft": data}


# ---------- API ----------



class Ask(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    user: str | None = None
    cookie: str | None = None  # forwarded session cookie for tool calls back to the host
    llm: str | None = None  # "claude" (default) | "local" (Ollama, LOCAL_LLM_MODEL) | an Ollama model name
    site: str | None = None  # user's site from the host session - permission filter key
    user_name: str | None = None  # for the audit log


@app.get("/health")
def health():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        load_dotenv(HERE / ".env", override=True)
    return {"profile": PROFILE_NAME, "chunks": len(CHUNKS), "embed_model": EMBED_MODEL, "claude_model": CLAUDE_MODEL,
            "key_present": bool(os.environ.get("ANTHROPIC_API_KEY")), "excluded_files": EXCLUDED,
            "levels": {lv: sum(1 for c in CHUNKS if c.get("sensitivity") == lv) for lv in LEVELS}}


LOCAL_K = PROFILE["local_k"]  # forced local answers get fewer chunks: a CPU-bound local model is slow with long contexts


@app.post("/ask")
def ask(body: Ask):
    try:
        hits, blocked = search(body.question, site=body.site)
    except httpx.HTTPError as e:
        log.error("ollama embed failed: %s", e)
        raise HTTPException(503, "임베딩 서버(Ollama)에 연결하지 못했습니다.")
    level, reasons = classify(body.question, hits)
    requested = body.llm or "claude"
    forced = LEVELS[level] >= LOCAL_ONLY_LEVEL and requested == "claude"
    stage = "question" if forced else None  # where the local-only decision was made: question/evidence or tool result
    t0 = time.time()
    trace = []
    if forced:  # sensitive: the question and its evidence stay on this machine
        hits = hits[:LOCAL_K]
        text, status = answer_local(body.question, hits)
        llm = "local"
    elif requested != "claude":
        text, status = answer_local(body.question, hits, None if requested == "local" else requested)
        llm = requested
    else:
        try:
            text, status = answer(body.question, hits, body.cookie, trace)
            llm = "claude"
            level = max([level] + [t.get("level", "public") for t in trace], key=LEVELS.get)
        except SensitiveToolResult as e:
            # Claude saw the question and chose the tool, but not the restricted result: the local model answers from here
            tool_reasons = [f"도구 결과 {t['tool']}: {r}" for t in e.results for r in t["reasons"]]
            reasons += tool_reasons
            level = max([level] + [t["level"] for t in e.results], key=LEVELS.get)
            forced, stage = True, "tool"
            hits = hits[:2]  # the 7B model loses the tool rows among four document chunks
            text, status = answer_local(body.question, hits, tool_results=e.results)
            llm = "local"
    took = round(time.time() - t0, 1)
    audit_id = audit({
        "kind": "ask", "user": body.user, "user_name": body.user_name, "site": body.site, "question": body.question,
        "level": level, "reasons": reasons, "requested_llm": requested, "llm": llm,
        "model": LOCAL_MODEL if llm == "local" else (CLAUDE_MODEL if llm == "claude" else llm), "forced_local": forced, "stage": stage,
        "sent": [{"n": n, "title": h["title"], "source": h["source"], "sensitivity": h.get("sensitivity"), "site": h.get("site")}
                 for n, h in enumerate(hits, 1)],
        "blocked": blocked, "tools": trace, "status": status, "seconds": took})
    log.info("ask user=%s site=%s level=%s llm=%s forced=%s blocked=%d status=%s audit=%s q=%r",
             body.user, body.site, level, llm, forced, len(blocked), status, audit_id, body.question[:80])
    messages = {
        "no-key": "Claude API 키가 아직 없어 검색 결과만 보여 줍니다.",
        "auth-error": "Claude API 키가 맞지 않습니다.",
        "refusal": "Claude 가 이 질문에 답하지 않았습니다.",
    }
    return {
        "status": status,
        "llm": llm,
        "seconds": took,
        "tools": trace,
        "route": {"level": level, "level_label": LEVEL_LABEL[level], "reasons": reasons, "requested": requested,
                  "llm": llm, "forced_local": forced, "stage": stage, "blocked": len(blocked), "site": body.site, "audit_id": audit_id},
        "answer": text or messages.get(status, f"답변 생성에 실패했습니다({status})."),
        "sources": [{"n": n, "title": h["title"], "source": h["source"], "score": round(h["score"], 3),
                     "sensitivity": h.get("sensitivity"), "snippet": h["text"][:300]} for n, h in enumerate(hits, 1)],
    }


@app.post("/audit/recent")
def audit_recent(limit: int = 20):
    """Latest audit entries (local only - the sidecar listens on 127.0.0.1 and the host does not relay this)."""
    if not AUDIT.exists():
        return []
    lines = AUDIT.read_text(encoding="utf-8").splitlines()[-max(1, min(limit, 200)):]
    return [json.loads(x) for x in lines]


@app.post("/reindex")
def reindex():
    global CHUNKS, VECS
    CHUNKS, VECS = build_index()
    return {"chunks": len(CHUNKS)}
