"""空調「人工操作 vs 自動控制」每日比對，寫進試算表分頁「空調人工vs自動」。

Cliff 2026-11-21：要長期觀察人工操控與自動控制的效益；選擇「只做同溫度比對」（不安排人工對照週）。

做法（每個平日一列）：
- 當天用電：監控電腦每 15 分鐘匯到 Google 雲端的 Circuit_YYYY-MM-DD.csv（累積度數），
  磁浮 CHU-2、儲冰 BCU-1、500RT CHU-1 三台主機與全園區總表，取當天第一筆到隔天第一筆的差。
- 外氣溫：Open-Meteo 再分析（archive，與基準同一來源），08–18 時平均；約晚 5 天才有，所以每次往回補 21 天。
- 基準：data/ac_manual_baseline.csv（2025-05-05～2026-11-05 人工操作平日，InTouch 歷史電表），
  同季節（夏月 5/16–10/15）、外氣溫 ±1 °C 的人工日平均；不足 3 天放寬到 ±2 °C，仍不足就留空。
- 控制方式：2026-11-06 起，當天雲端有 mag_auto_YYYY-MM-DD.csv 記錄算「自動」，否則「人工／未記錄」。

只新增試算表沒有的日期，不覆蓋。外氣溫還沒有的日子跳過，下次再補。
"""
import csv
import io
import json
import os
import statistics
import urllib.request
from datetime import date, datetime, timedelta

from build_ems_live import fetch_circuit_files, parse_wide

SHEET_ID = "1NZ0OPky-I-oWXfFTeVR8qpFT1pFBwQvRoSerJYJJMwY"
TAB = "空調人工vs自動"
LAT, LON = 23.93673, 120.69916
DAYS_BACK = int(os.environ.get("AC_COMPARE_DAYS_BACK", "21"))
AUTO_START = date(2026, 11, 6)
BASELINE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "ac_manual_baseline.csv")
TAGS = {
    "mag": "F0_B1P2_EACMP_1_CHU2_KWH",
    "bcu1": "F0_B1P2_ACMP_B_BCU1_KWH",
    "chu1": "F0_B1P2_ACMP_A_CHU1_KWH",
    "main": "F0_B2P2_MCB_KWH",
}
MAX_DAY_KWH = {"mag": 4000, "bcu1": 6000, "chu1": 6000, "main": 15000}
HEADER = ["日期", "星期", "控制方式", "季節", "外氣溫08-18(°C)", "磁浮度", "儲冰度", "500RT度",
          "空調主機合計度", "全園區度", "同溫人工日數", "同溫範圍(°C)", "同溫人工平均度", "差異(%)", "備註",
          "熱房間平均(%)08-18", "熱房間最高(%)"]
WK = "一二三四五六日"
# 特殊事件日（見 節電成效/用電特殊事件紀錄.md）：照記用電，但不算差異
SPECIAL = {"2026-11-16": "凌晨製冰測試＋早上融冰測試，不列入比較"}


def season(d):
    md = d.month * 100 + d.day
    return "夏月" if 516 <= md <= 1015 else "非夏月"


# 資料品質（2026-12-08，Cliff 核准）：11/30～12/8 電表通訊中斷、讀值凍結，主機度數被算成 0、差異 −100%；
# 12/8 恢復時一次補上 2,242 度。凍結或跳表的日子主機度數留空，備註寫明，不算差異。
PLANT_PREFIX = "F0_B1P2_"           # 空調主機房電表（磁浮、儲冰、泵浦…）
JUMP_KW = {"mag": 400, "bcu1": 500, "chu1": 1000, "main": 1500}   # 15 分鐘換算 kW 超過＝跳表
JUMP_NAME = {"mag": "磁浮 CHU-2", "bcu1": "儲冰 BCU-1", "chu1": "500RT CHU-1", "main": "全園區總表"}


