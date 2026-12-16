#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从石墨文档拉取快手投放数据 → data/kuaishou_shimo_data.json

石墨文档：【快手】引流加微数据 (guid=3O8pG2xayV1rhLnp)
MCP：https://shimo-mcp.zhenguanyu.com/sse，认证必须 Authorization: Bearer <Token>。

Sheet 结构（命名规则由用户 2026-11-02 定，后续新账户沿用）：
  - 账户表现-分日（跨账户）        所有账户按天，账户/计划/组级，转化漏斗
  - 素材表现-分日（跨账户）        所有账户按天，素材级，转化+播放质量
  - 账户表现-分时-{账户ID}        单账户按小时（从分日表里发现账户ID，自动读取）
  - 素材表现-分时-{账户ID}        单账户按小时（暂存，报告未展示）

去重防护（历史踩坑）：
  - 分日/分时表都是组级拆分（同素材同日多组多行），按行求和是正确的、不算重复
  - 但导出偶发「完全相同的重复行」，写库前用整行签名去重
  - 石墨存的是 Excel 序列日期（整数=分日，小数=分时），需转换
"""
import json
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
OUT_JSON = DATA_DIR / "kuaishou_shimo_data.json"
STATE_FILE = DATA_DIR / "kuaishou_fetch_state.json"   # 增量拉取的行缓存（原始行）

# 增量拉取：分日/分时表是「只追加」的累计快照，历史行不会改。
# 上次已读行缓存于 STATE_FILE，下次只从表尾回退 BACK_OFFSET 行继续读，
# 大幅减少石墨 API 请求（分时表 1.7 万行全量要 170+ 页，增量只要几页）。
# 台账/当日记录会回溯修改（关联创意状态更新、出单回传补录），仍每次全量读。
BACK_OFFSET = 60

FILE_GUID = "3O8pG2xayV1rhLnp"
SHEET_ACC_DAILY = "账户表现-分日（跨账户）"
SHEET_MAT_DAILY = "素材表现-分日（跨账户）"
SHEET_ACC_HOURLY = "账户表现-分时-{}"
SHEET_MAT_HOURLY = "素材表现-分时-{}"
SHEET_DAILY_RECORD = "当日数据记录-学生"   # 天级汇总，含「销售反馈-出单」=深转真实回传
SHEET_LEDGER_SUB = "拒审台账-子账户"    # 子账户素材台账（过审三分类：过审/上传卡审/投放卡审）
SHEET_LEDGER_MAIN = "拒审台账-主账户"    # 主账户素材台账（2026-11-12 用户新增）

# 家长项目（快手0元）sheet（2026-11-22 新增）
SHEET_ACC_DAILY_P = "账户表现-分日（家长）"
SHEET_MAT_DAILY_P = "素材表现-分日（家长）"
SHEET_ACC_HOURLY_P = "账户表现-分时（家长）"
SHEET_MAT_HOURLY_P = "素材表现-分时（家长）"
SHEET_DAILY_RECORD_P = "当日数据记录-家长"
SHEET_LEDGER_P = "拒审台账-家长"        # 家长台账（单 sheet，2026-11-22 用户新增）

PAGE_ROWS = 100          # 32 列 × 100 行 = 3200 单元格（大表+API波动时比150行更稳）
COL_END = "AF"           # 覆盖到 32 列


def load_token():
    cfg = json.load(open(Path.home() / ".zcode" / "cli" / "config.json"))
    shimo = cfg.get("mcp", {}).get("servers", {}).get("shimo", {})
    tok = (shimo.get("env") or {}).get("SHIMO_TOKEN", "")
    if not tok:
        m = re.search(r"[?&]t=([0-9a-fA-F]{32,})", shimo.get("url", ""))
        tok = m.group(1) if m else ""
    if not tok:
        raise SystemExit("未找到石墨 Token")
    return tok


TOKEN = load_token()
MCP_BASE = "https://shimo-mcp.zhenguanyu.com"
EXCEL_EPOCH = datetime(1899, 12, 30)


def excel_dt(v):
    """Excel 序列 → datetime（整数=分日，小数=分时）"""
    if isinstance(v, (int, float)):
        return EXCEL_EPOCH + timedelta(days=float(v))
    s = str(v).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def hour_of(dt):
    """四舍五入取小时：石墨时间戳经 Excel 序列浮点换算后，
    整点值会偏差成 16:59:59.9997 之类，截断会把 X:00 归进上一小时。
    四舍五入到最近整点（2026-11-04 修复）。"""
    total_sec = dt.hour * 3600 + dt.minute * 60 + dt.second
    return int(round(total_sec / 3600)) % 24


def fnum(v):
    try:
        x = float(str(v).replace(",", "").replace("%", ""))
        return x if abs(x) < 1e300 else 0.0
    except (TypeError, ValueError):
        return 0.0


class ShimoClient:
    def __init__(self):
        self.token = TOKEN
        self.results = []
        self.proc = None
        self.sid = None

    def post(self, body):
        subprocess.run(
            ["curl", "-s", "-m", "120", "-X", "POST",
             f"{MCP_BASE}/message?sessionId={self.sid}",
             "-H", f"Authorization: Bearer {self.token}",
             "-H", "Content-Type: application/json",
             "-d", json.dumps(body)],
            capture_output=True, text=True, timeout=130)

    def start(self):
        self.proc = subprocess.Popen(
            ["curl", "-s", "-m", "900", "-N",
             "-H", f"Authorization: Bearer {self.token}", f"{MCP_BASE}/sse"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        for _ in range(10):
            line = self.proc.stdout.readline().strip()
            if "sessionId=" in line:
                m = re.search(r"sessionId=([a-f0-9-]+)", line)
                self.sid = m.group(1)
                break
        if not self.sid:
            raise SystemExit("无法建立 MCP 会话")

        def reader():
            for line in self.proc.stdout:
                line = line.strip()
                if line.startswith("data:"):
                    p = line[5:].strip()
                    if p and p != "[DONE]":
                        try:
                            d = json.loads(p)
                            if d.get("method") == "ping":
                                self.post({"jsonrpc": "2.0", "id": d.get("id"), "result": {}})
                            self.results.append(d)
                        except Exception:
                            pass

        threading.Thread(target=reader, daemon=True).start()
        time.sleep(1)
        self.post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                              "clientInfo": {"name": "zcode", "version": "1.0"}}})
        time.sleep(2)
        self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        time.sleep(1)

    def stop(self):
        if self.proc:
            self.proc.kill()

    def call(self, name, args, timeout=180):
        msg_id = int(time.time() * 1000) % 100000
        self.post({"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
                   "params": {"name": name, "arguments": args}})
        deadline = time.time() + timeout
        while time.time() < deadline:
            for r in list(self.results):
                if isinstance(r, dict) and r.get("id") == msg_id:
                    return r
            time.sleep(0.4)
        return None

    def read_range(self, sheet, rng):
        r = self.call("shimo_get_spreadsheet_content",
                      {"file_guid": FILE_GUID, "range": f"{sheet}!{rng}"})
        if not r:
            return None, "无响应"
        content = r.get("result", {})
        texts = [c.get("text", "") for c in (content.get("content") or []) if c.get("type") == "text"]
        txt = "\n".join(texts)
        if "failed" in txt:
            return None, txt[:300]
        try:
            d = json.loads(txt)
            return d.get("values"), None
        except Exception:
            return None, txt[:300]


def read_page_with_retry(client, sheet, rng, tries=3):
    """读一页，失败间隔重试（网络波动时避免整表失败）。"""
    err = "无响应"
    for _ in range(tries):
        vals, err = client.read_range(sheet, rng)
        if err is None and vals is not None:
            return vals, None
        time.sleep(8)
    return None, err


def read_sheet_from(client, sheet, start):
    """从第 start 行（物理行号，1 起）开始读到表尾。返回 (header, rows)。"""
    vals, err = read_page_with_retry(client, sheet, f"A1:{COL_END}1")
    if err:
        return None, err
    if not vals:
        return None, "空表"
    header = [str(h) if h is not None else "" for h in vals[0]]
    header = [h for h in header if h]

    rows = []
    seen = set()
    s = start
    while True:
        vals, err = read_page_with_retry(client, sheet, f"A{s}:{COL_END}{s + PAGE_ROWS - 1}")
        if err:
            return None, err
        if not vals:
            break
        page_rows = [v for v in vals if any(x is not None for x in v)]
        for v in page_rows:
            sig = tuple("" if x is None else str(x)[:80] for x in v)
            if sig in seen:      # 完全相同的重复行 → 丢弃
                continue
            seen.add(sig)
            rows.append(v)
        if len(page_rows) < PAGE_ROWS:
            break
        s += PAGE_ROWS
    return header, rows


def dedupe_rows(rows):
    seen = set()
    out = []
    for v in rows:
        sig = tuple("" if x is None else str(x)[:80] for x in v)
        if sig in seen:
            continue
        seen.add(sig)
        out.append(v)
    return out


def read_sheet(client, sheet):
    """整表读取，返回 (header, rows)。表不存在返回 (None, None)。"""
    return read_sheet_from(client, sheet, 2)


def load_state():
    if STATE_FILE.exists():
        try:
            return json.load(open(STATE_FILE, encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def read_cached(client, sheet, cache, mutable=False):
    """读取 sheet：mutable（台账/当日记录，会回溯修改）每次全量读；
    分日/分时等 append-only 表走增量——缓存上次原始行，只从表尾回退 BACK_OFFSET 行续读再合并，
    历史行数越多省得越多（分时表全量 170+ 页 → 增量几页）。"""
    if mutable:
        return read_sheet(client, sheet)
    if sheet not in cache:
        header, rows = read_sheet(client, sheet)
        if header is not None:
            cache[sheet] = {"header": header, "rows": rows}
        return header, rows
    prev = cache[sheet]
    old_rows = prev["rows"]
    start = max(2, len(old_rows) + 1 - BACK_OFFSET)
    header, new_rows = read_sheet_from(client, sheet, start)
    if header is None:
        # 增量读失败（网络等）：回退全量读
        print(f"[增量] {sheet} 增量读失败（{new_rows[:60]}），回退全量读")
        header, rows = read_sheet(client, sheet)
        if header is not None:
            cache[sheet] = {"header": header, "rows": rows}
        return header, rows
    merged = dedupe_rows(old_rows + new_rows)
    if len(merged) < len(old_rows):
        # 表被清空/重置：全量重读
        print(f"[增量] {sheet} 合并后行数下降（{len(old_rows)}→{len(merged)}），可能重置，全量重读")
        header, rows = read_sheet(client, sheet)
        if header is not None:
            cache[sheet] = {"header": header, "rows": rows}
        return header, rows
    print(f"[增量] {sheet}: 缓存{len(old_rows)}行 → 新读{len(new_rows)}行 → 合并{len(merged)}行")
    cache[sheet] = {"header": header, "rows": merged}
    return header, merged


def read_daily_sheet(client, sheet, cache):
    """分日表读取 + 脏读防御。网络波动时石墨 API 会串页/串表，
    分日表可能读回分时行（分日列=带小数序列号）或空列行。
    读回后校验「分日」列：空值或带小数浮点占比 > 50% 视为脏读，
    清缓存重读整表（最多 3 次），仍脏则返回错误（上层中止，不写坏 JSON）。"""
    for attempt in range(3):
        header, rows = read_cached(client, sheet, cache)
        if header is None:
            return None, rows
        try:
            dcol = header.index("分日")
        except ValueError:
            return header, rows
        total = bad = 0
        for r in rows:
            total += 1
            if dcol >= len(r) or r[dcol] is None:
                bad += 1
            elif isinstance(r[dcol], float) and r[dcol] % 1 != 0:
                bad += 1
        if total == 0 or bad / total > 0.5:
            print(f"[脏读防御] {sheet} 可疑数据（{bad}/{total} 行异常），清缓存重读整表（第{attempt+1}次）")
            cache.pop(sheet, None)
            time.sleep(5)
            continue
        return header, rows
    return None, f"{sheet} 连续 3 次读回异常数据，中止（避免写入错误数据）"


def read_hourly_verified(client, sheet, cache, expect):
    """分时表读取 + 对账校验。串页脏读行数不变、分时列格式正常，无法靠格式识别，
    只能与分日表对账：按日期汇总分时转化数，与 expect[date]（分日表转化）对比。
    差异超容差（或分时有转化而分日为0、分日有而分时无）→ 清缓存重读整表，最多3次。
    expect: {date: 分日转化合计}"""
    for attempt in range(3):
        header, rows = read_cached(client, sheet, cache)
        if header is None:
            return None, rows
        try:
            tcol = header.index("分时")
            cvcol = header.index("转化数(计费时间)")
        except ValueError:
            return header, rows
        sums = {}
        for r in rows:
            tv = r[tcol] if tcol < len(r) else None
            dt = excel_dt(tv) if tv is not None else None
            if dt is None:
                continue
            d = dt.strftime("%Y-%m-%d")
            sums[d] = sums.get(d, 0) + (fnum(r[cvcol]) if cvcol < len(r) else 0)
        # 只对账「最新 7 天」：分时表首行是最新数据，脏读问题集中在新增区间；
        # 历史区间已在上次通过对账并写入缓存，重算全量无意义。
        # 仅比对最新7天，同时跳过「分日还没有（=0）而分时也=0」的无意义日期。
        if not expect:
            return header, rows
        newest = max(expect)
        window = [d for d in sorted(expect) if d >= (datetime.strptime(newest, "%Y-%m-%d") - timedelta(days=6)).strftime("%Y-%m-%d")]
        # 分时数据回填延迟：分日表已有最新一天，但分时表还没覆盖到那天
        # （sums 的最大日期 < 分日最大日期）。此时跳过校验，等下次增量补上。
        if sums:
            sums_newest = max(sums)
            if sums_newest < newest:
                print(f"[分时校验] {sheet} 分时数据回填延迟（分时最新 {sums_newest} < 分日最新 {newest}），跳过校验")
                return header, rows
        bad = []
        for d in window:
            e = expect.get(d, 0)
            s = sums.get(d, 0)
            tol = max(2.0, e * 0.05)
            if abs(s - e) > tol:
                bad.append((d, e, s))
        if bad:
            print(f"[分时校验] {sheet} 与分日对账不符 {bad[:3]}，清缓存重读整表（第{attempt+1}次）")
            cache.pop(sheet, None)
            time.sleep(3)
            continue
        return header, rows
    return None, f"{sheet} 分时对账连续 3 次失败，中止"


def parse_rows(header, rows):
    """行 → dict（按表头名取值）。分日/分时 列转字符串日期。"""
    out = []
    for r in rows:
        rec = {}
        for i, h in enumerate(header):
            if not h:
                continue
            v = r[i] if i < len(r) else None
            if v is None:
                continue
            if h in ("分日", "分时"):
                if isinstance(v, str):
                    s = v.strip()
                    # 家长sheet字符串日期：'2026-11-22 00:...' 或 '2026-11-22'
                    rec[h] = s[:19].ljust(19, "0") if len(s) >= 16 else s + " 00:00:00"
                else:
                    dt = excel_dt(v)
                    if dt:
                        rec[h] = dt.strftime("%Y-%m-%d %H:%M:%S")
                continue
            if isinstance(v, str):
                v = v.strip()
            rec[h] = v
        out.append(rec)
    return out


FUNNEL = {
    "花费(元)": "sp", "曝光数": "im", "行为数": "ac",
    "转化数(计费时间)": "cv", "深度转化数(计费时间)": "dp",
    "有效获客数（计费时间）": "va",
    "企微开口1次数量": "o1", "企微开口3次数量": "o3",
    "企微开口5次数量": "o5", "企微开口10次数量": "o10",
}
METRIC_FIELDS = ["sp", "im", "ac", "cv", "dp", "va", "o1", "o3", "o5", "o10"]


def zero_m():
    return {k: 0.0 for k in METRIC_FIELDS}


def zero_q():
    return {"qi": 0.0, "qmi": 0.0, "cc": 0.0, "ce": 0.0, "p3": 0.0, "p5": 0.0, "fn": 0.0}


def add_m(target, rec):
    for col, k in FUNNEL.items():
        if col in rec:
            target[k] += fnum(rec[col])


def process_project(client, cfg, cache):
    """处理一个项目的全部 sheet → payload dict。cfg 含各 sheet 名与台账配置。"""
    header_acc, rows_acc = read_daily_sheet(client, cfg["acc_daily"], cache)
    header_mat, rows_mat = read_daily_sheet(client, cfg["mat_daily"], cache)
    # 「当日数据记录」：天级汇总（用户留存），取「销售反馈-出单」=深转真实回传。
    # 出单回传会回溯补录（昨天=8 今天=9 之类），必须每次全量读。
    header_rec, rows_rec = read_cached(client, cfg["daily_record"], cache, mutable=True)
    if cfg.get("ledger_parent"):
        # 家长项目：单台账
        header_ledger_sub, rows_ledger_sub = None, None
        header_ledger_main, rows_ledger_main = read_cached(client, cfg["ledger_parent"], cache, mutable=True)
    else:
        # 台账关联创意状态会回溯更新，全量读
        header_ledger_sub, rows_ledger_sub = read_cached(client, cfg["ledger_sub"], cache, mutable=True)
        header_ledger_main, rows_ledger_main = read_cached(client, cfg["ledger_main"], cache, mutable=True)
    if header_acc is None:
        raise SystemExit(f"读账户分日表失败: {rows_acc}")
    if header_mat is None:
        raise SystemExit(f"读素材分日表失败: {rows_mat}")
    acc_recs = parse_rows(header_acc, rows_acc)
    mat_recs = parse_rows(header_mat, rows_mat)
    print(f"[石墨] 账户分日: {len(acc_recs)} 行; 素材分日: {len(mat_recs)} 行")

    # 从分日表发现账户
    acct_ids = sorted({str(r["账户信息ID"]).strip()
                       for r in acc_recs if r.get("账户信息ID") not in (None, "")} |
                      {str(r["账户信息ID"]).strip()
                       for r in mat_recs if r.get("账户信息ID") not in (None, "")})
    print(f"[石墨] 账户: {acct_ids}")

    # 解析「当日数据记录」：两行表头（第1行分组「后台数据/销售反馈」，第2行列名）
    # 日期=第1列索引；出单列按列名「出单」动态定位（学生表有「10次开口率」在出单前，
    # 家长表没有，两项目列布局不同，不能写死列号）
    # 日期列兼容：Excel序列数字或字符串日期（'YYYY-MM-DD ...'）
    deep_real = {}   # {date: 出单数}
    if header_rec is not None and rows_rec:
        out_col = None
        for r in rows_rec:
            v0 = r[0] if r else None
            if isinstance(v0, str) and v0.strip() == "日期":
                for i, v in enumerate(r):
                    if isinstance(v, str) and v.strip() == "出单":
                        out_col = i
                        break
                break
        if out_col is None:
            print("[石墨] 当日数据记录: 未找到「出单」列，深转回传缺失")
        else:
            for r in rows_rec:
                if not r or len(r) <= out_col:
                    continue
                v0 = r[0]
                if v0 is None:
                    continue
                if isinstance(v0, str):
                    s = str(v0).strip()
                    if not s or "日期" in s or "总计" in s or "后台数据" in s or "销售反馈" in s:
                        continue
                    if s.replace(".", "", 1).isdigit():   # 字符串形式的Excel序列日期
                        d = excel_dt(float(s))
                        dstr = d.strftime("%Y-%m-%d") if d else s[:10]
                    else:
                        d = excel_dt(s)
                        dstr = d.strftime("%Y-%m-%d") if d else s[:10]
                else:
                    d = excel_dt(v0)
                    if d is None:
                        continue
                    dstr = d.strftime("%Y-%m-%d")
                try:
                    n = float(r[out_col] or 0)
                except (TypeError, ValueError):
                    n = 0.0
                deep_real[dstr] = n
    print(f"[石墨] 当日数据记录-出单(深转回传): {deep_real}")

    # 解析拒审台账（主账户+子账户）：全量素材池 + 审核状态（近3周模块分母/过审率）
    # 列：0上传日期 1视频名称 2审核状态 3创建时间 4时长 5视频来源 6视频素材评价
    #     7关联创意 8上传卡审 9投放卡审 10卡审详情 11视频ID 12视频标识 13视频名称
    # 三分类（与台账 I/J 列一致）：
    #   上传卡审=审核状态「审核未通过」；投放卡审=关联创意含「未通过」且状态非未通过；其余=过审
    def parse_ledger(header, rows):
            out = []
            if header is None or not rows:
                return out
            for r in rows:
                if not r:
                    continue
                name = str(r[13] or r[1] or "").strip()
                if not name:
                    continue
                v0 = r[0]
                if isinstance(v0, str):
                    upload = str(v0).strip()[:10]
                else:
                    d0 = excel_dt(v0)
                    upload = d0.strftime("%Y-%m-%d") if d0 else ""
                status = str(r[2] or "").strip()
                creative = str(r[7] or "").strip()
                if status == "审核未通过":
                    audit = "上传卡审"
                elif "未通过" in creative:
                    audit = "投放卡审"
                else:
                    audit = "过审"
                out.append({"name": name, "upload": upload,
                            "audit": audit, "status": status,
                            "creative": creative})
            return out

    ledger_sub = parse_ledger(header_ledger_sub, rows_ledger_sub)
    ledger_main = parse_ledger(header_ledger_main, rows_ledger_main)
    if cfg.get("ledger_parent"):
            print(f"[石墨] 台账-家长: {len(ledger_main)} 行 "
                  f"(过审 {sum(1 for x in ledger_main if x['audit']=='过审')}, "
                  f"上传卡审 {sum(1 for x in ledger_main if x['audit']=='上传卡审')}, "
                  f"投放卡审 {sum(1 for x in ledger_main if x['audit']=='投放卡审')})")
    else:
            print(f"[石墨] 台账-子账户: {len(ledger_sub)} 行 "
                  f"(过审 {sum(1 for x in ledger_sub if x['audit']=='过审')}, "
                  f"上传卡审 {sum(1 for x in ledger_sub if x['audit']=='上传卡审')}, "
                  f"投放卡审 {sum(1 for x in ledger_sub if x['audit']=='投放卡审')})")
            print(f"[石墨] 台账-主账户: {len(ledger_main)} 行 "
                  f"(过审 {sum(1 for x in ledger_main if x['audit']=='过审')}, "
                  f"上传卡审 {sum(1 for x in ledger_main if x['audit']=='上传卡审')}, "
                  f"投放卡审 {sum(1 for x in ledger_main if x['audit']=='投放卡审')})")

    # 分时表：按账户读
    hourly_acc = {}   # {acct: {date: {hour: metrics}}}
    hourly_mat = {}   # {acct: {date: {hour: quality sums}}}（暂存）
    mat_hourly_metrics = {}  # {acct: {date: {hour: {素材名称: metrics}}}}（2026-11-18 新增）
    acc_hourly_fmt = cfg.get("acc_hourly_fmt")
    mat_hourly_fmt = cfg.get("mat_hourly_fmt")
    for aid in acct_ids:
            expect = {}
            for r in acc_recs:
                if str(r.get("账户信息ID") or "").strip() == aid:
                    d = r.get("分日", "")[:10]
                    if d:
                        expect[d] = expect.get(d, 0.0) + fnum(r.get("转化数(计费时间)"))
            h_header, h_rows = read_hourly_verified(client, acc_hourly_fmt.format(aid) if "{}" in acc_hourly_fmt else acc_hourly_fmt, cache, expect)
            if h_header is None:
                print(f"[石墨] 账户{aid} 无分时账户表，跳过（{h_rows[:80]}）")
            else:
                h_recs = parse_rows(h_header, h_rows)
                before = len(h_recs)
                h_recs = [r for r in h_recs if str(r.get("账户信息ID") or "").strip() in ("", aid)]
                if len(h_recs) != before:
                    print(f"[串页防御] 分时账户表{aid} 剔除 {before - len(h_recs)} 行其他账户数据")
                for r in h_recs:
                    dt_str = r.get("分时", "")
                    dt = excel_dt(dt_str) if isinstance(dt_str, str) else excel_dt(dt_str)
                    if dt is None:
                        continue
                    d, h = dt.strftime("%Y-%m-%d"), hour_of(dt)
                    m = hourly_acc.setdefault(aid, {}).setdefault(d, {}).setdefault(h, zero_m())
                    add_m(m, r)
                print(f"[石墨] 账户{aid} 分时: {len(h_recs)} 行")

            m_header, m_rows = read_cached(client, mat_hourly_fmt.format(aid) if "{}" in mat_hourly_fmt else mat_hourly_fmt, cache)
            if m_header is None:
                print(f"[石墨] 账户{aid} 无分时素材表，跳过")
            else:
                m_recs = parse_rows(m_header, m_rows)
                # 串页防御：分时素材表行内账户ID必须等于本表账户，串入的其他账户行剔除
                before = len(m_recs)
                m_recs = [r for r in m_recs if str(r.get("账户信息ID") or "").strip() in ("", aid)]
                if len(m_recs) != before:
                    print(f"[串页防御] 分时素材表{aid} 剔除 {before - len(m_recs)} 行其他账户数据")
                for r in m_recs:
                    dt_str = r.get("分时", "")
                    dt = excel_dt(dt_str) if isinstance(dt_str, str) else excel_dt(dt_str)
                    if dt is None:
                        continue
                    d, h = dt.strftime("%Y-%m-%d"), hour_of(dt)
                    q = hourly_mat.setdefault(aid, {}).setdefault(d, {}).setdefault(h, zero_q())
                    imp = fnum(r.get("曝光数"))
                    q["qi"] += imp
                    q["qmi"] += fnum(r.get("素材曝光数"))
                    q["cc"] += fnum(r.get("封面点击数"))
                    q["ce"] += fnum(r.get("封面曝光数"))
                    q["p3"] += fnum(r.get("3秒播放率")) * imp
                    q["p5"] += fnum(r.get("5秒播放率")) * imp
                    q["fn"] += fnum(r.get("完播率")) * imp
                    # 素材×小时的花费/行为/转化（按素材名称归并，2026-11-18 新增，
                    # 用于「22点复开实验」等素材级分时归因）
                    mname = str(r.get("素材名称") or "").strip()
                    if mname:
                        tgt = mat_hourly_metrics.setdefault(aid, {}).setdefault(d, {}) \
                            .setdefault(h, {}).setdefault(mname, zero_m())
                        add_m(tgt, r)
                print(f"[石墨] 账户{aid} 分时素材: {len(m_recs)} 行")

    # ---------- 聚合：账户 / 计划 / 组（账户表，保持原有粒度，不拆AI） ----------
    accounts, plans, groups = {}, {}, {}
    # 账户表组级行：只存深转/有效获客（素材表没有的两列），
    # 后续按 (日,账户,组名称,素材名称) 映射到素材表行
    acc_va_dp = {}
    for r in acc_recs:
            d = r.get("分日", "")[:10]
            if not d:
                continue
            acct = str(r.get("账户信息ID") or "").strip() or "未知账户"
            plan = str(r.get("计划名称") or "").strip() or "未命名计划"
            grp = str(r.get("组名称") or "").strip() or "未命名组"
            name = str(r.get("素材名称") or "").strip()
            if not name:
                continue

            add_m(accounts.setdefault(acct, {}).setdefault(d, zero_m()), r)

            pl = plans.setdefault(plan, {"days": {}, "names": set()})
            add_m(pl["days"].setdefault(d, {}).setdefault(acct, zero_m()), r)
            pl["names"].add(name)

            gr = groups.setdefault(grp, {"days": {}})
            add_m(gr["days"].setdefault(d, {}).setdefault(acct, zero_m()), r)

            key = (d, acct, grp, name, "系统自动" in grp)
            va = fnum(r.get("有效获客数（计费时间）"))
            dp = fnum(r.get("深度转化数(计费时间)"))
            if va or dp:
                entry = acc_va_dp.setdefault(key, {"va": 0.0, "dp": 0.0})
                entry["va"] += va
                entry["dp"] += dp

    # ---------- 素材聚合（以素材表为准，按「创意名称」精确拆分系统自动） ----------
    # 用户 2026-11-09 规则：创意名称含「系统自动」→ 平台AI；人工创意按原规则分析。
    # 同名素材拆两条：正常（人工创意）+ 平台AI（系统自动创意）。
    # 注意：有效获客/深转从账户表映射时，素材表同日同素材多创意行会重复累加，
    # 因此这里只加素材表指标，va/dp 在聚合完成后统一补充（按 素材+日+账户+is_auto）。
    materials = {}
    for r in mat_recs:
            d = r.get("分日", "")[:10]
            if not d:
                continue
            name = str(r.get("素材名称") or "").strip()
            acct = str(r.get("账户信息ID") or "").strip() or "未知账户"
            creative = str(r.get("创意名称") or "").strip()
            if not name:
                continue
            is_auto = "系统自动" in creative
            mkey = (name, is_auto)
            mt = materials.setdefault(mkey, {"name": name, "is_auto": is_auto,
                                             "type": None, "person": None, "content": "",
                                             "days": {}})
            mc = mt["days"].setdefault(d, {}).setdefault(acct, {"m": zero_m(), "q": zero_q()})
            # 素材指标（素材表含这些列，按创意名称拆分精确）
            for col, k in (("花费(元)", "sp"), ("行为数", "ac"), ("曝光数", "im"),
                           ("转化数(计费时间)", "cv"),
                           ("企微开口1次数量", "o1"), ("企微开口3次数量", "o3"),
                           ("企微开口5次数量", "o5"), ("企微开口10次数量", "o10")):
                if col in r:
                    mc["m"][k] += fnum(r[col])
            # 播放质量
            imp = fnum(r.get("曝光数"))
            q = mc["q"]
            q["qi"] += imp
            q["qmi"] += fnum(r.get("素材曝光数"))
            q["cc"] += fnum(r.get("封面点击数"))
            q["ce"] += fnum(r.get("封面曝光数"))
            q["p3"] += fnum(r.get("3秒播放率")) * imp
            q["p5"] += fnum(r.get("5秒播放率")) * imp
            q["fn"] += fnum(r.get("完播率")) * imp
            if not mt["content"]:
                mt["content"] = str(r.get("素材内容") or "").strip()

    # 有效获客/深转补充：账户表无创意名称，按（素材名, 日, 账户）聚合 va/dp。
    # 若同名素材同日有人工+AI两条行，按各自转化数占比拆分 va/dp（总量守恒、不重复）；
    # 两条转化都为 0 时全给人工行。单条行则直接赋值。
    va_dp_by_mat = {}
    for (d, acct, grp, name, grp_auto), vd in acc_va_dp.items():
            key = (name, d, acct)
            e = va_dp_by_mat.setdefault(key, {"va": 0.0, "dp": 0.0})
            e["va"] += vd["va"]
            e["dp"] += vd["dp"]
    # 找出同日同素材双行的情况
    row_cv = {}
    for (name, is_auto), mt in materials.items():
            for d, accts in mt["days"].items():
                for acct, mc in accts.items():
                    row_cv[(name, d, acct, is_auto)] = mc["m"]["cv"]
    for (name, is_auto), mt in materials.items():
            for d, accts in mt["days"].items():
                for acct, mc in accts.items():
                    vd = va_dp_by_mat.get((name, d, acct))
                    if not vd:
                        continue
                    cv_this = mc["m"]["cv"]
                    cv_other = row_cv.get((name, d, acct, not is_auto), 0.0)
                    if cv_other <= 0 and cv_this <= 0:
                        # 都没有转化：全给人工行
                        if is_auto:
                            continue
                        mc["m"]["dp"] = vd["dp"]
                        mc["m"]["va"] = vd["va"]
                    else:
                        total = cv_this + cv_other
                        share = cv_this / total if total else 0.0
                        mc["m"]["dp"] = vd["dp"] * share
                        mc["m"]["va"] = vd["va"] * share

    # ---------- 分类：类型 / 编导 ----------
    # 类型互斥优先级（2026-11-10 定）：名称含「花火」→ 花火AI（最高）
    # → 系统自动创意/AIGC → 平台AI → 内容非空 → 视频 → 否则图文
    PERSONS = ["嘉丽", "小敏", "雅迪", "瑞晨"]
    for (name, is_auto), mt in materials.items():
            n = name.strip()
            if "花火" in n:
                mt["type"] = "花火AI"
            elif is_auto or n.upper() == "AIGC":
                mt["type"] = "AI"
            elif mt["content"]:
                mt["type"] = "视频"
            else:
                mt["type"] = "图文"
            if mt["type"] in ("AI", "花火AI"):
                mt["person"] = "其他"
            else:
                # 视频与图文都按名称匹配编导（图文不能一律归其他）
                mt["person"] = next((p for p in PERSONS if p in n), "其他")

    dates = sorted({d for a in accounts.values() for d in a})

    payload = {
        "source": "shimo",
        "file_guid": FILE_GUID,
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "dates": dates,
        "accounts": [{"id": a, "days": accounts[a]} for a in sorted(accounts)],
        "plans": [{"name": p, "days": plans[p]["days"], "names": sorted(plans[p]["names"])}
                  for p in sorted(plans)],
        "groups": [{"name": g, "days": groups[g]["days"]} for g in sorted(groups)],
        "materials": [{"name": mt["name"], "type": mt["type"], "person": mt["person"],
                           "is_auto": mt["is_auto"], "content": mt["content"], "days": mt["days"]}
                          for mt in materials.values()],
        "hourly": hourly_acc,
        "hourly_mat": mat_hourly_metrics,
        "deep_real": deep_real,
        "ledger_sub": ledger_sub,
        "ledger_main": ledger_main,
    }
    return payload


def main():
    client = ShimoClient()
    client.start()
    cache = load_state()
    try:
        cfg_student = {
            "name": "student",
            "acc_daily": SHEET_ACC_DAILY,
            "mat_daily": SHEET_MAT_DAILY,
            "acc_hourly_fmt": SHEET_ACC_HOURLY,
            "mat_hourly_fmt": SHEET_MAT_HOURLY,
            "daily_record": SHEET_DAILY_RECORD,
            "ledger_sub": SHEET_LEDGER_SUB,
            "ledger_main": SHEET_LEDGER_MAIN,
        }
        cfg_parent = {
            "name": "parent",
            "acc_daily": SHEET_ACC_DAILY_P,
            "mat_daily": SHEET_MAT_DAILY_P,
            "acc_hourly_fmt": SHEET_ACC_HOURLY_P,
            "mat_hourly_fmt": SHEET_MAT_HOURLY_P,
            "daily_record": SHEET_DAILY_RECORD_P,
            "ledger_parent": SHEET_LEDGER_P,
        }
        print("========== 学生项目（快手19元） ==========")
        student_payload = process_project(client, cfg_student, cache)
        print("========== 家长项目（快手0元） ==========")
        parent_payload = process_project(client, cfg_parent, cache)
        payload = {
            "source": "shimo",
            "file_guid": FILE_GUID,
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "student": student_payload,
            "parent": parent_payload,
        }
        OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        save_state(cache)
        print(f"[OK] {OUT_JSON} ({OUT_JSON.stat().st_size/1024:.0f} KB): "
              f"学生 素材{len(student_payload['materials'])} 日期{student_payload['dates'][0]}~{student_payload['dates'][-1]}; "
              f"家长 素材{len(parent_payload['materials'])} 日期{parent_payload['dates'][0]}~{parent_payload['dates'][-1]}")
    finally:
        client.stop()


if __name__ == "__main__":
    main()
