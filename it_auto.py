# -*- coding: utf-8 -*-
"""I-T 측정 프리셋(여러 단계를 순서대로 담은 목록)의 정의와 계산. 화면과 장비는 다루지 않는다.

단계(step) 하나의 내용:
    mode    "dual" 또는 "dark"
    bias    [V, ...]
    role    고정광 "A" / "B"          (dual)
    wl, od  광원 A 파장 키와 OD        (dual)
    b_led   "625" / "530"             (dual)
    a, b    세기 프리셋 '이름' 목록. "off" = 끔, "@demo" = 데모 세기 3개로 바뀜
    times, interval, range, ramp, repeat, dark_s
세기를 % / mA가 아니라 이름으로 적으므로, 파워미터로 다시 맞추면 자동으로 따라간다."""
import copy
import re

FILE = "it_sequences.json"
OFF, DEMO = "off", "@demo"
A_WL, A_OD = "940nm", "OD1"
BASE_A = ["1 uW", "2 uW", "5 uW", "10 uW", "20 uW"]            # 940 기준 세기
SINGLE_B = ["5 uW", "10 uW", "25 uW", "50 uW", "100 uW"]       # 625·530 단독 세기
MIX_B = ["5 uW", "10 uW", "25 uW"]
TIMES = {"pre_s": 10, "steady_s": 10, "on_s": 5, "off_s": 5, "post_s": 10}
DEMO_KEYS = ("940", "625", "530")


def _dual(title, bias, role, a, led, b, repeat=False):
    return {"mode": "dual", "title": title, "bias": [bias], "role": role, "wl": A_WL, "od": A_OD,
            "a": list(a), "b_led": led, "b": list(b), "times": dict(TIMES), "interval": 0.1,
            "range": "10uA", "ramp": 0.5, "repeat": repeat}


def _dark(bias, sec):
    return {"mode": "dark", "title": f"다크만 {sec:g}초", "bias": [bias], "dark_s": sec,
            "interval": 0.1, "range": "10uA"}


def default_presets():
    demo = [DEMO]
    return [
        {"id": "check", "name": "점검", "suffix": "_check", "review": True, "steps": [
            _dual("940 + 625", -1, "B", ["10 uW"], "625", ["10 uW"]),
            _dual("530 단독", -1, "A", [OFF], "530", ["10 uW"]),
            _dual("940 + 625", 1, "B", ["10 uW"], "625", ["10 uW"]),
            _dual("530 단독", 1, "A", [OFF], "530", ["10 uW"])]},
        {"id": "dual_neg", "name": "듀얼광 −1 V", "suffix": "", "review": False, "steps": [
            _dual("940 + 625", -1, "B", BASE_A, "625", [OFF] + MIX_B),
            _dual("625 단독", -1, "A", [OFF], "625", SINGLE_B),
            _dual("940 + 530", -1, "B", BASE_A, "530", MIX_B),
            _dual("530 단독", -1, "A", [OFF], "530", SINGLE_B)]},
        {"id": "dual_pos", "name": "듀얼광 +1 V", "suffix": "", "review": False, "steps": [
            _dark(1, 60),
            _dual("530 단독", 1, "A", [OFF], "530", SINGLE_B),
            _dual("625 단독", 1, "A", [OFF], "625", SINGLE_B),
            _dual("940 + 625", 1, "B", BASE_A, "625", [OFF] + MIX_B, True),
            _dual("530 억제 확인", 1, "A", [OFF, "2 uW", "10 uW"], "530", SINGLE_B, True),
            _dual("940 + 530", 1, "B", BASE_A, "530", [OFF] + MIX_B, True)]},
        {"id": "demo_pos", "name": "데모 +1 V", "suffix": "_demo", "review": False, "steps": [
            _dual("데모 940 + 625", 1, "B", demo, "625", demo),
            _dual("기준 940", 1, "B", BASE_A, "625", [OFF]),
            _dual("데모 940 + 530", 1, "B", demo, "530", demo),
            _dual("기준 940", 1, "B", BASE_A, "530", [OFF])]},
        {"id": "demo_neg", "name": "데모 −1 V", "suffix": "_demo", "review": False, "steps": [
            _dual("기준 625", -1, "A", [OFF], "625", SINGLE_B),
            _dual("데모 940 + 625", -1, "B", demo, "625", demo),
            _dual("기준 530", -1, "A", [OFF], "530", SINGLE_B),
            _dual("데모 940 + 530", -1, "B", demo, "530", demo)]},
    ]


def default_config():
    return {"v": 1, "presets": default_presets(), "checked": ["check"],
            "demo": {k: ["", "", ""] for k in DEMO_KEYS}}


