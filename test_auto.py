# -*- coding: utf-8 -*-
"""장비 없이 I-T 자동 측정을 시험한다 (요청서 9절). 저장소 폴더에서 32비트 Python으로: python test_auto.py
임시 폴더에 복사해서 돌리므로 설정과 측정 파일은 건드리지 않는다. 화면이 잠깐 뜬다."""
import csv, glob, json, os, re, shutil, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="auto_test_")
for f in glob.glob(os.path.join(HERE, "*.py")):
    shutil.copy(f, TMP)
os.chdir(TMP)
sys.path.insert(0, TMP)
import openpyxl
import it_auto as A
import pd_iv_station as D

msgs, answer = [], {}
def box(kind):
    def f(title="", text="", **k):
        msgs.append((kind, title, text))
        return next((v for k2, v in answer.items() if k2 in title), True)
    return f
for n in ("showerror", "showwarning", "showinfo", "askyesno", "askokcancel"):
    setattr(D.messagebox, n, box(n))

q = D.App(); q.dry_run.set(True); q.sample_name_var.set("TOP1_3")
q.connect_smu(); q.connect_led(); q.toggle_tl(); q.update()
# 세기 프리셋: 이름 표기가 조금 달라도 찾는지 보려고 일부러 섞는다
q.led_presets["940nm"] = {"OD1": [{"label": f"{u} uW" if u != 5 else "5uW", "percent": 3.0 + u} for u in (10, 1, 2, 5, 20, 3, 7, 14)],
                          "OD0": [{"label": "1 uW", "percent": 99.0}]}
q.tl_store.data["station_presets"] = {
    led: [{"label": f"{u} uW" if u != 25 else "25 µW", "mA": round(u * k, 3)} for u in (100, 5, 10, 25, 50, 8, 17, 40)]
    for led, k in (("625", 1.0), ("530", 1.6))}
q.led_ramp_var.set("0.5")
q.nb.select(q._it_tab); q.it_mode_sel.set("auto"); q.update()

def pump(limit=600):
    end = time.time() + limit
    def chk():
        q.quit() if not q.busy or time.time() > end else q.after(20, chk)
    q.after(20, chk); q.mainloop(); q.after(120, q.quit); q.mainloop(); assert not q.busy, "timeout"
def select(*ids):
    q.seq_cfg["checked"] = list(ids); q._auto_rebuild(keep_state=False); q.update()
def start(**k):
    n = len(msgs); q._start_it(); assert q.busy, msgs[n:]

# ================= 시작하기 전 확인 (6절): 문제를 한 번에 모두 보인다
select("check", "dual_neg", "dual_pos", "demo_pos", "demo_neg")
q._start_it(); assert not q.busy and msgs[-1][1] == "시작할 수 없습니다" and all(f"{k} nm 데모 세기를 3개" in msgs[-1][2] for k in A.DEMO_KEYS), msgs[-1]
tl, smu0, led0 = q.tl, q.smu, q.led
q.tl = q.smu = q.led = None; q._start_it(); assert all(x in msgs[-1][2] for x in ("4200이", "BioLED가", "2400이")); q.tl, q.smu, q.led = tl, smu0, led0
keep = q.led_presets["940nm"]["OD1"].pop(1); q._start_it(); assert "'1 uW' 프리셋이 없습니다" in msgs[-1][2]; q.led_presets["940nm"]["OD1"].insert(1, keep)
q.seq_cfg["demo"] = {"940": ["3 uW", "7 uW", "14 uW"], "625": ["8 uW", "17 uW", "40 uW"], "530": ["8 uW", "17 uW", "40 uW"]}
hi = q.tl_store.data["station_presets"]["625"][0]; hi["mA"] = 1200; q._start_it(); assert "상한 1000 mA" in msgs[-1][2]; hi["mA"] = 100.0

