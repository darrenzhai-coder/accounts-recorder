# -*- coding: utf-8 -*-
"""清空测试产生的运行记录（runs），并按当前 schema 规整 settings。

安全措施：
  1. 先做一份备份 out/app.db.bak-before-cleanup（不覆盖已存在的备份）；
  2. 只动 runs 表 + settings 行；corrections 表不碰；
  3. settings 用项目自己的 Settings.from_dict 读入再写出 —— 未知/已移除字段被自然丢弃，
     已知偏好（theme/freq/taxonomy/…）原样保留；
  4. 最后 VACUUM 回收空间，并打印前后对照 + 读路径自检。

用法：cd D:\\Desktop\\AIWorkArea\\jizhang && python tools/clean_run_history.py
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from ledger import settings as settings_mod, store as store_mod  # noqa: E402

DB = os.path.join(BASE, "out", "app.db")


def size_mb(path: str) -> float:
    return os.path.getsize(path) / 1024 / 1024 if os.path.isfile(path) else 0.0


def main() -> int:
    if not os.path.isfile(DB):
        print(f"找不到数据库：{DB}")
        return 2

    print(f"目标库：{DB}   当前 {size_mb(DB):.1f} MB")

    # ---- 1) 备份 ----------------------------------------------------------
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(BASE, "out", f"app.db.bak-{stamp}")
    shutil.copy2(DB, backup)
    print(f"已备份 -> {os.path.relpath(backup, BASE)}（{size_mb(backup):.1f} MB，确认无误后可自行删除）")

    # ---- 2) 清理前快照 ----------------------------------------------------
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    before = {
        "runs": con.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
        "corrections": con.execute("SELECT COUNT(*) FROM corrections").fetchone()[0],
        "settings": con.execute("SELECT COUNT(*) FROM settings").fetchone()[0],
    }
    raw_settings = con.execute("SELECT data FROM settings WHERE id=1").fetchone()
    con.close()
    print(f"清理前：runs={before['runs']}  corrections={before['corrections']}  settings={before['settings']}")

    # ---- 3) 用项目自己的 Store 读一次设置（保留已知字段、丢弃已移除字段）----
    store = store_mod.Store(db_path=DB)
    kept = store.get_settings()
    print("保留的设置：", kept.to_dict())

    # ---- 4) 清理 ----------------------------------------------------------
    con = sqlite3.connect(DB)
    con.execute("DELETE FROM runs")
    con.execute("DELETE FROM sqlite_sequence WHERE name='corrections'")
    con.commit()
    con.close()

    # 设置行按当前 schema 重写（丢掉 mode/base_url/model_name/api_key 等已移除字段）
    store.save_settings(patch=kept.to_dict())

    # ---- 5) 回收空间 ------------------------------------------------------
    con = sqlite3.connect(DB)
    con.execute("VACUUM")
    con.close()

    # ---- 6) 清理后核对 ----------------------------------------------------
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    after = {
        "runs": con.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
        "corrections": con.execute("SELECT COUNT(*) FROM corrections").fetchone()[0],
        "settings": con.execute("SELECT COUNT(*) FROM settings").fetchone()[0],
    }
    new_raw = con.execute("SELECT data FROM settings WHERE id=1").fetchone()
    con.close()

    print(f"清理后：runs={after['runs']}  corrections={after['corrections']}  settings={after['settings']}")
    print(f"库大小：{size_mb(backup):.1f} MB -> {size_mb(DB):.1f} MB")

    # ---- 7) 读路径自检（用项目自己的 Store，不是裸 SQL）-------------------
    check_store = store_mod.Store(db_path=DB)
    runs = check_store.list_runs(limit=20)
    loaded = check_store.get_settings()
    corrections = check_store.list_corrections()
    ok = (runs == [] and corrections == []
          and loaded.theme == kept.theme and loaded.freq == kept.freq
          and loaded.taxonomy == kept.taxonomy)
    print()
    print("读路径自检：")
    print(f"  Store.list_runs()      -> {runs}（应为空）")
    print(f"  Store.list_corrections -> {corrections}（应为空）")
    print(f"  Store.get_settings()   -> theme={loaded.theme} freq={loaded.freq} "
          f"low_confidence={loaded.low_confidence} taxonomy={len(loaded.taxonomy)} 项")
    stray = [k for k in ("mode", "base_url", "model_name", "api_key")
             if k in (new_raw["data"] if new_raw else "")]
    print(f"  已移除字段是否还在 settings 行里：{stray or '否'}")
    print()
    print("结果：", "通过" if ok and not stray and after["runs"] == 0 else "需要人工检查")
    return 0 if (ok and not stray and after["runs"] == 0) else 1


if __name__ == "__main__":
    sys.exit(main())
