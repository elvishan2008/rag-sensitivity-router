"""Build the synthetic demo data.

Writes, from one seeded generator (no real company data anywhere):
  corpus/shipment-results-<site>.txt   one line per shipment check record (RAG evidence, site-scoped)
  corpus/shipment-summary-<site>.md    per-verdict lists, so counting questions do not depend on top-k
  ../host/data/shipments.json          the same records as structured rows, served by the mock LIMS tools
"""
import json
import random
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).parent
CORPUS = HERE / "corpus"
HOST_DATA = HERE.parent / "host" / "data" / "shipments.json"

SITES = ["PLANT-A", "PLANT-B"]
SITE_KO = {"PLANT-A": "A 공장", "PLANT-B": "B 공장"}
PRODUCTS = [
    ("DEMO-정 10mg", "정제", "실온"),
    ("DEMO-캡슐 50mg", "캡슐", "실온"),
    ("DEMO-주사 2mL", "주사제", "냉장"),
    ("DEMO-시럽 100mL", "시럽", "실온"),
    ("DEMO-연고 20g", "연고", "실온"),
]
CHECKERS = ["QA 김가람", "QA 이나래", "QA 박다솜"]
ITEMS = [
    "제조(포장)기록서 완료",
    "완제품 시험 결과 적합",
    "미종결 일탈·OOS 없음",
    "표시 기재 사항 일치",
    "포장 단위·출고 수량 일치",
    "보관 조건(온도 기록) 기준 안",
]
FAIL_REASONS = {
    2: "일탈 DV-DEMO-{n:03d} 미종결",
    3: "유효 기한 표기 오류(표시안과 다름)",
    4: "출고 수량 {q} 박스가 출하 요청 {r} 박스와 다름",
    5: "운송 대기 중 온도 9.4℃ 이탈 기록",
}
# One remark that trips the personal/HR rules: shows that a *tool result* can be restricted too,
# so the sidecar stops the Claude tool loop and the local model answers instead.
SENSITIVE_REMARKS = {
    ("DEMO-Q2607-058", 4): "[가상] 포장 작업자 박하늘(사번 D-0388) 출고 수량 오기, 구두 경고 의견 첨부",
}


def shipment_records(n=100, seed=20261218):
    rnd = random.Random(seed)
    site_rnd = random.Random(seed + 1)  # separate stream: adding sites does not change the records
    start = date(2026, 7, 1)
    out = []
    for i in range(1, n + 1):
        prod, form, storage = rnd.choice(PRODUCTS)
        d = start + timedelta(days=rnd.randint(0, 160))
        rqst = f"DEMO-Q{d:%y%m}-{i:03d}"
        lot = f"LOT{d:%y%m%d}{rnd.randint(1, 9)}"
        checker = rnd.choice(CHECKERS)
        qty = rnd.choice([10, 20, 40, 60, 120])
        fail_idx = None
        roll = rnd.random()
        if roll < 0.12:
            fail_idx = rnd.choice(list(FAIL_REASONS))
            if storage != "냉장" and fail_idx == 5:
                fail_idx = 2
        hold = fail_idx is None and roll < 0.18
        items = []
        for k, item in enumerate(ITEMS):
            if k == fail_idx:
                items.append({"item": item, "result": "부적합", "reason": FAIL_REASONS[k].format(n=i, q=qty, r=qty + 10)})
            elif hold and k == 1:
                items.append({"item": item, "result": "보류", "reason": "시험 번호 확인 중"})
            else:
                items.append({"item": item, "result": "적합", "reason": None})
        for k, it in enumerate(items):
            it["remark"] = SENSITIVE_REMARKS.get((rqst, k)) or it["reason"]
        if fail_idx is not None:
            verdict, status = "부적합", "출하 불가"
        elif hold:
            verdict, status = "보류", "출하 종료 안 함"
        else:
            verdict = "적합"
            status = "출하 종료" if rnd.random() < 0.8 else "결재 대기(종료 전)"
        site = "PLANT-A" if rqst == "DEMO-Q2607-013" else ("PLANT-A" if site_rnd.random() < 0.7 else "PLANT-B")
        out.append({"request_no": rqst, "site": site, "product": prod, "form": form, "storage": storage, "lot": lot,
                    "date": f"{d:%Y-%m-%d}", "qty": qty, "checker": checker, "items": items,
                    "verdict": verdict, "status": status})
    return out


def record_line(r):
    results = "; ".join(f"{it['item']}: {it['result']}" + (f"({it['reason']})" if it["reason"] else "") for it in r["items"])
    return (f"[가상 출하 점검 기록] 의뢰 번호 {r['request_no']}, 품목 {r['product']}({r['form']}, {r['storage']} 보관), "
            f"제조 번호 {r['lot']}, 의뢰 일자 {r['date']}, 출고 량 {r['qty']} 박스, 점검자 {r['checker']}, "
            f"사업장 {SITE_KO[r['site']]}. 점검 결과 — {results}. 출하 판정 {r['verdict']}, 상태 {r['status']}.")


def summary(site, recs):
    groups = {"부적합": [], "보류": [], "적합": []}
    for r in recs:
        bad = "; ".join(f"{it['item']}: {it['result']}({it['reason']})" for it in r["items"] if it["result"] == "부적합")
        groups[r["verdict"]].append(f"- {r['request_no']} {r['product']}" + (f" — {bad}" if bad else ""))
    lines = ["---", "sensitivity: internal", f"site: {site}", "---",
             f"# [가상 데이터] {SITE_KO[site]} 출하 점검 판정 요약 (2026-07~12, {len(recs)}건)", ""]
    for v, items in groups.items():
        lines += [f"## {SITE_KO[site]} 출하 판정 {v}: {len(items)}건", ""]
        lines += items if v != "적합" else [f"적합 {len(items)}건은 목록 생략."]
        lines.append("")
    return "\n".join(lines)


def main():
    CORPUS.mkdir(exist_ok=True)
    recs = shipment_records()
    for site in SITES:
        mine = [r for r in recs if r["site"] == site]
        head = f"---\nsensitivity: internal\nsite: {site}\n---\n"
        (CORPUS / f"shipment-results-{site.lower()}.txt").write_text(
            head + "\n".join(record_line(r) for r in mine) + "\n", encoding="utf-8")
        (CORPUS / f"shipment-summary-{site.lower()}.md").write_text(summary(site, mine), encoding="utf-8")
    HOST_DATA.parent.mkdir(parents=True, exist_ok=True)
    HOST_DATA.write_text(json.dumps(recs, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"records {len(recs)}: " + ", ".join(f"{s} {sum(r['site'] == s for r in recs)}" for s in SITES))


if __name__ == "__main__":
    main()