# ================= 9-1. Dry-run 46회를 요청서의 표와 비교
q._auto_rebuild(); q.update(); print("단추:", q.it_start_btn["text"]); assert "46회" in q.it_start_btn["text"] and "58분" in q.it_start_btn["text"], q.it_start_btn["text"]
counts = [(p["name"], sum(A.step_runs(s, q.seq_cfg["demo"]) for s in p["steps"])) for p in q.seq_cfg["presets"]]; print(counts)
assert counts == [("점검", 4), ("듀얼광 −1 V", 9), ("듀얼광 +1 V", 17), ("데모 +1 V", 8), ("데모 −1 V", 8)]
# 요청서의 표를 그대로 옮긴 것: (Bias, 고정, 점멸, A 세기, LED, B 세기, 한 번 더). off = 0
N, S, M = [1, 2, 5, 10, 20], [5, 10, 25, 50, 100], [5, 10, 25]
DA, DB = [3, 7, 14], [8, 17, 40]
SPEC = [(-1, "B", "A", [10], 625, [10], 0), (-1, "A", "B", [0], 530, [10], 0), (1, "B", "A", [10], 625, [10], 0), (1, "A", "B", [0], 530, [10], 0),
        (-1, "B", "A", N, 625, [0] + M, 0), (-1, "A", "B", [0], 625, S, 0), (-1, "B", "A", N, 530, M, 0), (-1, "A", "B", [0], 530, S, 0),
        (1, "dark"), (1, "A", "B", [0], 530, S, 0), (1, "A", "B", [0], 625, S, 0), (1, "B", "A", N, 625, [0] + M, 1), (1, "A", "B", [0, 2, 10], 530, S, 1), (1, "B", "A", N, 530, [0] + M, 1),
        (1, "B", "A", DA, 625, DB, 0), (1, "B", "A", N, 0, [0], 0), (1, "B", "A", DA, 530, DB, 0), (1, "B", "A", N, 0, [0], 0),
        (-1, "A", "B", [0], 625, S, 0), (-1, "B", "A", DA, 625, DB, 0), (-1, "A", "B", [0], 530, S, 0), (-1, "B", "A", DA, 530, DB, 0)]
want = []       # 측정마다 (Bias, [(A uW, B nm, B uW), ...]) — 광원이 바뀌는 순서 그대로
for row in SPEC:
    if row[1] == "dark":
        want.append((row[0], [(0, 0, 0)])); continue
    bias, fixed, _blink, a, led, b, again = row
    runs = []
    for f in (a if fixed == "A" else b):
        st = lambda x, f=f: ((f, led if x else 0, x) if fixed == "A" else (x, led if f else 0, f))
        runs.append((bias, [(0, 0, 0), st(0)] + [y for x in (b if fixed == "A" else a) for y in (st(x), st(0))] + [(0, 0, 0)]))
    want += runs + runs[:again]
assert len(want) == 46
want = [(v, [x for i, x in enumerate(w) if i == 0 or x != w[i - 1]]) for v, w in want]     # 고정광이 '끔'이면 켜는 명령이 없다
# 장비에 보낸 명령만 보고 실제 순서를 되살린다 (프로그램이 스스로 적은 기록은 쓰지 않는다)
inst, got, cur = q.tl.inst, [], {"a": 0, "b": 0.0, "v": None}
uw_a = {v["percent"]: float(re.sub(r"[^\d.]", "", v["label"])) for v in q.led_presets["940nm"]["OD1"]}
uw_b = {led: {v["mA"]: float(re.sub(r"[^\d.]", "", v["label"])) for v in ps} for led, ps in q.tl_store.data["station_presets"].items()}
def snap():
    led = 625 if cur["b"] > 0 else 530 if cur["b"] < 0 else 0
    st = (uw_a[cur["a"]] if cur["a"] else 0, led, uw_b[str(led)][round(abs(cur["b"]) * 1e3, 3)] if led else 0)
    if got and got[-1][1][-1:] != [st]:
        got[-1][1].append(st)
