"""Read-only tools for the sidecar: answers only from APIs the user can already reach.

The tool list is not defined here. The host publishes it (POST /api/rag/tool/catalog) and enforces, on every
call (POST /api/rag/tool/call), the user's session, the owning screen's menu permission and the user's site.
The sidecar only forwards the user's own session cookie, so a tool can never see more than the user's screen.
"""
import logging

import httpx

log = logging.getLogger("rag.tools")

SYSTEM_HINT = (
    " 목록·건수·집계·특정 의뢰의 점검 결과처럼 LIMS 데이터가 필요한 질문은 도구로 조회해 답한다. "
    "건수와 집계는 도구 결과의 count·summary 를 그대로 쓰고 문서 근거로 추정하지 않는다. "
    "도구 결과의 출처는 '도구 조회(메뉴명)'라고 쓴다. "
    "도구가 권한 없음(denied)을 돌려주면 그 메뉴 권한이 없어 조회할 수 없다고만 답하고 다른 도구나 문서로 우회해 그 데이터를 만들어 내지 않는다."
)


def catalog(base_url, cookie):
    """Tool definitions for the Claude API, read with the user's session. [] if the host does not answer."""
    try:
        r = httpx.post(f"{base_url}/api/rag/tool/catalog", json={}, headers={"Cookie": cookie},
                       timeout=10, follow_redirects=False)
    except httpx.HTTPError as e:
        log.error("tool catalog failed: %s", e)
        return []
    if r.status_code != 200:
        log.error("tool catalog HTTP %s", r.status_code)
        return []
    return [{"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]}
            for t in r.json().get("tools", [])]


def run(base_url, name, args, cookie):
    try:
        r = httpx.post(f"{base_url}/api/rag/tool/call", json={"tool": name, "args": args or {}},
                       headers={"Cookie": cookie}, timeout=30, follow_redirects=False)
    except httpx.HTTPError as e:
        return {"error": f"호스트 호출 실패: {e}"}
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code == 200:
        return body
    out = {"error": body.get("error") or f"호스트 응답 {r.status_code}"}
    if body.get("denied"):
        out["denied"] = True
        out["menu"] = body.get("menu")
    return out
