"""Mock host application for the RAG sidecar demo.

Stands in for the real web application the help panel is embedded in, so the repository runs on its own.
The example domain is QA shipment checks; any system with sessions, menu permissions and sites fits the same shape:
  - a session per demo user (no passwords: pick a user on the page), each with a site and menu permissions
  - a "shipment check" screen whose rows are scoped to the user's site
  - /api/rag/*: proxies the help panel to the sidecar after the session check, forwarding site + session cookie
  - /api/rag/tool/{catalog,call}: the tool gateway the sidecar calls back with the *user's* cookie.
    Every call re-checks the session, the owning menu's permission and the site, exactly like the screen does.

All data is synthetic (sidecar/make_corpus.py writes data/shipments.json).
"""
import json
import os
import secrets
from collections import Counter
from pathlib import Path

import httpx
from fastapi import Body, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

HERE = Path(__file__).parent
SIDECAR = os.environ.get("SIDECAR_URL", "http://127.0.0.1:8765")
SHIPMENTS = json.loads((HERE / "data" / "shipments.json").read_text(encoding="utf-8"))

MENUS = {"shipment": "출하 점검"}
USERS = {
    "qa.kim": {"name": "김가람", "role": "QA 관리자", "site": "PLANT-A", "menus": ["shipment"]},
    "qc.lee": {"name": "이나래", "role": "QC 분석자 (출하 점검 메뉴 권한 없음)", "site": "PLANT-A", "menus": []},
    "qa.han": {"name": "한도윤", "role": "QA 담당", "site": "PLANT-B", "menus": ["shipment"]},
}
SESSIONS: dict[str, str] = {}  # session id -> user id (in memory; restart = everyone logs in again)

app = FastAPI(title="Mock host application")
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


def current_user(request: Request):
    uid = SESSIONS.get(request.cookies.get("SESSION", ""))
    if not uid:
        raise HTTPException(401, "로그인이 필요합니다.")
    return uid, USERS[uid]


@app.get("/")
def index():
    return FileResponse(HERE / "static" / "index.html")


@app.get("/api/users")
def users():
    return [{"id": k, **v} for k, v in USERS.items()]


@app.post("/api/login")
def login(response: Response, user: str = Body(embed=True)):
    if user not in USERS:
        raise HTTPException(400, "없는 사용자입니다.")
    sid = secrets.token_urlsafe(24)
    SESSIONS[sid] = user
    response.set_cookie("SESSION", sid, httponly=True, samesite="lax")
    return {"id": user, **USERS[user]}


@app.get("/api/me")
def me(request: Request):
    uid, u = current_user(request)
    return {"id": uid, **u, "menus": {m: MENUS[m] for m in u["menus"]}}


def visible(user):
    return [r for r in SHIPMENTS if r["site"] == user["site"]]


@app.post("/api/shipments")
def shipments(request: Request):
    """The screen's own list query: menu permission + site, like every other screen."""
    _, u = current_user(request)
    if "shipment" not in u["menus"]:
        raise HTTPException(403, "출하 점검 메뉴 권한이 없습니다.")
    return [{k: r[k] for k in ("request_no", "product", "lot", "date", "verdict", "status")} for r in visible(u)]


# ---------- help panel proxy ----------

def relay(path, payload, timeout):
    try:
        r = httpx.post(f"{SIDECAR}{path}", json=payload, timeout=timeout)
    except httpx.HTTPError:
        return JSONResponse({"status": "sidecar-down", "answer": "도움말 서버(사이드카)에 연결하지 못했습니다."}, 502)
    return JSONResponse(r.json(), r.status_code)


@app.post("/api/rag/ask")
def rag_ask(request: Request, body: dict = Body(...)):
    uid, u = current_user(request)
    return relay("/ask", {"question": str(body.get("question", ""))[:1000], "llm": body.get("llm"),
                          "user": uid, "user_name": u["name"], "site": u["site"],
                          "cookie": f"SESSION={request.cookies['SESSION']}"}, 300)


@app.post("/api/rag/extract/sources")
def rag_extract_sources(request: Request):
    current_user(request)
    return relay("/extract/sources", {}, 10)