o_on, o_off, o_w, o_smu = q.led.turn_on, q.led.off, inst.write, q.smu._raw_send
def on(ch, pct, *a): o_on(ch, pct, *a); cur["a"] = pct; snap()
def off(ch): o_off(ch); cur["a"] = 0; snap()
def write(c):
    o_w(c)
    if c == ":OUTP OFF": cur["b"] = 0.0; snap()
def raw(c):
    m = re.fullmatch(r"VC2,([-\d.]+),.*", c)
    if m: cur["v"] = float(m.group(1))
    if c == "ME1": got.append((cur["v"], [])); snap()
    return o_smu(c)
q.led.turn_on, q.led.off, inst.write, q.smu._raw_send = on, off, write, raw
t_on = q.tl.on
def tl_on(name, amps, *a):
    r = t_on(name, amps, *a); cur["b"] = inst.lev; snap(); return r
q.tl.on = tl_on
q._it_real_interval = lambda p, r: p["interval"]        # 속도 확인용 0 V 측정은 목록에서 뺀다
n = len(msgs); t0 = time.time(); start(); assert any(m[1] == "시작 전 확인" and all(x in m[2] for x in ("소자 접촉", "OD1 필터", "현미경", "서브 LED")) for m in msgs[n:])
pump(); print(f"Dry-run 46회 {time.time() - t0:.0f}초, 받은 측정 {len(got)}회")
assert len(got) == 46
for k, (g, w) in enumerate(zip(got, want), 1):
    assert g[0] == w[0] and g[1] == w[1], (k, g, w)
assert all(x["state"] == "완료" for x in q._auto_rows) and msgs[-1][1] == "자동 측정 완료"
print("9-1 통과: 순서·Bias·광원·세기 46/46 일치")
q.led.turn_on, q.led.off, inst.write, q.smu._raw_send = o_on, o_off, o_w, o_smu; q.tl.on = t_on

# 순서 경고: + → − → +일 때만. 기본 순서는 경고하지 않는다
P = {p["id"]: p for p in A.default_presets()}
W = lambda *ids: bool(A.order_warning([P[i] for i in ids]))
assert not W("check", "dual_neg", "dual_pos", "demo_pos", "demo_neg") and W("dual_pos", "demo_neg", "demo_pos") and not W("check", "dual_pos") and not W("dual_pos", "check")

# ================= 데이터가 나오는 가짜 4200. 전압은 VC 명령을 받아야만 바뀐다
class Fake4200(D.Keithley4200):
    def __init__(s): s.dry, s.log, s.dll = False, q.log, None; s.v = 0.0; s.reject = 0; s.busy_until = 0; s.bad = False; s.cmds = []; s.used = []; s.over = s.flip = False; s.err = False
    def _raw_send(s, c):
        s.cmds.append(c); s.err = False
        m = re.fullmatch(r"VC2,([-\d.e]+),.*", c)
        if m:
            if s.reject: s.reject -= 1; s.err = True
            else: s.v = float(m.group(1))
        if c.startswith("NR"): s.n = int(c.split()[1])
        if c == "ME1": s.t0 = time.time(); s.used.append(s.v)
        if c == "ME6": s.busy_until = time.time() + .4
        if c.startswith("DO 'IA'"):
            st = "C" if s.over else "N"
            return ",".join(f"{st} {(-1 if s.flip else 1) * s.v * 1e-7 * (1 + .001 * k):.5E}" for k in range(s.n))
        if c.startswith("DO"):
            e = time.time() - s.t0; return ",".join(f"N {e * k / (s.n - 1):.5E}" for k in range(s.n))
        if c.startswith("RD"): return "N 0.0"
        return ""
    def spoll(s):
        r = (D.BIT_SYNTAX_ERR if s.err else 0) | (D.BIT_BUSY if time.time() < s.busy_until else 0); s.err = False
        return r | (0 if r else D.BIT_DATA_READY)
