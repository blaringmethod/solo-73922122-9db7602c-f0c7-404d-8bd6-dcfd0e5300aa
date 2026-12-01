"""Drive the live API through the demonstration: judge, publish, withdraw.

Usage: python -I scripts/demo.py http://127.0.0.1:8011
"""

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc)


def show(title, pair):
    status, body = pair
    print(f"\n=== {title}  -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2))


def ids(pair):
    _, body = pair
    return [(p["id"], p["position"]) for p in body["sync_points"]]


show("1. 记录对时点（两组闪光，求固定时差 delta=4000）", call("PUT", "/api/sync-points", {
    "sync_points": [
        {"a_from_ms": 1000, "a_to_ms": 1010, "b_ms": 5000},
        {"a_from_ms": 2000, "a_to_ms": 2010, "b_ms": 6000},
    ],
}))
first_ids = ids(call("GET", "/api/sync-points"))
print(f"    初始编号与位置: {first_ids}")

show("2. 记录交棒（A 机区内 [1470,1480]，B 机 5470）", call("POST", "/api/handovers", {
    "label": "第 1 棒 → 第 2 棒",
    "zone_a_from_ms": 1470,
    "zone_a_to_ms": 1480,
    "handover_b_ms": 5470,
}))

show("3. 公布判定（证据编号/位置随签发落库）", call("POST", "/api/handovers/1/publication"))

show("4. 补录一条对时点（插到两条中间；旧点编号不变、位置查询时现算）",
     call("PUT", "/api/sync-points", {
         "sync_points": [
             {"a_from_ms": 1000, "a_to_ms": 1010, "b_ms": 5000},
             {"a_from_ms": 3000, "a_to_ms": 3005, "b_ms": 7000},
             {"a_from_ms": 2000, "a_to_ms": 2010, "b_ms": 6000},
         ],
     }))
after_ids = ids(call("GET", "/api/sync-points"))
print(f"    补录后编号与位置: {after_ids}")
print(f"    旧编号 1、2 保留: {first_ids[0][0] in [i for i, _ in after_ids] and first_ids[1][0] in [i for i, _ in after_ids]}")

show("5. 旧公告证据照原样读取（仍是签发时的两条）",
     call("GET", "/api/handovers/1/publications"))

show("6. 观众查询（判定仍成立，公告保持生效）", call("GET", "/api/public/announcements"))

show("7. 整组更正使判定翻转（自动撤回与更正同一事务落库）", call("PUT", "/api/sync-points", {
    "sync_points": [
        {"a_from_ms": 1035, "a_to_ms": 1040, "b_ms": 5000},
        {"a_from_ms": 2035, "a_to_ms": 2040, "b_ms": 6000},
    ],
}))
show("8. 观众查询（公告已随之撤下）", call("GET", "/api/public/announcements"))
show("9. 撤回记录", call("GET", "/api/publications/retractions"))

show("10. 更正后重新公布（需重新签名，版本号 +1）",
     call("POST", "/api/handovers/1/publication"))
show("11. 裁判手动撤回", call("POST", "/api/handovers/1/publication/retraction",
                              {"reason": "裁判复核"}))
show("12. 观众查询（已无公告）", call("GET", "/api/public/announcements"))

show("13. 退回无共同解的对时点", call("PUT", "/api/sync-points", {
    "sync_points": [
        {"a_from_ms": 1000, "a_to_ms": 1010, "b_ms": 5000},
        {"a_from_ms": 2000, "a_to_ms": 2010, "b_ms": 6100},
    ],
}))
show("14. 当前对时点（旧记录未被破坏）", call("GET", "/api/sync-points"))
