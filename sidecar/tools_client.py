"""Read-only tools for the sidecar: answers only from APIs the user can already reach.

The tool list is not defined here. The host publishes it (POST /api/rag/tool/catalog) and enforces, on every
call (POST /api/rag/tool/call), the user's session, the owning screen's menu permission and the user's site.
The sidecar only forwards the user's own session cookie, so a tool can never see more than the user's screen.
"""
import logging

import httpx

log = logging.getLogger("rag.tools")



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