smu = q.smu = Fake4200(); q.led_ramp_var.set("0.02")
for p in q.seq_cfg["presets"]:      # 시간만 줄인다
    for s in p["steps"]:
        if s["mode"] == "dark": s["dark_s"] = .5
        else: s["times"] = dict(pre_s=.2, steady_s=.2, on_s=.15, off_s=.15, post_s=.2); s["ramp"] = .02
        s["interval"] = .05
dark = lambda: not q.led.lit and not inst.out and q.tl.active is None
XL = lambda: sorted(glob.glob(os.path.join(q.it_dir_var.get(), "*.xlsx")), key=os.path.getmtime)

# ---- 점검: 끝나면 표를 보이고, 사람이 정한 대로 계속하거나 멈춘다
seen = []; real_ask = D.messagebox.askyesno
def ask(title, text="", **k):
    if "점검" not in title: return real_ask(title, text, **k)
    seen.append((text, k.get("default"))); return ask.go
ask.go = False; D.messagebox.askyesno = ask
select("check", "dual_neg"); start(); pump(60)
assert len(seen) == 1 and XL()[-1] in seen[0][0] and seen[0][1] == "no" and q._auto_rows[4]["state"] == "대기" and q._auto_from == 4
assert q.it_session.sample_name == "TOP1_3_check" and "점검" in XL()[-1] and len(q.it_session.traces) == 4
start(); pump(60); assert all(x["state"] == "완료" for x in q._auto_rows) and q.it_session.sample_name == "TOP1_3" and len(q.it_session.traces) == 9; print("점검 뒤 '아니요' → 멈춤, 다시 시작 → 다음 프리셋부터")
ask.go = True; select("check", "dual_neg"); start(); pump(60); assert len(seen) == 2 and all(x["state"] == "완료" for x in q._auto_rows); print("점검 뒤 '예' → 이어서 측정")
select("check"); start(); pump(60); assert len(seen) == 2; print("점검만 고르면 묻지 않음")

# ---- 9-2. 중단 / BioLED 오류 / 2400 끊김: 두 광원이 꺼지고 0 V, 다음 단계로 가지 않음
def fail_case(name, arm, disarm, state):
    select("dual_pos"); q._auto_set_from(3); smu.cmds.clear(); smu.used.clear(); start(); arm(); pump(60); on_after = dark(); disarm()
    st = [x["state"] for x in q._auto_rows]; print(f"9-2 {name}: 상태 {st[3]}, 광원 꺼짐 {on_after}, 마지막 전압 {smu.v:g} V, 뒤 단계 {st[4:]}")
    assert on_after and st[3] == state and st[4:] == ["대기", "대기"] and smu.v == 0 and smu.used[-1] == 0 and q._auto_from == 3
fail_case("중단", lambda: q.after(700, q._abort_evt.set), lambda: None, "중단")
def led_break():
    c = [0]
    def bad(*a):
        c[0] += 1
        if c[0] == 3: raise RuntimeError("BioLED USB 끊김")
        return o_on(*a)
    q.led.turn_on = bad
fail_case("BioLED 오류", led_break, lambda: setattr(q.led, "turn_on", o_on), "실패")
def gpib_break():
    o = q.tl.read; c = [0]
    def bad():
        c[0] += 1
        if c[0] == 4: raise IOError("GPIB timeout")
        return o()
    q.tl.read = bad
def fix(): q.tl.__dict__.pop("read", None)
fail_case("2400 읽기 오류", gpib_break, fix, "실패")
# 2400 연결이 완전히 끊긴 경우: 끌 수 없다는 것을 알리고 A는 끈다
def gone(c): raise IOError("GPIB 연결 끊김")
def cut():
    def go(): inst.write = gone; inst.query = gone
    q.after(900, go)
