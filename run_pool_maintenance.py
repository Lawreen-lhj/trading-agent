#!/usr/bin/env python3
"""每周自选池维护：结构破位清理 + 重新选股扩池（一条命令跑完）。

设计目标：无人值守可靠运行，因此所有判断都固化成确定性规则，不临场推导。

两步：
  1) 清理：对当前 watchlist 每只票取日线、用 src.indicators（与简报 snap 同源口径）
     算 close/MA20/MA60/MA20 斜率，凡「收盘同时跌破 MA20 与 MA60 且 MA20 斜率≤0」
     判为结构破位 → 移出。持仓（sim_positions quantity>0）强制保护，绝不删。
     取不到日线的票「无法评估」→ 保守保留。
  2) 选股：复用 run_screen.run_screen() 跑两段漏斗，落库 screening_results；
     取评分≥观察线(min_score，默认取 config screener.min_score=48)、不在最终池、
     非持仓、且非本轮刚清理掉的票，按评分降序取前 --max-add 只并入。

config.yaml 写入用「逐行块删除/插入」而非 yaml round-trip，保住全部行内注释；
写前备份到 data/backup/。摘要落 data/pool_maintenance/<date>.md 并打印到 stdout。

用法：
    python3 run_pool_maintenance.py                 # 清理 + 选股（最多 +10），实改 config
    python3 run_pool_maintenance.py --dry-run       # 只报告，不改 config
    python3 run_pool_maintenance.py --max-add 5     # 自定义每周新增上限
    python3 run_pool_maintenance.py --no-screen     # 只清理不选股
    python3 run_pool_maintenance.py --no-clean      # 只选股不清理
"""
from __future__ import annotations

import argparse
import logging
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from src import configstore, indicators  # noqa: E402
import run_screen  # noqa: E402

log = logging.getLogger("pool_maint")

CONFIG_PATH = ROOT / "config.yaml"
SIM_DB = ROOT / "data" / "simulation.db"
BACKUP_DIR = ROOT / "data" / "backup"
REPORT_DIR = ROOT / "data" / "pool_maintenance"


# ── 持仓保护：读模拟盘当前实际持仓 ────────────────────────────────
def held_codes() -> set[str]:
    if not SIM_DB.exists():
        return set()
    try:
        con = sqlite3.connect(str(SIM_DB))
        rows = con.execute("SELECT DISTINCT code FROM sim_positions WHERE quantity>0").fetchall()
        con.close()
        return {str(r[0]).zfill(6) for r in rows}
    except Exception as exc:  # noqa: BLE001
        log.warning("读持仓失败（视为无持仓保护）：%s", exc)
        return set()


# ── 清理：结构破位判定 ────────────────────────────────────────────
def eval_structure(code: str) -> dict | None:
    """取日线算结构指标；返回 snap 或 None（取不到数据）。"""
    bars, src = run_screen._fetch_daily(code)
    if not bars:
        return None
    try:
        enriched = indicators.compute(bars, code)
        snap = indicators.snapshot(enriched)
    except Exception as exc:  # noqa: BLE001
        log.warning("%s 指标计算失败：%s", code, exc)
        return None
    snap["_src"] = src
    return snap


def is_broken(snap: dict) -> bool:
    """收盘同时跌破 MA20 与 MA60 且 MA20 斜率≤0 → 结构破位。"""
    close, ma20, ma60 = snap.get("close"), snap.get("ma20"), snap.get("ma60")
    slope = snap.get("ma20_slope")
    if not close or not ma20 or not ma60 or slope is None:
        return False  # 数据不全 → 不判破位（保守保留）
    return close < ma20 and close < ma60 and slope <= 0


# ── config.yaml 逐行块编辑（保注释）──────────────────────────────
def rewrite_watchlist(cfg_path: Path, remove: set[str], add: list[tuple[str, str]]) -> None:
    """从 watchlist 块删除 remove 中的 code，并在 holdings: 前插入 add（(code,name) 列表）。"""
    text = open(cfg_path, encoding="utf-8").read()
    lines = text.split("\n")
    start = next(i for i, l in enumerate(lines) if l.rstrip() == "watchlist:")
    end = next(i for i, l in enumerate(lines) if l.startswith("holdings:"))

    out = lines[: start + 1]
    i = start + 1
    while i < end:
        if lines[i].lstrip().startswith("- code:"):
            blk = [lines[i]]
            j = i + 1
            while j < end and not lines[j].lstrip().startswith("- code:"):
                blk.append(lines[j])
                j += 1
            m = re.search(r"code:\s*['\"]?(\d+)", blk[0])
            code = m.group(1).zfill(6) if m else "?"
            if code not in remove:
                out.extend(blk)
            i = j
        else:
            out.append(lines[i])  # 兜底：块内非 entry 行原样保留
            i += 1

    for code, name in add:
        out.extend([f"- code: '{code}'", f"  name: {name}", "  tag: 选股"])

    out.extend(lines[end:])
    open(cfg_path, "w", encoding="utf-8").write("\n".join(out))


def backup_config(cfg_path: Path) -> Path | None:
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = BACKUP_DIR / f"config.pre_pool_maintenance.{ts}.yaml"
        shutil.copy2(cfg_path, dst)
        return dst
    except Exception as exc:  # noqa: BLE001
        log.warning("备份 config 失败：%s", exc)
        return None


