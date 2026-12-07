#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
合并 111 文件夹里的视频库/图文库 CSV，输出到 data/引导加微每日数据-MMDD.csv
同时合并过审文件（文件名含"-过审"），输出到 data/MMDD投放过审.csv
用法: python scripts/merge_daily_csv.py 0913
"""
import csv, sys
from pathlib import Path

SRC_DIR  = Path.home() / 'Desktop' / '111'
DATA_DIR = Path(__file__).parent.parent / 'data'

FIELD_MAP = {'素材名称': '视频名称', '预览链接': '视频链接'}

MASTER_FIELDS = [
    '素材id', '视频名称', '视频链接', '素材类型', '账户id',
    '投放情况', '审核建议', '素材评估', '关联在投单元数', '标签',
    '消耗', '展示数', '点击数', '点击率(%)', '平均点击单价(元)',
    '平均千次展现费用(元)', '转化数', '转化成本', '转化率(%)',
    '深度转化次数', '深度转化成本', '深度转化率(%)',
    '回访-加为好友(计费时间)', '回访-高潜成交(计费时间)', '回访-信息确认(计费时间)',
    # 2026-10-22 千川导出新增播放质量列（视频库/图文库都有；完播率列名带(%)）
    '平均单次播放时长', '完播率(%)', '3秒播放率', '5秒播放率',
    '25%进度播放率', '50%进度播放率', '75%进度播放率', '99%进度播放率',
]

AUDIT_FIELDS = [
    '素材id', '视频名称', '视频链接', '账户id',
    '投放情况', '审核建议', '素材评估', '创建时间',
]

def get_account_id(fname):
    """从文件名提取账户ID，兼容多种格式"""
    import re
    stem = Path(fname).stem
    # 去掉"-过审"后缀
    stem = stem.replace('-过审', '')
    if stem.startswith(('视频库_', '图文库_')):
        parts = stem.split('_')
        # 最新格式: 视频库__2026_11_10_...-1869499299085324 → 末尾连字符后16位账户ID（最优先）
        m3 = re.search(r'-(\d{16,})$', stem)
        if m3:
            return m3.group(1)
        # 旧格式: 视频库_1869580643367964_时间 → parts[1] 是账户ID
        if len(parts) > 1 and re.fullmatch(r'\d+', parts[1]):
            return parts[1]
        # 粘连格式: 视频库__1873204790479944-2026_... → 双下划线后紧跟账户ID（可能在 parts[1] 或 parts[2]）
        for cand in parts[1:3]:
            m2 = re.match(r'^(\d+)', cand)
            if m2:
                return m2.group(1)
        # 新格式: 视频库__时间-N户 → 取末尾 -N户 作为账户标识
        m = re.search(r'-(\d+户)$', stem)
        if m:
            return m.group(1)
        return ''
    elif stem.startswith('素材数据_'):
        # 素材数据报表: 素材数据_账户ID_计划ID_时间.xlsx → 首个下划线后的16位账户ID
        m = re.search(r'^素材数据_(\d{16,})', stem)
        if m:
            return m.group(1)
        parts = stem.split('_')
        if len(parts) > 1 and re.fullmatch(r'\d+', parts[1]):
            return parts[1]
        return ''
    else:
        # 自投N户-视频库__ 格式
        return fname.split('-')[0]

def read_material_xlsx(path):
    """读取千川「素材数据」报表 xlsx（按素材聚合，无数据的素材不出现）。

    列: 素材名称/素材内容/素材类型/素材ID/消耗/展示数/点击数/转化数/回访-高潜成交(计费时间)
    （个别导出带「时间-天」等额外列，按列名取用）
    缺失列（标签/审核建议/投放情况/播放质量等）留空；可推算的率/成本列补算。
    注意：素材ID是大整数，不经过 float 转换（会丢精度），pandas int64 直接转字符串。
    """
    import pandas as pd
    df = pd.read_excel(path)
    rows = []

    def num(v):
        if v is None or (isinstance(v, float) and v != v):  # NaN
            return 0.0
        try:
            return float(str(v).replace(',', ''))
        except Exception:
            return 0.0

    def fmt(v):
        return f'{v:.2f}' if v else ''

    def fmt_i(v):
        return f'{v:.0f}' if v else ''

    for _, s in df.iterrows():
        mid = s.get('素材ID')
        if isinstance(mid, float) and mid.is_integer():
            id_str = str(int(mid))
        elif isinstance(mid, int):
            id_str = str(mid)
        else:
            id_str = str(mid).strip() if mid is not None else ''
        if id_str in ('', 'None', 'nan'):
            continue
        spend = num(s.get('消耗'))
        show  = num(s.get('展示数'))
        click = num(s.get('点击数'))
        conv  = num(s.get('转化数'))
        gq    = num(s.get('回访-高潜成交(计费时间)'))
        raw_type = str(s.get('素材类型') or '').strip()
        mat_type = '图文' if '图文' in raw_type else ('视频' if '视频' in raw_type else '')
        rows.append({
            '素材id': id_str,
            '视频名称': str(s.get('素材名称') or '').strip(),
            '视频链接': str(s.get('素材内容') or '').strip(),
            '素材类型': mat_type,
            '消耗': fmt(spend),
            '展示数': fmt_i(show),
            '点击数': fmt_i(click),
            '点击率(%)': fmt(click / show * 100) if show else '',
            '平均点击单价(元)': fmt(spend / click) if click else '',
            '平均千次展现费用(元)': fmt(spend / show * 1000) if show else '',
            '转化数': fmt_i(conv),
            '转化成本': fmt(spend / conv) if conv else '',
            '转化率(%)': fmt(conv / click * 100) if click else '',
            '回访-高潜成交(计费时间)': fmt_i(gq) if gq else '',
        })
    return rows

def main():
    if len(sys.argv) < 2:
        print('用法: python scripts/merge_daily_csv.py MMDD')
        sys.exit(1)
    mmdd = sys.argv[1]

    all_files = sorted(f for f in SRC_DIR.glob('*')
                       if f.name.startswith(('视频库', '图文库', '自投', '素材数据')))

    # 分类：过审文件 vs 投放文件
    audit_files = [f for f in all_files if '过审' in f.name]
    invest_files = [f for f in all_files if '过审' not in f.name]

    # xlsx 优先：同一账户同时有素材数据xlsx和视频/图文库CSV时，只用xlsx
    # （2026-12-07 起自投账户切换新数据源；渠道账户暂不提供xlsx，继续走旧CSV）
    xlsx_accounts = {get_account_id(f.name) for f in invest_files if f.suffix.lower() == '.xlsx'}
    if xlsx_accounts:
        invest_files = [f for f in invest_files
                        if f.suffix.lower() == '.xlsx' or get_account_id(f.name) not in xlsx_accounts]

    # ── 合并投放数据 ──────────────────────────────────────────────
    if not invest_files:
        print(f'找不到投放数据文件: {SRC_DIR}')
        sys.exit(1)

    all_rows = []
    for f in invest_files:
        account_id = get_account_id(f.name)
        if f.suffix.lower() == '.xlsx':
            # 素材数据报表：按素材聚合、无数据素材不出现，未导出的列留空
            rows = read_material_xlsx(f)
            for mapped in rows:
                mapped['账户id'] = '\t' + account_id if account_id else ''
                for col in MASTER_FIELDS:
                    if col not in mapped:
                        mapped[col] = ''
                all_rows.append(mapped)
            continue
        mat_type   = '图文' if '图文库' in f.name else '视频'
        with open(f, encoding='utf-8-sig') as fh:
            for row in csv.DictReader(fh):
                mapped = {FIELD_MAP.get(k, k): v for k, v in row.items()}
                mapped['素材类型'] = mat_type
                # 账户id 加 tab 前缀 → Excel 打开不会转科学计数法
                mapped['账户id']   = '\t' + account_id if account_id else ''
                for col in MASTER_FIELDS:
                    if col not in mapped:
                        mapped[col] = ''
                all_rows.append(mapped)

    out_path = DATA_DIR / f'引导加微每日数据-{mmdd}.csv'
    with open(out_path, 'w', encoding='utf-8-sig', newline='') as fh:
        writer = csv.DictWriter(fh, fieldnames=MASTER_FIELDS, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(all_rows)
    print(f'投放数据: {len(invest_files)}个文件  {len(all_rows)}行 → {out_path.name}')

    # ── 合并过审数据 ──────────────────────────────────────────────
    if audit_files:
        audit_rows = []
        for f in audit_files:
            if f.suffix.lower() != '.csv':
                continue
            account_id = get_account_id(f.name)
            with open(f, encoding='utf-8-sig') as fh:
                for row in csv.DictReader(fh):
                    mapped = {FIELD_MAP.get(k, k): v for k, v in row.items()}
                    mapped['账户id'] = account_id
                    for col in AUDIT_FIELDS:
                        if col not in mapped:
                            mapped[col] = ''
                    audit_rows.append(mapped)

        audit_out = DATA_DIR / f'{mmdd}投放过审.csv'
        with open(audit_out, 'w', encoding='utf-8-sig', newline='') as fh:
            writer = csv.DictWriter(fh, fieldnames=AUDIT_FIELDS, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(audit_rows)
        print(f'过审数据: {len(audit_files)}个文件  {len(audit_rows)}行 → {audit_out.name}')
    else:
        print('未找到过审文件（文件名需含"-过审"）')

if __name__ == '__main__':
    main()