o_q = inst.query; select("dual_pos"); q._auto_set_from(3); n = len(msgs); start(); cut(); pump(60)
assert not q.led.lit and any("광원을 끄지 못했습니다" in m[1] and "OUTPUT" in m[2] for m in msgs[n:]) and [x["state"] for x in q._auto_rows][4:] == ["대기", "대기"]
print("9-2 2400 완전 끊김: A 꺼짐, '직접 꺼 주세요' 안내, 다음 단계로 가지 않음"); inst.write, inst.query = o_w, o_q; q.tl.off(); assert dark()

# ---- 이어서 재기: 멈춘 단계부터, 같은 세션에, 이미 잰 것은 그대로
select("dual_neg"); start(); q.after(100, q._auto_stop_after); pump(60)
sess = q.it_session; first = {t["csv_path"]: open(t["csv_path"]).read() for t in sess.traces}; assert len(first) == 4 and q._auto_from == 1 and q._auto_rows[0]["state"] == "완료" and "중단" in XL()[-1]
start(); pump(60); assert q.it_session is sess and len(sess.traces) == 9 and all(open(k).read() == v for k, v in first.items()); print("이어서 재기: 4회 → 9회, 앞 파일 그대로")
assert [t["info"]["auto_step"] for t in sess.traces] == [1] * 4 + [2] + [3] * 3 + [4]

# ---- 9-3. 중단 뒤 다시 시작: 4200이 첫 전압 명령을 거부해도 설정한 Bias로 잰다
q.nb.select(q._it_tab); select("dual_neg"); start(); q.after(600, q._abort_evt.set); pump(60)
select("dual_pos"); q._auto_set_from(1); q._auto_rows[2]["on"] = False; q._auto_rows[3]["on"] = q._auto_rows[4]["on"] = q._auto_rows[5]["on"] = False
smu.v = -1.0; smu.used.clear(); smu.reject = 2; start(); pump(60)
t = q.it_session.traces[-1]; print("9-3 VC 2번 거부:", "잰 전압", smu.used, "기록", t["info"]["bias_V"]); assert smu.used[-1] == 1 == t["info"]["bias_V"] and t["data"][5][1] > 0
smu.v = -1.0; smu.used.clear(); smu.reject = 99; q._auto_set_from(1); start(); pump(60); assert "전압 설정" in msgs[-1][2] and not smu.used and dark(); smu.reject = 0; print("9-3 계속 거부: 재지 않고 멈춤")

# ---- 7절: Range 초과는 표시하고 계속
smu.over = True; select("check"); start(); pump(60); smu.over = False
assert all(x["state"] == "완료" for x in q._auto_rows) and "Range 초과" in msgs[-1][2] and len(q.it_session.traces) == 4; print("7절: Range 초과 → 표시하고 계속")