# ── 主流程 ────────────────────────────────────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser(description="每周自选池维护：结构破位清理 + 重新选股扩池")
    ap.add_argument("--config", default=str(CONFIG_PATH))
    ap.add_argument("--top", type=int, default=40, help="选股第二段精算候选数（默认40）")
    ap.add_argument("--max-add", type=int, default=10, help="每周新增上限（默认10）")
    ap.add_argument("--min-score", type=float, default=None,
                    help="新增观察线（默认取 config screener.min_score，缺省48）")
    ap.add_argument("--no-screen", action="store_true", help="只清理不选股")
    ap.add_argument("--no-clean", action="store_true", help="只选股不清理")
    ap.add_argument("--no-events", action="store_true", help="选股跳过事件源")
    ap.add_argument("--dry-run", action="store_true", help="只报告不改 config")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")

    cfg = configstore.load(args.config)
    cfg_path = Path(args.config)
    day = datetime.now().strftime("%Y-%m-%d")
    watch = cfg.get("watchlist", []) or []
    pool = [(str(w.get("code", "")).zfill(6), w.get("name", "")) for w in watch]
    pool_codes = {c for c, _ in pool}
    name_of = dict(pool)
    held = held_codes()
    min_score = args.min_score
    if min_score is None:
        min_score = float((cfg.get("screener") or {}).get("min_score", 48))

    print(f"═══ 自选池维护 · {day} ═══")
    print(f"  起始池 {len(pool)} 只 · 持仓保护 {sorted(held) or '无'} · 观察线 {min_score:g}")

    # 1) 清理
    remove: set[str] = set()
    removed_info: list[tuple[str, str, dict]] = []
    kept_unparsed: list[str] = []
    if not args.no_clean:
        print("\n[1/2] 结构破位清理：逐只取日线算 MA20/MA60/斜率 …")
        for code, name in pool:
            if code in held:
                continue  # 持仓强制保护
            snap = eval_structure(code)
            if snap is None:
                kept_unparsed.append(code)
                continue
            if is_broken(snap):
                remove.add(code)
                removed_info.append((code, name, snap))
        print(f"  判为破位待删 {len(remove)} 只；无法评估保留 {len(kept_unparsed)} 只"
              f"{'（' + '、'.join(kept_unparsed) + '）' if kept_unparsed else ''}")
        for code, name, s in removed_info:
            print(f"    - {code} {name}：close {s.get('close')} < MA20 {s.get('ma20')} "
                  f"& < MA60 {s.get('ma60')}，MA20斜率 {s.get('ma20_slope')}")
    else:
        print("\n[1/2] 清理：跳过（--no-clean）")

    # 2) 选股
    add: list[tuple[str, str, float]] = []
    screen_note = ""
    if not args.no_screen:
        print("\n[2/2] 重新选股（两段漏斗）…")
        result = run_screen.run_screen(cfg, top_n=args.top, with_events=not args.no_events)
        if result.get("ok"):
            n_saved = run_screen.save_to_db(result, day)
            screen_note = f"落库 {n_saved} 条"
            final_pool = pool_codes - remove
            cands = result.get("candidates", [])
            picked = []
            for c in sorted(cands, key=lambda x: -(x.get("screen_score") or 0)):
                code = str(c.get("code", "")).zfill(6)
                score = c.get("screen_score") or 0
                if score < min_score:
                    continue
                if code in final_pool or code in held or code in remove:
                    continue
                nm = re.sub(r"\s+", "", c.get("name", ""))
                picked.append((code, nm, score))
                if len(picked) >= args.max_add:
                    break
            add = picked
            print(f"  {screen_note}；符合观察线且未持有 → 取前 {args.max_add} 只：{len(add)} 只")
            for code, nm, sc in add:
                print(f"    + {code} {nm}  score={sc:g}")
        else:
            screen_note = f"选股失败：{result.get('error')}"
            print(f"  {screen_note}（本轮只清理不新增）")
    else:
        print("\n[2/2] 选股：跳过（--no-screen）")

    # 3) 应用
    before = len(pool)
    after = before - len(remove) + len(add)
    backup = None
    if (remove or add) and not args.dry_run:
        backup = backup_config(cfg_path)
        rewrite_watchlist(cfg_path, remove, [(c, n) for c, n, _ in add])
        # 校验写入结果
        newcfg = yaml.safe_load(open(cfg_path, encoding="utf-8"))
        actual = len(newcfg.get("watchlist", []) or [])
        print(f"\n✅ 已写入 config.yaml：{before} → {actual} 只"
              f"（备份 {backup.name if backup else '无'}）")
        if actual != after:
            print(f"  ⚠️ 预期 {after} 实际 {actual}，请人工核对")
    elif args.dry_run:
        print(f"\n[dry-run] 未改动 config.yaml（预计 {before} → {after} 只）")
    else:
        print("\n本轮无增删，config.yaml 未改动")

    # 4) 报告落盘
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    rp = REPORT_DIR / f"{day}.md"
    lines = [f"# 自选池维护 · {day}", "",
             f"- 起始 {before} 只 → 结束 {after} 只（删 {len(remove)}、加 {len(add)}）",
             f"- 观察线 {min_score:g} · 持仓保护 {sorted(held) or '无'} · {screen_note}",
             f"- dry-run：{'是' if args.dry_run else '否'} · 备份：{backup.name if backup else '无'}", "",
             "## 清理（结构破位：跌破MA20+MA60且MA20斜率≤0）", ""]
    if removed_info:
        for code, name, s in removed_info:
            lines.append(f"- {code} {name}：close {s.get('close')} / MA20 {s.get('ma20')} / "
                         f"MA60 {s.get('ma60')} / 斜率 {s.get('ma20_slope')}")
    else:
        lines.append("- 无")
    if kept_unparsed:
        lines += ["", f"> 无法评估保留：{'、'.join(kept_unparsed)}"]
    lines += ["", "## 新增（评分≥观察线，前 %d 只）" % args.max_add, ""]
    if add:
        for code, nm, sc in add:
            lines.append(f"- {code} {nm}：score {sc:g}")
    else:
        lines.append("- 无")
    rp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"📄 报告：{rp}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
