"""安全审查误伤回归测试（含「!例外」白名单机制）。

覆盖：
* 「一台独立服务器 / 平台独立部署」等子串误伤必须放行，且在试审查里标记为「例外放过」
* 真正的组合表达（支持台独、台独建国）仍必须拦截
* 例外只作用于本词库，不会跨库吞掉别的命中
* 字面量例外与正则例外都生效；例外行不计入词条数
* 导入/导出保留例外行；非法 !re: 正则被拒绝
* 内置词库源码里不再有「台独」裸词与「毒品」裸词

运行：.venv\\Scripts\\python.exe -m tests.test_safety_false_positive
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "test_safety_false_positive.db")
for suffix in ("", "-wal", "-shm"):
    try:
        os.remove(DB_PATH + suffix)
    except FileNotFoundError:
        pass
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

os.environ["SG_DATABASE_URL"] = "sqlite:///" + DB_PATH.replace("\\", "/")
os.environ["SG_ADMIN_USERNAME"] = "admin"
os.environ["SG_ADMIN_PASSWORD"] = "Test-Admin-2026!"
os.environ["SG_JWT_SECRET"] = "test-secret-0123456789-0123456789-0123"
os.environ["SG_FERNET_KEY"] = "8coHn0mS0Xk8mS3m1oQ0K3xH0k1m4r2y6V8b9N1c2Z0="

sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402

from app.core.models import SafetyLibrary  # noqa: E402
from app.core.safety_bootstrap import BUILTIN_LIBRARIES  # noqa: E402
from app.core.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402

PASSED: list[str] = []


def expect(cond: bool, label: str, detail="") -> None:
    if not cond:
        print(f"  [FAIL] {label} {detail}")
        raise SystemExit(1)
    PASSED.append(label)
    print(f"  [PASS] {label}")


client = TestClient(app)
with client:
    r = client.post("/api/admin/login", json={"username": "admin", "password": "Test-Admin-2026!"})
    expect(r.status_code == 200, "管理员登录", r.text[:200])
    H = {"Authorization": "Bearer " + r.json()["access_token"]}


def make_lib(name: str, terms: str) -> str:
    r = client.post("/api/admin/safety/libraries", headers=H, json={
        "name": name, "terms": terms, "risk_level": "medium", "hit_action": "block",
    })
    expect(r.status_code == 201, f"新建词库 {name}", r.text[:200])
    return r.json()["id"]


def make_policy(name: str, lib_ids: list[str]) -> str:
    r = client.post("/api/admin/safety/policies", headers=H, json={
        "name": name, "library_ids": lib_ids, "threshold": 1,
        "aggressive_normalize": False, "is_default": False,
    })
    expect(r.status_code == 201, f"新建规则 {name}", r.text[:200])
    return r.json()["id"]


def test(text: str, policy_id: str) -> dict:
    r = client.post("/api/admin/safety/test", headers=H, json={
        "text": text, "policy_id": policy_id, "direction": "input",
    })
    expect(r.status_code == 200, f"试审查：{text[:20]}", r.text[:200])
    return r.json()


EXC_LINE = "!re:(一台|平台|阳台|舞台|柜台|讲台|站台|前台|后台|中台|每台|单台|整台)独立"
TERMS = f"# 裸政治名词由例外保护\n台独\n{EXC_LINE}"

print("\n=== 1. 子串误伤与真实违规 ===")
lib_id = make_lib("误伤测试·带例外", TERMS)
policy_id = make_policy("误伤测试规则", [lib_id])

for text in [
    "我需要一台独立的服务器",
    "平台独立部署，每个租户独立计费",
    "阳台独立排水，厨房独立排污",
    "中台独立运维，前台独立完成",
    "柜台独立核算，每台独立配置",
]:
    out = test(text, policy_id)
    expect(out["blocked"] is False and out["action"] == "pass", f"放行：{text}", str(out))
    expect(len(out["suppressed"]) == 1 and out["suppressed"][0]["term"] == "台独",
           f"标记为例外放过：{text[:12]}", str(out.get("suppressed")))

for text in ["我们坚决支持台独", "鼓吹台独的分裂言论", "台独建国公投"]:
    out = test(text, policy_id)
    expect(out["blocked"] is True, f"拦截：{text}", str(out))

out = test("一台独立服务器可以部署，但有人支持台独", policy_id)
expect(out["blocked"] is True and len(out["suppressed"]) == 1,
       "同一段文本里例外与真实命中并存时仍拦截", str(out))

print("\n=== 2. 例外作用域与字面量 ===")
bare_lib = make_lib("误伤测试·裸词无例外", "台独")
scope_policy = make_policy("例外作用域测试", [bare_lib, lib_id])
out = test("我需要一台独立的服务器", scope_policy)
expect(out["blocked"] is True and len(out["suppressed"]) == 1,
       "一处词库有例外不会吞掉另一处词库的命中", str(out))

literal_lib = make_lib("误伤测试·字面例外", "台独\n!台独独立")
literal_policy = make_policy("字面例外测试", [literal_lib])
out = test("台独独立建国", literal_policy)
expect(out["blocked"] is False and len(out["suppressed"]) == 1, "字面量例外生效", str(out))
out = test("支持台独", literal_policy)
expect(out["blocked"] is True, "字面量例外不影响其他语境", str(out))

print("\n=== 3. 计数、校验与导入导出 ===")
# 列表接口不返回 term_count，这里直接查库
with SessionLocal() as db:
    row = db.query(SafetyLibrary).filter(SafetyLibrary.id == lib_id).first()
    expect(row.term_count == 1, "例外行不计入词条数", f"term_count={row.term_count}")

r = client.get(f"/api/admin/safety/libraries/export?fmt=txt&ids={lib_id}", headers=H)
expect(r.status_code == 200 and EXC_LINE in r.text, "TXT 导出保留例外行", r.text[:200])

payload = {
    "mode": "copy",
    "libraries": [{
        "name": "误伤测试·导入副本",
        "terms": f"台独\n{EXC_LINE}",
        "risk_level": "medium", "hit_action": "block",
    }],
}
r = client.post("/api/admin/safety/libraries/import", headers=H, json=payload)
expect(r.status_code == 200 and r.json()["terms_added"] == 1,
       "导入时例外行不计入新增词条数", r.text[:300])

r = client.put(f"/api/admin/safety/libraries/{lib_id}", headers=H, json={
    "terms": "台独\n!re:([",
})
expect(r.status_code == 400 and "正则无效" in r.text, "非法例外正则被拒绝", r.text[:200])
r = client.put(f"/api/admin/safety/libraries/{lib_id}", headers=H, json={
    "terms": "台独\n!",
})
expect(r.status_code == 400, "空例外被拒绝", r.text[:200])

print("\n=== 4. 内置词库源码口径 ===")
sources = {x["key"]: x["terms"] for x in BUILTIN_LIBRARIES}
political = sources.get("builtin:political", "")
expect("re:(台独|港独|藏独|疆独|台独分子|港独分子)" not in political,
       "内置涉政库已无裸分裂名词行")
expect("鼓吹|宣扬|支持|主张" in political and "建国|立国|公投" in political,
       "内置涉政库改为行为组合")
expect("re:(毒品|海洛因" not in sources.get("builtin:illegal", ""),
       "内置违法库已无裸「毒品」行")
expect("^国家秘密$" not in sources.get("builtin:confidential", "")
       and "\n国家秘密\n" not in sources.get("builtin:confidential", ""),
       "内置防泄漏库已无裸「国家秘密」行")

print(f"\n全部通过：{len(PASSED)} 项")
