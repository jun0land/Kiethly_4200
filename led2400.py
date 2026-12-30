# -*- coding: utf-8 -*-
"""Keithley 2400으로 Thorlabs LED 두 개(625 nm / 530 nm)를 정전류 구동하는 모듈.

현재 배선 기준: 2400 HI = 625 BNC, LO = 530 BNC
    + 전류 -> 625 nm 점등,  - 전류 -> 530 nm 점등  (동시 점등 불가)

    from led2400 import LED2400, Store
    store = Store("led_calibration.json")
    with LED2400(store) as led:                # 블록을 벗어나면 항상 OFF
        led.on_preset("625_1mW")               # 저장한 프리셋
        ...                                    # 여기서 4200 측정
        led.off()
        with led.lit("530", 0.010, settle=5):  # 10 mA로 켜고 5초 안정화
            ...

pyvisa 외의 외부 패키지를 쓰지 않으므로 32비트 Python에서도 동작한다.
"""
import atexit
import json
import os
import sys
import threading
import time
from contextlib import contextmanager

# 어떤 설정 파일로도 넘을 수 없는 상한 (두 LED의 정격이자 2400의 1 A 레인지).
ABS_MAX_A = 1.0
ABS_MAX_V = 10.0        # 사용자가 허용했을 때의 전압 상한 (LED가 빠졌을 때 21 V까지 오르지 않게 둔다)

DEFAULT_LEDS = {
    # polarity: 전류 부호, max_a: 제품 정격 Max Current (CW), compliance_v: 이 전압을 넘으려면 사용자에게 묻는다
    # 정격 출처: thorlabs.com/mounted-leds  M625L4 = 1000 mA, 2.5 V / M530L4 = 1000 mA, 3.6 V
    # 실제로 점등을 확인한 범위는 625: 100 mA, 530: 20 mA까지다.
    "625": {"polarity": +1, "max_a": 1.0, "compliance_v": 4.0},
    "530": {"polarity": -1, "max_a": 1.0, "compliance_v": 4.0},
}
OLD_MAX_A = {"625": 0.100, "530": 0.020}    # 예전 기본 상한 (설정 파일 변환용)
# 배선별 극성. shared: HI = 625, LO = 530 (지금 배선). single: LED를 하나씩 심선 = HI, 쉴드 = LO.
WIRING = {"shared": {"625": +1, "530": -1}, "single": {"625": +1, "530": +1}}


class LEDError(RuntimeError):
    pass


class VoltageLimit(LEDError):
    """설정 전류를 흘리려면 전압 제한을 넘어야 한다. over_ok에 넣으면 ABS_MAX_V까지 허용한다."""