@app.post("/api/rag/extract")
def rag_extract(request: Request, body: dict = Body(...)):
    uid, _ = current_user(request)
    return relay("/extract", {"source": body.get("source"), "llm": body.get("llm"), "user": uid}, 300)


# ---------- tool gateway (called back by the sidecar with the user's cookie) ----------

def prop(desc, **extra):
    return {"type": "string", "description": desc, **extra}


TOOLS = {
    "search_shipment_checks": {
        "menu": "shipment",
        "description": "출하 점검 목록을 조건으로 조회한다. 건수(count)와 출하 판정별·상태별 집계(summary)를 함께 돌려준다. "
                       "의뢰 번호 형식은 DEMO-Q2607-013.",
        "input_schema": {"type": "object", "properties": {
            "date_from": prop("의뢰 일자 시작, YYYY-MM-DD"),
            "date_to": prop("의뢰 일자 끝, YYYY-MM-DD"),
            "request_no": prop("의뢰 번호 일부"),
            "product": prop("품목 명 일부"),
            "verdict": prop("출하 판정", enum=["적합", "부적합", "보류"]),
        }, "required": []},
    },
    "get_shipment_check_results": {
        "menu": "shipment",
        "description": "한 의뢰의 출하 점검 항목별 결과와 비고를 조회한다.",
        "input_schema": {"type": "object", "properties": {"request_no": prop("의뢰 번호, 예: DEMO-Q2607-013")},
                         "required": ["request_no"]},
    },
}


def search_shipment_checks(user, args):
    rows = visible(user)
    if args.get("date_from"):
        rows = [r for r in rows if r["date"] >= args["date_from"]]
    if args.get("date_to"):
        rows = [r for r in rows if r["date"] <= args["date_to"]]
    for key, field in (("request_no", "request_no"), ("product", "product")):
        if args.get(key):
            rows = [r for r in rows if args[key] in r[field]]
    if args.get("verdict"):
        rows = [r for r in rows if r["verdict"] == args["verdict"]]
    out = [{"의뢰 번호": r["request_no"], "품목": r["product"], "제조 번호": r["lot"], "의뢰 일자": r["date"],
            "출하 판정": r["verdict"], "상태": r["status"]} for r in rows[:50]]
    return {"count": len(rows), "truncated": len(rows) > 50, "rows": out,
            "summary": {"출하 판정별": Counter(r["verdict"] for r in rows), "상태별": Counter(r["status"] for r in rows)}}


def get_shipment_check_results(user, args):
    rec = next((r for r in visible(user) if r["request_no"] == args.get("request_no")), None)
    if rec is None:  # other sites' requests look exactly like missing ones
        return {"error": "조회할 수 있는 목록에 없는 의뢰 번호입니다."}
    rows = [{"점검 항목": it["item"], "결과": it["result"], "비고": it["remark"]} for it in rec["items"]]
    return {"count": len(rows), "rows": rows, "출하 판정": rec["verdict"]}


HANDLERS = {"search_shipment_checks": search_shipment_checks, "get_shipment_check_results": get_shipment_check_results}


@app.post("/api/rag/tool/catalog")
def tool_catalog(request: Request):
    _, u = current_user(request)
    return {"tools": [{"name": n, "description": f"{t['description']} [메뉴: {MENUS[t['menu']]}]",
                       "input_schema": t["input_schema"], "menu": MENUS[t["menu"]], "allowed": t["menu"] in u["menus"]}
                      for n, t in TOOLS.items()]}


@app.post("/api/rag/tool/call")
def tool_call(request: Request, body: dict = Body(...)):
    uid, u = current_user(request)
    name = body.get("tool")
    if name not in TOOLS:
        raise HTTPException(404, "없는 도구입니다.")
    menu = TOOLS[name]["menu"]
    if menu not in u["menus"]:
        return JSONResponse({"error": f"권한 없음: {uid} 사용자는 '{MENUS[menu]}' 메뉴 권한이 없어 이 조회를 할 수 없습니다.",
                             "denied": True, "menu": MENUS[menu]}, 403)
    res = HANDLERS[name](u, body.get("args") or {})
    res["menu"] = MENUS[menu]
    return res
