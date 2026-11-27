"""真实 HTTP 端到端冒烟脚本。"""
import json
import urllib.request

BASE = "http://127.0.0.1:8011"


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def show(title, code, resp):
    print(f"== {title} -> HTTP {code}")
    if "data" in resp and isinstance(resp["data"], dict) and "state" in resp["data"]:
        s = resp["data"]["state"]
        print("   clock=%d ver=%d waiting=%s timing=%s releasable=%s" % (
            s["clock"], s["version"],
            [p["ticket_no"] for p in s["waiting"]],
            [(p["ticket_no"], p["started_at"], p["ends_at"]) for p in s["timing"]],
            [p["ticket_no"] for p in s["releasable"]]))
    else:
        print("  ", json.dumps(resp, ensure_ascii=False)[:300])


# B 队连吃三张：前两张在计，第三张候罚
for sec, no in ((10, "7"), (20, "8"), (30, "9")):
    show(f"登记B队{no}号罚单@{sec}", *call("POST", "/api/penalties",
         {"game_second": sec, "team": "B", "player": no}))
# A 队一张
show("登记A队5号罚单@40", *call("POST", "/api/penalties",
     {"game_second": 40, "team": "A", "player": "5"}))
# 时钟回退
show("时钟回退到25(应409)", *call("POST", "/api/clock/advance",
     {"game_second": 25}))
# 60 秒 A 进球：B 在计 2 > A 1，提前结束 B 最早起算罚单
code, resp = call("POST", "/api/goals",
                  {"game_second": 60, "team": "A", "other_team": "B"})
goal_id = resp["data"]["goal"]["id"]
show(f"A进球@{60}", code, resp)
# 70 秒确认被提前结束的球员离席（单号 1）
show("确认1号离席@70", *call("POST", "/api/penalties/1/release",
     {"ticket_no": 1, "game_second": 70}))
# 重复确认
show("重复确认1号(应409)", *call("POST", "/api/penalties/1/release",
     {"ticket_no": 1}))
# 推进到 130：原 1 号的自然到期时刻；候罚单 3 补位
show("推进时钟到130", *call("POST", "/api/clock/advance",
     {"game_second": 130}))
# 撤球：基于最新版本
ver = call("GET", "/api/state")[1]["version"]
show(f"撤球(版本{ver}, 已确认离席会失效, 应409)",
     *call("POST", f"/api/goals/{goal_id}/revoke",
           {"goal_id": goal_id, "expected_version": ver}))
# 旧版本撤球
show("旧版本撤球(应409重试)", *call("POST", f"/api/goals/{goal_id}/revoke",
     {"goal_id": goal_id, "expected_version": 1}))
# 对自然到期后确认的罚单做撤球（无冲突路径）：登记 2:1 再进球
show("B队新罚单@131", *call("POST", "/api/penalties",
     {"game_second": 131, "team": "B", "player": "11"}))
code, resp = call("POST", "/api/goals",
                  {"game_second": 132, "team": "A", "other_team": "B"})
g2 = resp["data"]["goal"]["id"]
show("A再进球@132", code, resp)
# 被结束的是 B 当时最早在计单（2号，20起算）。推进过其自然终点140后确认离席
show("推进到200", *call("POST", "/api/clock/advance", {"game_second": 200}))
show("确认2号离席@200", *call("POST", "/api/penalties/2/release",
     {"ticket_no": 2, "game_second": 200}))
ver = call("GET", "/api/state")[1]["version"]
code, resp = call("POST", f"/api/goals/{g2}/revoke",
                  {"goal_id": g2, "expected_version": ver})
show(f"撤第二个球(版本{ver}, 离席时刻晚于自然终点, 应200)", code, resp)
st = call("GET", "/api/state")[1]
t2 = next(p for p in st["penalties"] if p["ticket_no"] == 2)
print("   重算后2号:", t2["end_reason"], "released=", t2["released"],
      "ended_at=", t2["ended_at"])
print("== 审计日志事件种类:",
      [e["kind"] for e in call("GET", "/api/events")[1]["events"]])

# 停表后两台终端同时登记同秒小罚：并发提交，合用一次 SQLite 提交，
# 每笔仍各拿各的罚单号、版本和“记到该笔时”的名单。
import concurrent.futures

with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    pair = list(pool.map(
        lambda no: call("POST", "/api/penalties",
                        {"game_second": 300, "team": "A", "player": no}),
        ["21", "22"]))
for code, resp in pair:
    t = resp["data"]["ticket"]
    s = resp["data"]["state"]
    print(f"== 同秒并发记罚 {t['player']}号@300 -> HTTP {code} "
          f"单号={t['ticket_no']} 版本={resp['version']} "
          f"记到该笔时名单共{len(s['penalties'])}张")
print("== 最终版本:", call("GET", "/api/state")[1]["version"])
