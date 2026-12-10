# -*- coding: utf-8 -*-
"""清理后自检：真实库（只读）+ 真实库副本（读写），确认应用功能未受影响。"""
from __future__ import annotations

import glob
import json
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from ledger import model, pipeline, store as store_mod  # noqa: E402
from webapp import api  # noqa: E402

REAL_DB = os.path.join(BASE, "out", "app.db")


def main() -> int:
    print("=" * 74)
    print("1) 真实库（只读路径）：接口层能否正常工作")
    print("=" * 74)
    print(f"  真实库大小：{os.path.getsize(REAL_DB)} bytes")
    api.configure(db_path=REAL_DB, source_dir=os.path.join(BASE, "26.9"))
    for method, path in (("GET", "/api/runs"), ("GET", "/api/settings"),
                         ("GET", "/api/taxonomy"), ("GET", "/api/rules"),
                         ("GET", "/api/health")):
        status, _h, body = api.handle(method, path, {}, {}, b"")
        payload = json.loads(body)
        if path == "/api/runs":
            brief = f"count={payload.get('count')} runs={payload.get('runs')}"
        elif path == "/api/settings":
            brief = f"theme={payload.get('theme')} freq={payload.get('freq')} " \
                    f"无凭据字段={'api_key' not in payload}"
        elif path == "/api/rules":
            brief = f"count={payload.get('count')}"
        elif path == "/api/health":
            brief = str(payload)
        else:
            brief = f"taxonomy={len(payload.get('taxonomy', []))} 项"
        print(f"  {method} {path:<18} -> HTTP {status}  {brief}")

    print()
    print("=" * 74)
    print("2) 真实库的副本（读写路径）：清理后 schema/JSON 往返是否仍正常")
    print("=" * 74)
    tmp = tempfile.mkdtemp(prefix="jizhang_clean_check_")
    copy_db = os.path.join(tmp, "app.db")
    shutil.copy2(REAL_DB, copy_db)

    paths = sorted(p for p in glob.glob(os.path.join(BASE, "26.9", "*"))
                   if os.path.isfile(p) and p.lower().endswith((".xlsx", ".csv")))
    assert len(paths) == 2, f"应找到 2 个源文件，实际 {paths}"
    st = store_mod.Store(db_path=copy_db)
    print(f"  副本初始 runs：{len(st.list_runs())} 条")
    run = pipeline.run(paths, model.RunOptions(), store=st)
    print(f"  跑一次 ingest：{len(run.txns)} 笔，支出 {sum(t.amount for t in run.by_direction(model.DIR_EXPENSE)):.2f}")
    runs = st.list_runs()
    print(f"  副本写入后 runs：{len(runs)} 条 -> {[r.get('run_id') for r in runs]}")
    loaded = st.get_run(runs[0]["run_id"]) if runs else None
    print(f"  get_run 往返：{'成功' if loaded and len(loaded.txns) == 248 else '失败'}"
          f"（txns={len(loaded.txns) if loaded else 0}）")
    st.save_settings(patch={"theme": "dark"})
    print(f"  save_settings 后 theme：{st.get_settings().theme}")
    print(f"  真实库是否被动过：{os.path.getsize(REAL_DB)} bytes / "
          f"runs={len(store_mod.Store(db_path=REAL_DB).list_runs())} 条")

    shutil.rmtree(tmp, ignore_errors=True)
    ok = (len(runs) == 1 and loaded is not None and len(loaded.txns) == 248
          and len(store_mod.Store(db_path=REAL_DB).list_runs()) == 0)
    print()
    print("结果：", "通过（真实库保持 0 条运行记录，读写路径正常）" if ok else "需要人工检查")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
