from datetime import date, datetime, timedelta

import ac_compare as m


def _rows(d, per_day):
    """d 00:00 到隔天 00:15，每 15 分鐘一筆，各標籤每天累積 per_day 度。"""
    out = []
    t0 = datetime(d.year, d.month, d.day)
    for i in range(98):
        t = t0 + timedelta(minutes=15 * i, seconds=20)
        out.append((t, {tag: 1000 + per_day[k] * i / 96 for k, tag in m.TAGS.items()}))
    return out


def test_day_kwh_and_row():
    d = date(2026, 11, 20)
    kwh = m.day_kwh(_rows(d, {"mag": 600, "bcu1": 30, "chu1": 1, "main": 5000}), d)
    assert kwh == {"mag": 600.0, "bcu1": 30.0, "chu1": 1.0, "main": 5000.0}
    base = [{"date": "x", "season": "非夏月", "T": t, "ac": ac} for t, ac in
            [(22.0, 200), (22.4, 300), (21.6, 400), (25.0, 900), (22.1, 1000)]]
    base[-1]["season"] = "夏月"
    row = m.build_row(d, kwh, 22.2, True, base)
    assert row[2] == "自動" and row[3] == "非夏月"
    assert row[8] == 631.0 and row[10] == 3 and row[11] == "±1" and row[12] == 300
    assert row[13] == 110.3


def test_missing_and_widen():
    d = date(2026, 7, 1)
    assert m.season(d) == "夏月" and m.season(date(2026, 10, 16)) == "非夏月"
    kwh = m.day_kwh(_rows(d, {"mag": 1, "bcu1": 1, "chu1": 1, "main": 1})[:50], d)
    assert kwh["mag"] is None
    base = [{"season": "夏月", "T": t, "ac": 100} for t in (29.0, 31.5, 28.4)]
    assert m.baseline_match(base, "夏月", 30.0) == (3, 2, 100)
    assert m.baseline_match(base[:2], "夏月", 30.0)[2] is None
    row = m.build_row(d, kwh, 30.0, False, base[:2])
    assert row[8] is None and row[13] == "" and "不足" in row[14]


def test_daytime_temp():
    days = [date(2026, 11, 10)]
    times = [f"2026-11-10T{h:02d}:00" for h in range(24)]
    j = {"hourly": {"time": times, "temperature_2m": [20.0 if 8 <= h <= 18 else 10.0 for h in range(24)]}}
    assert m.daytime_temp(days, getter=lambda u: j) == {date(2026, 11, 10): 20.0}


def test_special_day_has_no_diff():
    d = date(2026, 11, 16)
    base = [{"season": "非夏月", "T": 25.0, "ac": 500}] * 3
    row = m.build_row(d, {"mag": 600, "bcu1": 1500, "chu1": 1, "main": 7000}, 25.0, True, base)
    assert row[13] == "" and "製冰測試" in row[14]


def test_hot_rooms():
    txt = "time,mode,hot_share\n2026-11-20T07:30:00,x,0.9\n2026-11-20T09:00:00,x,0.1\n2026-11-20T15:00:00,x,0.3\n2026-11-20T17:00:00,x,\n"
    assert m.hot_rooms(txt) == (20.0, 30.0)
    assert m.hot_rooms("") == ("", "")


def _dq_rows(start, n, step_main=100.0, step_plant=1.0, freeze_from=None, jump_at=None):
    """每 15 分鐘一列；freeze_from 之後主機房電表不動；jump_at 那列磁浮一次加 2000 度。"""
    from datetime import datetime, timedelta
    out, main, mag, bcu = [], 1000.0, 5000.0, 300.0
    for i in range(n):
        t = start + timedelta(minutes=15 * i)
        if freeze_from is None or i < freeze_from:
            mag += step_plant * 10
            bcu += step_plant
        if jump_at is not None and i == jump_at:
            mag += 2000
        main += step_main
        out.append((t, {"F0_B2P2_MCB_KWH": main, "F0_B1P2_EACMP_1_CHU2_KWH": mag,
                        "F0_B1P2_ACMP_B_BCU1_KWH": bcu, "F0_B1P2_ACMP_A_CHU1_KWH": 10.0}))
    return out


def test_day_quality_normal_day_has_no_issues():
    from datetime import date, datetime
    import ac_compare
    rows = _dq_rows(datetime(2026, 11, 26), 97)
    assert ac_compare.day_quality(rows, date(2026, 11, 26)) == []


def test_day_quality_flags_frozen_plant_meters():
    from datetime import date, datetime
    import ac_compare
    rows = _dq_rows(datetime(2026, 11, 30), 97, freeze_from=35)      # 08:45 起凍結
    issues = ac_compare.day_quality(rows, date(2026, 11, 30))
    assert issues and "08:30 起超過 2 小時不動" in issues[0]
    rows = _dq_rows(datetime(2026, 12, 7), 97, freeze_from=0)
    assert "整天讀值不動" in ac_compare.day_quality(rows, date(2026, 12, 7))[0]


def test_day_quality_flags_meter_jump_and_row_is_blanked():
    from datetime import date, datetime
    import ac_compare
    d = date(2026, 12, 8)
    rows = _dq_rows(datetime(2026, 12, 8), 97, jump_at=48)
    issues = ac_compare.day_quality(rows, d)
    assert any("磁浮 CHU-2 電表跳表" in x for x in issues)
    row = ac_compare.build_row(d, ac_compare.day_kwh(rows, d), 25.0, True,
                               [{"season": "非夏月", "T": 25.0, "ac": 500.0}] * 3, issues=issues)
    assert row[5] is None and row[8] is None and row[13] == ""      # 磁浮度、合計留空，不算差異
    assert "跳表" in row[14]