# ---------------------------------------------------------------- 교정·프리셋
class Store:
    """LED 설정, 교정점, 프리셋을 JSON 파일 하나에 저장한다."""

    def __init__(self, path="led_calibration.json"):
        self.path = path
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
            # 예전 기본 상한이 저장된 설정 파일은 정격으로 한 번만 바꾼다.
            # 그 뒤에 직접 낮춘 값은 건드리지 않는다.
            if self.data.get("limits") != "spec":
                for name, old in OLD_MAX_A.items():
                    led = self.data.get("leds", {}).get(name)
                    if led and led.get("max_a") == old:
                        led["max_a"] = DEFAULT_LEDS[name]["max_a"]
                self.data["limits"] = "spec"
        else:
            self.data = {"leds": json.loads(json.dumps(DEFAULT_LEDS)),
                         "calibration": {}, "presets": {}, "limits": "spec"}

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def led(self, name):
        try:
            return self.data["leds"][name]
        except KeyError:
            raise LEDError("등록되지 않은 LED: %s" % name)

    def set_calibration(self, name, points, unit, note=""):
        """points: [(전류 A, 파워미터 값), ...]  전류는 부호 없이 크기로 적는다."""
        self.led(name)
        pts = sorted((float(a), float(p)) for a, p in points)
        if len(pts) < 2:
            raise LEDError("교정점이 2개 이상 필요합니다.")
        for (a0, p0), (a1, p1) in zip(pts, pts[1:]):
            if a1 <= a0:
                raise LEDError("같은 전류가 두 번 들어 있습니다: %g mA" % (a1 * 1e3))
            if p1 <= p0:
                raise LEDError("전류가 늘었는데 광량이 늘지 않았습니다 (%g -> %g mA). "
                               "값을 다시 확인하세요." % (a0 * 1e3, a1 * 1e3))
        self.data["calibration"][name] = {
            "unit": unit, "note": note, "points": [list(p) for p in pts],
            "date": time.strftime("%Y-%m-%d %H:%M")}
        self.save()

    def current_for(self, name, power):
        """목표 광량에 필요한 전류(A). 교정 범위 밖은 추정하지 않고 거부한다."""
        return self._interp(name, float(power), 1, 0)

    def power_for(self, name, current):
        return self._interp(name, abs(float(current)), 0, 1)

    def _interp(self, name, x, ix, iy):
        cal = self.data["calibration"].get(name)
        if not cal:
            raise LEDError("%s nm 교정 데이터가 없습니다." % name)
        pts = cal["points"]
        lo, hi = pts[0][ix], pts[-1][ix]
        if not lo <= x <= hi:
            raise LEDError("교정 범위(%g ~ %g) 밖의 값입니다: %g" % (lo, hi, x))
        for p, q in zip(pts, pts[1:]):
            if x <= q[ix]:
                return p[iy] + (q[iy] - p[iy]) * (x - p[ix]) / (q[ix] - p[ix])

    def add_preset(self, title, led, power=None, current=None):
        """광량(power) 또는 전류 크기(current, A)로 프리셋을 저장한다.
        광량 프리셋은 켤 때마다 최신 교정값으로 전류를 다시 계산한다."""
        if not title:
            raise LEDError("프리셋 이름이 필요합니다.")
        if (power is None) == (current is None):
            raise LEDError("광량과 전류 중 하나만 지정하세요.")
        amps = self.current_for(led, power) if current is None else abs(float(current))
        check_current(self.led(led), amps)
        self.data["presets"][title] = {"led": led, "power": power, "current": current}
        self.save()

    def resolve(self, title):
        try:
            p = self.data["presets"][title]
        except KeyError:
            raise LEDError("없는 프리셋: %s" % title)
        if p["power"] is not None:
            return p["led"], self.current_for(p["led"], p["power"])
        return p["led"], p["current"]


def check_current(cfg, amps):
    limit = min(cfg["max_a"], ABS_MAX_A)
    if not 0 < amps <= limit * (1 + 1e-9):
        raise LEDError("허용 전류는 0 초과 %g mA 이하입니다 (요청 %g mA)."
                       % (limit * 1e3, amps * 1e3))