def day_quality(rows, d):
    """當天空調主機房電表是否凍結、關鍵電表是否跳表 → 問題清單（空＝正常）。"""
    t0 = datetime(d.year, d.month, d.day)
    t1 = t0 + timedelta(days=1)
    day = [(t, v) for t, v in rows if t0 <= t <= t1 + timedelta(minutes=30)]
    issues = []
    if len(day) < 2:
        return issues
    first, moved, main_moved = {}, set(), False
    for _, v in day:
        for k, x in v.items():
            if not k.startswith(PLANT_PREFIX) and k != TAGS["main"]:
                continue
            if k not in first:
                first[k] = x
            elif x != first[k]:
                (moved.add(k) if k != TAGS["main"] else None)
                main_moved = main_moved or k == TAGS["main"]
    plant = [k for k in first if k.startswith(PLANT_PREFIX)]
    if plant and main_moved and not moved:
        issues.append("資料異常：空調主機房電表整天讀值不動（電表通訊中斷），主機度數暫不計")
    elif plant:
        # 一天中有連續 2 小時以上主機房電表全部不動、總表照跳（儲冰主機待機也會一直走，正常不會全停）
        last_move, prev = day[0][0], day[0][1]
        for t, v in day[1:]:
            if any(v.get(k) != prev.get(k) for k in plant if k in v and k in prev):
                last_move = t
            elif v.get(TAGS["main"]) != prev.get(TAGS["main"]) and t - last_move >= timedelta(hours=2):
                issues.append(f"資料異常：空調主機房電表 {last_move:%H:%M} 起超過 2 小時不動（電表通訊中斷），主機度數暫不計")
                break
            prev = v
    for (ta, va), (tb, vb) in zip(day, day[1:]):
        mins = (tb - ta).total_seconds() / 60
        if mins <= 0:
            continue
        for key, lim in JUMP_KW.items():
            tag = TAGS[key]
            if tag in va and tag in vb and (vb[tag] - va[tag]) / mins * 60 > lim:
                issues.append(f"資料異常：{JUMP_NAME[key]} 電表跳表 +{vb[tag] - va[tag]:.0f} 度（{ta:%H:%M}），主機度數暫不計")
    return issues


def day_kwh(rows, d):
    """當天 00:00 起第一筆到隔天 00:00 起第一筆的累積差；兩端都要在 30 分鐘內，否則 None。"""
    t0 = datetime(d.year, d.month, d.day)
    t1 = t0 + timedelta(days=1)
    out = {}
    for key, tag in TAGS.items():
        a = next(((t, v[tag]) for t, v in rows if t >= t0 and tag in v), None)
        b = next(((t, v[tag]) for t, v in rows if t >= t1 and tag in v), None)
        if not a or not b or a[0] - t0 > timedelta(minutes=30) or b[0] - t1 > timedelta(minutes=30):
            out[key] = None
            continue
        diff = b[1] - a[1]
        out[key] = round(diff, 1) if 0 <= diff <= MAX_DAY_KWH[key] else None
    return out


def load_baseline(path=BASELINE):
    with open(path, encoding="utf-8-sig") as f:
        return [{"date": r["日期"], "season": r["季節"], "T": float(r["外氣溫"]), "ac": float(r["空調主機度"])}
                for r in csv.DictReader(f)]


def baseline_match(base, seas, t):
    """同季節、外氣溫 ±1（不足 3 天放寬 ±2）的人工日 → (天數, 範圍, 平均)；不足回傳 (n, 範圍, None)。"""
    for w in (1, 2):
        xs = [b["ac"] for b in base if b["season"] == seas and abs(b["T"] - t) <= w]
        if len(xs) >= 3:
            return len(xs), w, round(statistics.mean(xs), 0)
    return len(xs), 2, None


def daytime_temp(days, getter=None):
    """{date: 08–18 時平均氣溫}；再分析還沒到的日子不會出現。"""
    getter = getter or (lambda u: json.load(urllib.request.urlopen(u, timeout=60)))
    a, b = min(days), max(days)
    j = getter(f"https://archive-api.open-meteo.com/v1/archive?latitude={LAT}&longitude={LON}"
               f"&start_date={a}&end_date={b}&hourly=temperature_2m&timezone=Asia%2FTaipei")
    acc = {}
    for ts, v in zip(j["hourly"]["time"], j["hourly"]["temperature_2m"]):
        t = datetime.fromisoformat(ts)
        if v is not None and 8 <= t.hour <= 18:
            acc.setdefault(t.date(), []).append(v)
    return {d: round(statistics.mean(v), 1) for d, v in acc.items() if len(v) == 11}


def hot_rooms(text):
    """mag_auto_YYYY-MM-DD.csv → (08–18 時 hot_share 平均 %, 最高 %)；沒資料回傳 ("", "")。"""
    xs = []
    for r in csv.DictReader(io.StringIO((text or "").lstrip("\ufeff"))):
        try:
            h = int(str(r.get("time", ""))[11:13])
            v = float(r.get("hot_share") or "")
        except ValueError:
            continue
        if 8 <= h <= 18 and 0 <= v <= 1:
            xs.append(v * 100)
    return (round(statistics.mean(xs), 1), round(max(xs), 1)) if xs else ("", "")


