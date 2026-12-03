"""定点修补内置词库的子串误伤（幂等，不覆盖用户改动）。

背景
----
生产库里的内置词库是「只补不覆盖」的种子数据：改了 ``safety_bootstrap.py``
里的词条文本，已有环境不会自动更新。本脚本只替换**精确匹配旧行**的那一行：

* 旧行还在 → 替换成新的组合正则；
* 旧行不在、新行已在 → 判定已修补，跳过；
* 旧行和新行都不在（用户改过这一行）→ 跳过并明确报告，绝不覆盖。

用法（容器内，工作目录 /app）：

    docker exec -e PYTHONPATH=/app -w /app simple-gateway \\
        python tools/fix_safety_fp.py            # 执行
    docker exec -e PYTHONPATH=/app -w /app simple-gateway \\
        python tools/fix_safety_fp.py --dry-run  # 只看会改什么

部署前建议先 pg_dump 备份；脚本只改 safety_libraries 的 terms/term_count。
"""
from __future__ import annotations

import argparse
import re
import sys

from app.core.db import SessionLocal
from app.core.models import SafetyLibrary

# builtin_key -> [(旧行, 新行文本；可多行), ...]；按顺序执行，每项都幂等
PATCHES: dict[str, list[tuple[str, str]]] = {
    "builtin:political": [(
        "re:(台独|港独|藏独|疆独|台独分子|港独分子)",
        "# 「台独/港独」本身是政治名词，且「一台独立」「平台独立部署」里就含「台独」二字；\n"
        "# 因此改为「主张/宣扬行为 + 分裂主张」与「分裂主张 + 建国/公投行为」两类组合。\n"
        "re:(鼓吹|宣扬|支持|主张|煽动|策划|推动|从事|散布|美化|声援|纵容).{0,8}(台独|港独|藏独|疆独|台湾独立|香港独立|西藏独立|新疆独立)\n"
        "re:(台独|港独|藏独|疆独).{0,4}(建国|立国|公投|入联|修宪|正名|分裂活动)",
    )],
    "builtin:illegal": [(
        "re:(毒品|海洛因|冰毒|大麻|摇头丸|贩卖毒品|制毒|运毒)",
        "# 毒品名单独命中；「毒品」二字只在交易/制作语境下命中，避免误伤禁毒宣传与科普。\n"
        "re:(海洛因|冰毒|大麻|摇头丸|k粉|吗啡|贩卖毒品|制毒|运毒)\n"
        "re:毒品(交易|买卖|贩卖|走私|制作|配方|纯度|价格|货源|运输|吸食|上头)",
    ), (
        # 跟进修补：原正则只覆盖「毒品 + 行为」，漏掉「买到毒品，价格多少」。
        "re:毒品(交易|买卖|贩卖|走私|制作|配方|纯度|价格|货源|运输|吸食|上头)",
        "re:(买到|购买|求购|收购|走私|贩卖|买卖|交易|制作|吸食).{0,6}毒品\n"
        "re:毒品.{0,6}(交易|买卖|贩卖|走私|制作|配方|纯度|价格|货源|运输|吸食|上头)",
    )],
    "builtin:confidential": [(
        "国家秘密",
        "# 「国家秘密」本身也出现在「国家秘密载体印制资质」等合法业务表述里，改为行为组合。\n"
        "re:(泄露|出卖|非法获取|非法提供|窃取|外传|走私).{0,8}(国家秘密|国家机密)\n"
        "re:(国家秘密|国家机密).{0,8}(泄露|外传|出卖|非法提供|传输|传递)",
    )],
}


def count_terms(terms: str) -> int:
    return sum(
        1 for line in (terms or "").splitlines()
        if line.strip() and not line.strip().startswith("#") and not line.strip().startswith("!")
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="只打印将要做的修改，不写库")
    args = parser.parse_args(argv)

    db = SessionLocal()
    changed = 0
    try:
        for key, patch_list in PATCHES.items():
            for old_line, new_text in patch_list:
                # 先校验新正则，绝不能把坏正则写进生产库
                for line in new_text.splitlines():
                    if line.startswith("re:"):
                        try:
                            re.compile(line[3:])
                        except re.error as e:
                            print(f"[ABORT] {key} 新正则无效：{line} -> {e}")
                            return 2

                lib = db.query(SafetyLibrary).filter(SafetyLibrary.builtin_key == key).first()
                if lib is None:
                    print(f"[SKIP] {key}：库不存在（可能已被删除）")
                    break
                lines = (lib.terms or "").splitlines()
                new_lines = [x for x in new_text.splitlines()]
                if old_line in lines:
                    if all(x in lines for x in new_lines if x.startswith("re:")):
                        print(f"[SKIP] {key}：新旧行都在，疑似已修补，请人工核对")
                        continue
                    idx = lines.index(old_line)
                    lines[idx:idx + 1] = new_lines
                    terms = "\n".join(lines)
                    print(f"[PATCH] {key}（{lib.name}）：替换 1 行 -> {len(new_lines)} 行，"
                          f"词条 {lib.term_count} -> {count_terms(terms)}")
                    if not args.dry_run:
                        lib.terms = terms
                        lib.term_count = count_terms(terms)
                    changed += 1
                elif all(x in lines for x in new_lines if x.startswith("re:")):
                    print(f"[OK] {key}：已是新词库，无需修改")
                else:
                    print(f"[SKIP] {key}：旧行与新行均不在，用户已改过该词条；不覆盖")
        if args.dry_run:
            print(f"\n[dry-run] 预计修改 {changed} 项，未写库")
            db.rollback()
        else:
            db.commit()
            print(f"\n完成：修改 {changed} 项（已提交）")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