# ---------------------------------------------------------------- 장비 제어
class LED2400:
    def __init__(self, store=None, resource=None, simulate=False):
        self.store = store or Store()
        self.active = None          # 켜져 있는 LED 이름
        self._amps = 0.0            # 지금 설정된 전류 크기
        self.over_ok = set()        # compliance_v를 넘겨도 된다고 사용자가 허용한 LED
        self.last = None            # 켠 뒤 마지막으로 되읽은 (전압, 전류). 화면 표시용
        self._rm = None
        self._lock = threading.RLock()   # 측정 스레드와 화면 스레드가 함께 쓴다
        if simulate:
            self.inst, self.resource = _Sim(), "SIMULATION"
        else:
            self._open(resource)
        try:
            self.idn = self.inst.query("*IDN?").strip()
            if "MODEL 24" not in self.idn.upper():
                raise LEDError("Keithley 2400 계열이 아닙니다: %s" % self.idn)
            self._setup()
        except Exception:
            self._close_io()
            raise
        atexit.register(self.close)

    def _open(self, resource):
        try:
            import pyvisa
        except ImportError:
            raise LEDError("pyvisa가 없습니다. 측정 프로그램과 같은 Python에 "
                           "설치하세요: \n\"%s\" -m pip install pyvisa" % sys.executable)
        try:
            self._rm = pyvisa.ResourceManager()
        except Exception as e:
            raise LEDError("VISA 드라이버를 찾지 못했습니다. NI-VISA와 NI-488.2를 "
                           "설치하세요. (%s)" % e)
        # 다른 COM/LAN 장비를 건드리지 않도록 GPIB 장비만 찾는다.
        names = [resource] if resource else list(self._rm.list_resources("GPIB?*INSTR"))
        errors = []
        for n in names:
            inst = None
            try:
                inst = self._rm.open_resource(n)
                inst.timeout = 5000
                inst.read_termination = inst.write_termination = "\n"
                if "MODEL 24" in inst.query("*IDN?").upper():
                    self.inst, self.resource = inst, n
                    return
                errors.append("%s: 2400 아님" % n)
            except Exception as e:
                errors.append("%s: %s" % (n, e))
            if inst is not None:
                inst.close()
        self._rm.close()
        raise LEDError("2400을 찾지 못했습니다. GPIB 케이블, 전원, 다른 프로그램의 "
                       "점유 여부를 확인하세요. %s" % "; ".join(errors))

    def _w(self, cmd):
        self.inst.write(cmd)

    def _check(self):
        """장비 오류를 모두 읽어 하나라도 있으면 예외를 낸다."""
        errs = []
        for _ in range(10):
            e = self.inst.query(":SYST:ERR?").strip()
            if e.lstrip("+").startswith("0"):
                break
            errs.append(e)
        if errs:
            raise LEDError("2400 오류: " + "; ".join(errs))

    def _setup(self):
        for c in ("*CLS", "*RST",                       # *RST는 출력을 끈다
                  ":SYST:BEEP:STAT OFF",
                  ":ROUT:TERM FRON", ":SYST:RSEN OFF",  # 앞 단자, 2선식
                  ":SOUR:FUNC CURR", ":SOUR:CURR:MODE FIX",
                  ":SOUR:CURR:LEV 0",
                  ":SENS:FUNC:CONC ON", ":SENS:FUNC 'VOLT','CURR'",
                  ":SENS:VOLT:NPLC 1", ":FORM:ELEM VOLT,CURR"):
            self._w(c)
        self._check()

    # -- 켜기 / 끄기
    def on(self, name, amps, ramp_s=0.0, should_abort=None):
        """name LED를 amps(크기, A)로 켠다. 부호는 LED 설정이 정한다.
        꺼져 있던 LED는 ramp_s초에 걸쳐 올린다. (전압, 전류)를 돌려준다."""
        cfg = self.store.led(name)
        amps = float(amps)
        check_current(cfg, amps)
        volts = float(cfg["compliance_v"])
        if not 0 < volts <= ABS_MAX_V:
            raise LEDError("전압 제한은 %g V 이하여야 합니다." % ABS_MAX_V)
        if name in self.over_ok:
            volts = ABS_MAX_V
        # 전류를 담는 가장 작은 레인지를 쓴다. 1 A 레인지에 고정하면 수 mA가 부정확하다.
        rang = ":SOUR:CURR:RANG %g" % amps
        with self._lock:
            if self.active != name:
                self.off()          # 극성이 바뀔 때는 반드시 끄고 전환
            try:
                lower = self.active is not None and amps < self._amps
                if not lower:
                    self._w(rang)           # 올릴 때는 레인지를 먼저 넓힌다
                if self.active is None:
                    self._w(":SENS:VOLT:PROT %g" % volts)
                    self._w(":SENS:VOLT:RANG %g" % volts)
                    self._check()
                    self._w(":OUTP ON")     # 0 mA에서 켠 뒤 올린다
                    self.active = name
                    t0 = time.time()
                    while ramp_s > 0 and time.time() - t0 < ramp_s:
                        if should_abort is not None and should_abort():
                            self.off()
                            return None
                        frac = (time.time() - t0) / ramp_s
                        self._w(":SOUR:CURR:LEV %.6g" % (cfg["polarity"] * amps * frac))
                        time.sleep(0.02)
                self._w(":SOUR:CURR:LEV %.6g" % (cfg["polarity"] * amps))
                if lower:
                    self._w(rang)           # 내릴 때는 전류를 먼저 줄인다
                self._amps = amps
                self._check()
                v, i, tripped = self.read()
                if tripped or abs(v) >= 0.98 * volts:
                    raise VoltageLimit("%g mA를 흘리려면 %g V가 넘는 전압이 필요합니다 "
                                       "(지금 %.3f V, %.4f mA)."
                                       % (amps * 1e3, volts, abs(v), abs(i) * 1e3))
                if not self.matches(i, amps):
                    raise LEDError("설정한 전류가 흐르지 않습니다 (%.3f V, %.4f mA). "
                                   "배선을 확인하세요." % (v, i * 1e3))
                self._note_ok(name, amps, abs(v) <= float(cfg["compliance_v"]))
            except Exception:
                self.off()
                raise
        return v, i

    def _note_ok(self, name, amps, ok):
        """전압 제한 안에서 켜 본 최대 전류(mA)를 배선별로 적어 둔다. 자동 측정 전에 전압 질문이
        필요한지 판단하는 데만 쓴다. 저장하지 못해도 측정에는 영향이 없다."""
        box = self.store.data.setdefault("v_ok_mA", {}).setdefault(
            self.store.data.get("wiring", "shared"), {})
        if ok and amps * 1e3 > box.get(name, 0) * 1.0001:
            box[name] = round(amps * 1e3, 4)
            try:
                self.store.save()
            except OSError:
                pass

    @staticmethod
    def matches(measured, amps):
        return abs(abs(measured) - amps) <= max(0.02 * amps, 5e-5)

    def on_power(self, name, power):
        return self.on(name, self.store.current_for(name, power))

    def on_preset(self, title):
        return self.on(*self.store.resolve(title))

    def read(self):
        """(전압 V, 전류 A, 전압 제한 도달 여부). 켜져 있을 때만 호출한다."""
        with self._lock:
            if self.active is None:
                raise LEDError("출력이 꺼져 있습니다.")
            v, i = (float(x) for x in self.inst.query(":READ?").split(",")[:2])
            trip = self.inst.query(":SENS:VOLT:PROT:TRIP?").strip() == "1"
            self.last = (v, i)
            return v, i, trip

    def off(self):
        with self._lock:
            if self.inst is None:       # 이미 해제됨 (해제할 때 껐다)
                return
            self._w(":OUTP OFF")
            self._w(":SOUR:CURR:LEV 0")
            self.active = self.last = None

    @contextmanager
    def lit(self, name, amps, settle=0.0):
        """with 블록 동안만 켠다. 측정 중 오류가 나도 반드시 끈다."""
        self.on(name, amps)
        try:
            time.sleep(settle)
            yield self
        finally:
            self.off()

    # -- 종료
    def _close_io(self):
        for o in (getattr(self, "inst", None), self._rm):
            try:
                if o is not None:
                    o.close()
            except Exception:
                pass
        self.inst = self._rm = None

    def close(self):
        if getattr(self, "inst", None) is None:
            return
        atexit.unregister(self.close)
        with self._lock:
            try:
                self.off()
            finally:
                self._close_io()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class _Sim:
    """장비 없이 화면과 로직을 시험하기 위한 가짜 2400."""

    def __init__(self):
        self.lev, self.out, self.prot, self.log = 0.0, False, 21.0, []
        self.rang, self.err = 1e-4, False

    def _solve(self):
        if not self.out or self.lev == 0:
            return 0.0, 0.0, False
        import math
        s, a = (1 if self.lev > 0 else -1), abs(self.lev)
        base = 2.40 if s > 0 else 2.85      # 실측에 맞춘 근사
        v = base + 0.065 * math.log(a / 0.001) + 3.0 * a
        if v > self.prot:
            return s * self.prot, s * 1e-6, True
        return s * v, s * a, False

    def write(self, c):
        self.log.append(c)
        if c.startswith(":SOUR:CURR:LEV"):
            self.lev = float(c.split()[1])
            self.err |= abs(self.lev) > self.rang * 1.05
        elif c.startswith(":SOUR:CURR:RANG "):
            a = abs(float(c.split()[1]))
            self.rang = next(r for r in (1e-6, 1e-5, 1e-4, 1e-3, 1e-2, 0.1, 1.0) if a <= r * 1.05)
            self.err |= abs(self.lev) > self.rang * 1.05
        elif c.startswith(":SENS:VOLT:PROT "):
            self.prot = float(c.split()[1])
        elif c == "*RST":
            self.lev, self.out = 0.0, False
        elif c.startswith(":OUTP"):
            self.out = c.endswith("ON")

    def query(self, c):
        self.log.append(c)
        if c == "*IDN?":
            return "KEITHLEY INSTRUMENTS INC.,MODEL 2400,SIM,C30"
        if c == ":SYST:ERR?":
            err, self.err = self.err, False
            return '-222,"Parameter data out of range"' if err else '0,"No error"'
        v, i, t = self._solve()
        return ("1" if t else "0") if "TRIP" in c else "%E,%E" % (v, i)

    def close(self):
        self.log.append("CLOSE")