def clean_config(cfg):
    """저장된 설정에서 빠진 항목을 기본값으로 채운다."""
    base = default_config()
    if not isinstance(cfg, dict) or not isinstance(cfg.get("presets"), list):
        return base
    out = {**base, **cfg}
    out["demo"] = {k: (list(out["demo"].get(k) or []) + [""] * 3)[:3] for k in DEMO_KEYS}
    return out


def is_blind(step):
    """데모 세기를 쓰는 단계인가 (세기를 비운 사본에서 가릴 대상)."""
    return DEMO in step.get("a", []) or DEMO in step.get("b", [])


def level_key(label):
    """'5 uW', '5uW', '5 µW', '0.005 mW'를 같은 세기로 본다. 숫자가 아니면 이름 그대로."""
    m = re.fullmatch(r"([\d.]+)\s*([unm]?)w", str(label).strip().lower().replace("µ", "u").replace("μ", "u"))
    try:
        return round(float(m.group(1)) * {"n": 1e-3, "u": 1.0, "m": 1e3, "": 1e6}[m.group(2)], 9)
    except (AttributeError, ValueError):
        return str(label).strip().lower()


def expand(names, demo, where):
    """'@demo'를 데모 세기로 바꾼다. (이름 목록, 문제 목록)"""
    out, bad = [], []
    for n in names:
        if n != DEMO:
            out.append(n)
            continue
        picked = [x for x in demo.get(where, []) if x]
        if len(picked) < 3:
            bad.append(f"{where} nm 데모 세기를 3개 모두 정하세요 (지금 {len(picked)}개)")
        out += picked
    return out, bad


def find_level(name, presets, where):
    """세기 프리셋 목록에서 이름이 같은 것을 찾는다. (프리셋, 문제)"""
    hit = [q for q in presets if q["label"] == name] or [
        q for q in presets if level_key(q["label"]) == level_key(name)]
    if not hit:
        return None, f"{where}에 '{name}' 프리셋이 없습니다"
    if len(hit) > 1:
        return None, f"{where}에 '{name}' 프리셋이 {len(hit)}개라 어느 것인지 알 수 없습니다"
    return hit[0], None


def step_runs(step, demo):
    """이 단계의 측정 횟수."""
    if step["mode"] == "dark":
        return len(step["bias"])
    where = step["wl"][:-2] if step["role"] == "A" else step["b_led"]
    names, _ = expand(step["a"] if step["role"] == "A" else step["b"], {k: ["x"] * 3 for k in demo}, where)
    return len(step["bias"]) * len(names) + bool(step.get("repeat"))


def step_seconds(step, demo, extra_s):
    """이 단계의 예상 시간(초)."""
    if step["mode"] == "dark":
        one = step["dark_s"]
    else:
        where = step["b_led"] if step["role"] == "A" else step["wl"][:-2]
        names, _ = expand(step["b"] if step["role"] == "A" else step["a"], {k: ["x"] * 3 for k in demo}, where)
        t = step["times"]
        one = t["pre_s"] + t["steady_s"] + len(names) * (t["on_s"] + t["off_s"]) + t["post_s"]
    return step_runs(step, demo) * (one + extra_s)


def order_warning(presets):
    """+1 V 뒤에 −1 V, 그 뒤에 다시 +1 V가 오면 알린다. 점검은 예외다."""
    seen = []           # [(부호, 프리셋 이름)], 부호가 바뀔 때만 더한다
    for p in presets:
        if p.get("review"):
            continue
        for b in (b for s in p["steps"] for b in s["bias"] if b):
            if not seen or (b > 0) != (seen[-1][0] > 0):
                seen.append((b, p["name"]))
    for (x, a), (_y, b), (_z, c) in zip(seen, seen[1:], seen[2:]):
        if x > 0:
            return (f"+1 V('{a}') 뒤에 −1 V('{b}'), 그 뒤에 다시 +1 V('{c}')가 옵니다. −1 V로 돌아가면 "
                    "940 nm 전류가 크게 떨어졌다가 다시 커집니다.")
    return ""


# ---------------------------------------------------------------- Range 확인
def check_trace(data):
    """Range를 넘은 것으로 보이면 표시할 글자, 아니면 빈 글자."""
    over = sum(1 for d in data if len(d) > 2 and d[2] and d[2] != "N")
    return f"Range 초과 의심 {over}점" if over else ""


def new_id(presets):
    used = {p["id"] for p in presets}
    n = 1
    while f"user{n}" in used:
        n += 1
    return f"user{n}"


def duplicate(preset, presets, name):
    p = copy.deepcopy(preset)
    p.update(id=new_id(presets), name=name)
    return p