# ---- 9-4. 데모 사본에 세기가 남지 않는지
n0 = len(XL()); select("demo_pos", "demo_neg"); start(); pump(120); new = XL()[n0:]; print("파일:", [os.path.basename(x) for x in new])
blind = [x for x in new if x.endswith("_blind.xlsx")]; full = [x for x in new if x not in blind]; assert len(blind) == len(full) == 2 and all("TOP1_3_demo" in x and "데모" in x for x in new)
secret_txt = {str(u) for u in ("3 uW", "7 uW", "14 uW", "8 uW", "17 uW", "40 uW")}
secret_num = {6.0, 10.0, 17.0} | {round(u * k, 3) for u in DB for k in (1.0, 1.6)}
for fb, ff in zip(blind, full):
    b, f = openpyxl.load_workbook(fb), openpyxl.load_workbook(ff); H = [c.value for c in f["Summary"][1]]
    assert [c.value for c in b["Summary"][1]] == H and b.sheetnames == f.sheetnames
    for k in range(1, 9):
        sb, sf = [c.value for c in b["Summary"][k + 1]], [c.value for c in f["Summary"][k + 1]]
        eb, ef = [[c.value for c in r[4:]] for r in b[f"IT{k}"]], [[c.value for c in r[4:]] for r in f[f"IT{k}"]]
        demo = k not in ((4, 8) if "+1" in ff else (1, 5))
        assert [r[:3] for r in ([c.value for c in x] for x in b[f"IT{k}"])] == [r[:3] for r in ([c.value for c in x] for x in f[f"IT{k}"])]      # 전류는 같다
        if not demo: assert sb == sf and eb == ef; continue
        cells = [v for r in eb[1:] for v in r[1:] if v is not None] + [v for h, v in zip(H, sb) if v is not None and h not in ("Interval (s)", "Step", "LED ramp (s)", "Bias (V)")]
        assert not [v for v in cells if isinstance(v, (int, float)) and round(v, 3) in secret_num and v not in (0, 1)], cells
        assert not [v for v in cells if isinstance(v, str) and any(x in v for x in secret_txt)], cells
        for h in ("Label", "Presets", "B set (mA)", "B hole power (uW)", "B preset"): assert sb[H.index(h)] is None
        for h in ("Start time", "Bias (V)", "Wavelength", "B LED (nm)", "Measurement preset", "Step"): assert sb[H.index(h)] == sf[H.index(h)] not in (None, "")
        assert [(r[0], r[8], r[9]) for r in eb] == [(r[0], r[8], r[9]) for r in ef] and any(r[8] for r in eb[1:])
    meta = openpyxl.load_workbook(fb).properties; assert not (meta.title or meta.description)
print("9-4 통과: 데모 단계의 세기·라벨 없음, 기준 단계와 시각·A/B on·Bias·파장은 원본과 같음")
s = [c.value for c in openpyxl.load_workbook(full[0])["Summary"][2]]; assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", s[H.index("Start time")]) and s[H.index("Measurement preset")] == "데모 +1 V" and s[H.index("Step")] == 1

# ---- 손으로 재기: 자동 측정이 만든 세션에 섞이지 않고, 시작 시각이 남는다
a_sess = q.it_session; q.it_mode_sel.set("dark"); q.it_dark_only_var.set("0.5"); q.it_interval_var.set("0.05"); q.it_range_var.set("10uA"); q.it_bias_var.set("-1"); q._start_it(); pump(30)
t = q.it_session.traces[-1]; assert q.it_session is not a_sess and len(q.it_session.traces) == 1 and t["info"]["started_at"] and "auto_preset" not in t["info"]

# ---- 프리셋 관리: 화면 설정을 단계로 넣고, 되불러오면 같은 단계가 된다
step = A.default_presets()[2]["steps"][4]; q._auto_step_to_screen(step); q.update(); back = q._auto_step_from_screen()
assert {k: v for k, v in back.items() if k not in ("title", "a", "b")} == {k: v for k, v in step.items() if k not in ("title", "a", "b")}, (back, step)
assert [A.level_key(x) for x in back["a"]] == [A.level_key(x) for x in step["a"]] and [A.level_key(x) for x in back["b"]] == [A.level_key(x) for x in step["b"]]
q.led_presets["940nm"]["OD1"].append({"label": "30 uW", "percent": 60.0}); p, bad = q._auto_step_params(back, q.seq_cfg["demo"]); assert not bad and len(p["runs"]) == 4       # 나중에 추가한 세기가 섞이지 않는다
q.wl_var.set(D.WL_DISPLAY["940nm"]); q.od_var.set("OD1"); k = [x["label"] for x in q.led_presets["940nm"]["OD1"]].index("2 uW"); q.pct_combo.current(k); q.live_pct_var.set(5.5); q.update_led_preset()
p, _ = q._auto_step_params(back, q.seq_cfg["demo"]); assert p["runs"][1]["presets"][0]["percent"] == 5.5       # '값만 수정'을 따라간다
q._auto_save(); cfg = A.clean_config(json.load(open(A.FILE, encoding="utf-8"))); assert cfg == q.seq_cfg and A.clean_config({"presets": []})["demo"] == A.default_config()["demo"]
q.destroy(); print("ALL OK")