def build_row(d, kwh, t, auto, base, hot=("", ""), issues=()):
    seas = season(d)
    if issues:                         # 電表凍結或跳表：主機度數不可信，留空
        kwh = dict(kwh, mag=None, bcu1=None, chu1=None)
    mode = "自動" if auto else ("人工" if d < AUTO_START else "人工／未記錄")
    parts = [kwh.get(k) for k in ("mag", "bcu1", "chu1")]
    ac = round(sum(parts), 1) if None not in parts else None
    n, w, ref = baseline_match(base, seas, t)
    diff = round((ac - ref) / ref * 100, 1) if ac is not None and ref else None
    note = []
    if d.isoformat() in SPECIAL:
        diff = None
        note.append(SPECIAL[d.isoformat()])
    note.extend(issues)
    if ac is None and not issues:
        note.append("主機電表資料不足")
    if ref is None:
        note.append(f"同溫人工日不足 3 天（±2 °C 只有 {n} 天）")
    return [d.isoformat(), WK[d.weekday()], mode, seas, t,
            kwh.get("mag"), kwh.get("bcu1"), kwh.get("chu1"), ac, kwh.get("main"),
            n if ref else "", f"±{w}" if ref else "", ref if ref else "", diff if diff is not None else "",
            "；".join(note), hot[0], hot[1]]


def _creds():
    from google.oauth2.service_account import Credentials
    return Credentials.from_service_account_info(json.loads(os.environ["GOOGLE_CREDENTIALS"]), scopes=[
        "https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive.readonly"])


def main():
    import gspread
    from calendar_tw import load_calendar

    today = (datetime.utcnow() + timedelta(hours=8)).date()
    creds = _creds()
    book = gspread.authorize(creds).open_by_key(SHEET_ID)
    try:
        ws = book.worksheet(TAB)
    except gspread.WorksheetNotFound:
        ws = book.add_worksheet(TAB, rows=1000, cols=len(HEADER))
    if ws.col_count < len(HEADER):
        ws.add_cols(len(HEADER) - ws.col_count)
    if ws.row_values(1) != HEADER:
        ws.update(values=[HEADER], range_name="A1")
    col_a = ws.col_values(1)
    have = set(col_a[1:])
    hot_col = ws.col_values(len(HEADER) - 1)

    cal = load_calendar({today.year - 1, today.year})
    days = [today - timedelta(days=i) for i in range(DAYS_BACK, 0, -1)]
    days = [d for d in days if d >= AUTO_START and d.isoformat() not in have
            and d.weekday() < 5 and not cal.is_holiday(d)]
    # 已有的列若還沒有熱房間比例（例如加欄位前寫的），補上
    fix = []
    for i, ds in enumerate(col_a[1:], start=2):
        if (len(hot_col) < i or not hot_col[i - 1]) and ds >= str(today - timedelta(days=DAYS_BACK)):
            mt = fetch_circuit_files(creds, [date.fromisoformat(ds)], prefix="mag_auto_")
            hot = hot_rooms(mt[0] if mt else "")
            if hot[0] != "":
                fix.append({"range": f"P{i}:Q{i}", "values": [list(hot)]})
    if fix:
        ws.batch_update(fix)
        print(f"補熱房間比例 {len(fix)} 列")
    if not days:
        print("沒有要補的平日")
        return
    temps = daytime_temp(days)
    base = load_baseline()
    new = []
    for d in days:
        if d not in temps:
            print(f"{d} 外氣溫（再分析）還沒有，下次再補")
            continue
        texts = fetch_circuit_files(creds, [d, d + timedelta(days=1)])
        rows = sorted({t: v for text in texts for t, v in parse_wide(text)}.items())
        mt = fetch_circuit_files(creds, [d], prefix="mag_auto_")
        new.append(build_row(d, day_kwh(rows, d), temps[d], bool(mt), base, hot_rooms(mt[0] if mt else ""),
                             day_quality(rows, d)))
    if new:
        ws.append_rows(new, value_input_option="USER_ENTERED")
    print(f"新增 {len(new)} 列：{[r[0] for r in new]}")


if __name__ == "__main__":
    main()
