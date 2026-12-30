# -*- coding: utf-8 -*-
"""
pd_iv_station.py — Keithley 4200(KXCI) + Mightex BioLED 통합 측정 스테이션 (KITE 스타일 GUI)
================================================================================
탭 구조: SMU 구성 / 측정 설정 / 측정 실행 / I-T 측정.
DLL(ctypes) 기반 KXCI 제어(HANDOFF_keithley_automation.md 4~5절 검증 내용 반영).

⚠ 32비트 파이썬 전용 (KXCIclient.dll이 32비트).
   py -3.13-32 pd_iv_station.py
   확인: python -c "import struct; print(struct.calcsize('P')*8)"  -> 32

pandas/numpy 미사용(32비트 휠 부재 위험). GUI는 표준 tkinter만 사용.
"""

from __future__ import annotations

import csv
import ctypes
import json
import math
import os
import re
import sys
import threading
import queue
import time
import tkinter as tk
import it_auto as auto     # I-T 측정 프리셋 정의
from collections import namedtuple
from datetime import datetime
from tkinter import filedialog, messagebox, simpledialog, ttk

from led2400 import ABS_MAX_A, ABS_MAX_V, LED2400, WIRING, Store, VoltageLimit   # 광원 B (pyvisa는 연결할 때만 불러온다)

# ==========================================================
# 상수
# ==========================================================
IP = b"192.168.0.200"
PORT = 2105
DLL_NAME = "KXCIclient.dll"
# DLL은 응답 버퍼 길이를 받지 않는다. 스윕이 길어지면 'DO' 응답(점당 약 15~20바이트,
# 최대 4096점)이 4096바이트를 넘어 버퍼 밖을 덮어써 프로그램이 예외 없이 즉시
# 종료된다. 최대 점수 기준으로 넉넉히 잡는다.
BUF_SIZE = 262144

STATION_CONFIG_FILE = "station_config.json"
STATION_PRESETS_FILE = "station_presets.json"
BIOLED_SETTINGS_FILE = "bioled_settings.json"   # bioled_controller.py 와 공유
BIOLED_PRESETS_FILE = "bioled_presets.json"     # bioled_controller.py 와 공유
IT_CONFIG_FILE = "it_config.json"               # pd_it.py 와 공유
IT_SEQ_FILE = auto.FILE                         # I-T 자동 측정 프리셋 (노트북별)
LED2400_CONFIG_FILE = "led2400_config.json"     # 광원 B 설정·프리셋 (노트북별)
SESSIONS_DIR = "sessions"
IT_OUTPUT_DIR = "it_data"

BIT_DATA_READY = 0x01
BIT_SYNTAX_ERR = 0x02
BIT_BUSY = 0x10

# 고정 전류 레인지 사다리 (프리앰프 없을 때, Reference Manual 기준)
FIXED_RANGES_A = [1e-9, 1e-8, 1e-7, 1e-6, 1e-5, 1e-4, 1e-3, 1e-2, 1e-1]
RANGE_LABELS = {
    # 실제 KITE 산출물(예: example/15s_1 [dd876543].xls Settings 시트)의
    # 'Range I' 값이 "100uA"처럼 숫자·단위 사이에 공백이 없다 — 그 표기를 그대로 따른다.
    1e-9: "1nA", 1e-8: "10nA", 1e-7: "100nA",
    1e-6: "1uA", 1e-5: "10uA", 1e-4: "100uA",
    1e-3: "1mA", 1e-2: "10mA", 1e-1: "100mA",
}

# pd_app/constants.py의 SYMBOL_MAP과 반드시 동일해야 함 (엑셀 브래킷 코드용).
# 내부 설정 파일(it_config.json 등)은 공백 없는 "530nm" 형태를 그대로 쓰고,
# 엑셀에 적히는 라벨만 pd_app이 기대하는 "530 nm" 형태로 변환한다.
# 목록 순서는 파장이 큰 것(940)이 위로 오도록 요청받아 내림차순으로 둔다.
WAVELENGTHS = ["940nm", "850nm", "740nm", "625nm", "530nm", "470nm", "405nm", "365nm"]
PRETTY_LABEL = {wl: f"{wl[:-2]} {wl[-2:]}" for wl in WAVELENGTHS}
PRETTY_LABEL_TO_KEY = {v: k for k, v in PRETTY_LABEL.items()}
LABEL_TO_SYMBOL = {
    "Dark": "d",
    "940 nm": "8", "850 nm": "7", "740 nm": "6", "625 nm": "5",
    "530 nm": "4", "470 nm": "3", "405 nm": "2", "365 nm": "1",
}
# 드롭다운에 "8: 940 nm" 처럼 브래킷 코드 번호를 같이 보여주기 위한 표시용 문자열.
WL_DISPLAY = {wl: f"{LABEL_TO_SYMBOL[PRETTY_LABEL[wl]]}: {PRETTY_LABEL[wl]}" for wl in WAVELENGTHS}
WL_DISPLAY_TO_KEY = {v: k for k, v in WL_DISPLAY.items()}
SEP_TOKEN = "==================================" * 1  # pd_app 쪽 형태와 동일(개수 무관, "=====" 포함이면 됨)

# pd_app/constants.py의 DEFAULT_TRACE_COLORS/FALLBACK_CYCLE과 동일한 배색 —
# 여기서 본 그래프 색이 나중에 분석 앱에서도 그대로 보이게 맞춰둔다.
TRACE_COLORS = {
    "Dark": "#000000",
    "365 nm": "#800080", "405 nm": "#800080", "470 nm": "#0000FF",
    "530 nm": "#008000", "625 nm": "#FF0000", "740 nm": "#FF0080",
    "850 nm": "#8000FF", "940 nm": "#0000A0",
}
FALLBACK_TRACE_COLORS = ["#000000", "#FF0000", "#0000FF", "#00A000", "#FF00FF",
                         "#FF8000", "#008080", "#8000FF", "#808000", "#4169E1"]

# 듀얼광(광원 A = BioLED + 광원 B = 2400 LED) 트레이스의 라벨·코드·색 (HANDOFF 0-26)
DUAL_SYMBOL = "x"       # 듀얼광 트레이스의 브래킷 코드 (분석 앱에는 아직 없는 기호)
for _wl in WAVELENGTHS:
    for _b, _color in (("625", "#FF8C00"), ("530", "#00868B")):
        _label = f"{_wl[:-2]}+{_b} nm"
        LABEL_TO_SYMBOL[_label] = DUAL_SYMBOL
        TRACE_COLORS[_label] = _color

# '지금 켜진 빛'과 조사 구간 막대의 색 (논문 그림과 같은 색). I-V 곡선 색은 분석 앱과
# 맞춰 둔 것이라 바꾸지 않는다.
LIGHT_COLORS = {**{PRETTY_LABEL[wl]: TRACE_COLORS[PRETTY_LABEL[wl]] for wl in WAVELENGTHS},
                "940 nm": "#7030A0", "625 nm": "#D7191C", "530 nm": "#1E8F4E"}
INVISIBLE = ("940 nm", "850 nm")

# 콤보박스 표시 문자열은 한 곳에서만 정의한다 — 예전에 목록과 복원용 라벨을
# 따로 하드코딩해두는 바람에, 표기를 바꾸면 프리셋 불러오기가 조용히 깨졌다.
# 적분시간은 KITE의 "Speed"와 같은 것이라 그 이름을 병기한다.
IT_OPTS = ["1:Short(KITE Fast)", "2:Medium(KITE Normal)",
           "3:Long(KITE Quiet)", "4:Custom"]
SWEEP_OPTS = ["1:Linear", "2:Log10", "3:Log25", "4:Log50"]

# 그래프 작도 영역 비율 (가로:세로). 창 크기와 무관하게 이 비율을 유지한다.
# 가로가 긴 형태 — 분석 앱 pd_app의 기본 페이지(10 x 8 in)와도 같은 방향.
ASPECT_W, ASPECT_H = 10, 8

class MeasurementAborted(Exception):
    """사용자가 '측정 중단'을 눌렀을 때. 오류가 아니라 정상 흐름이라
    로그도 오류가 아닌 안내로 남긴다."""


UI_OK = "#0a7d28"      # 연결됨 표시용 (ui_theme.OK_FG 와 동일)

_NUM = re.compile(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?")
# KXCI list-mode 응답 토큰은 "N-1.00000E+00"처럼 앞에 한 글자 상태 코드가
# 붙는다(공백 있는 경우도 있음: "N 0.00000E+00"). 그룹1=상태코드, 그룹2=숫자.
_TOK_STATUS = re.compile(r"([A-Za-z])\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)")


# 컴플라이언스는 고정 레인지의 105%까지 설정할 수 있다.
# 근거: 실제 KITE 산출물(example/15s_1 [dd876543].xls)의 SMU1 컴플라이언스가
# 0.105 A = 105 mA 로, 최대 레인지 100 mA의 정확히 105%였다. 같은 파일에서
# SMU2는 컴플라이언스 11 uA인데 Range I가 10 uA가 아니라 100 uA인데, 이는
# 11 uA가 10 uA 레인지의 105%(=10.5 uA)를 넘어 담기지 않기 때문이다.
# ⚠ 105%는 위 실측값에서 역산한 것이고 매뉴얼 원문으로 확인한 값은 아니다.
COMPLIANCE_OVERRANGE = 1.05


def max_compliance_for(range_A: float) -> float:
    """이 레인지에서 설정 가능한 최대 컴플라이언스."""
    # 1.0500000000000001e-05처럼 길어지면 입력칸에서 1.05로 잘려 보인다
    return float(f"{range_A * COMPLIANCE_OVERRANGE:.6g}")


def min_range_for(compliance_A: float) -> float:
    """이 컴플라이언스를 담을 수 있는 가장 작은 레인지."""
    for r in FIXED_RANGES_A:
        if compliance_A <= max_compliance_for(r) * (1 + 1e-9):
            return r
    return FIXED_RANGES_A[-1]


def pick_fixed_range(i_max_A: float, margin: float = 3.0) -> float:
    need = abs(i_max_A) * margin
    for r in FIXED_RANGES_A:
        if r >= need:
            return r
    return FIXED_RANGES_A[-1]


def format_range_i(range_A):
    if range_A is None:
        return "N/A"
    return RANGE_LABELS.get(range_A, f"{range_A:g} A")


def _check_bitness():
    """⚠ 반드시 RuntimeError(=Exception 하위)를 던질 것.
    예전에는 SystemExit을 던졌는데, SystemExit은 BaseException 직속이라
    GUI의 `except Exception` 에 **안 잡힌다** — 그래서 실측 모드에서 연결
    버튼을 눌러도 오류창조차 안 뜨고 아무 반응이 없는 것처럼 보였다.
    (dry-run은 DLL을 아예 안 건드려서 '되는 것처럼' 보였던 것)"""
    bits = 8 * ctypes.sizeof(ctypes.c_void_p)
    if bits != 32:
        raise RuntimeError(
            f"KXCIClient.DLL은 32비트 전용인데 현재 파이썬은 {bits}비트입니다.\n"
            "  터미널에서: py -3.13-32 " + os.path.basename(__file__) + "\n"
            "  (VSCode라면 Ctrl+Shift+P -> Python: Select Interpreter -> 32비트 항목)"
        )


def find_dll(name: str) -> str:
    """DLL을 스크립트 위치 기준으로 자동 탐색한다.

    프로젝트 폴더를 어디에 두든(다른 PC로 통째로 복사/클론해도) 코드를 고칠
    필요가 없도록, 실행 중인 .py 파일 위치를 기준으로 찾는다. 못 찾으면
    어디를 뒤졌는지 전부 나열해서 알려준다 — '경로는 맞는 것 같은데 안 된다'는
    상황을 없애기 위함."""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        here,                                  # 스크립트와 같은 폴더 (정상 배치)
        os.path.join(here, "cli_tools"),       # 저장소 하위
        os.path.dirname(here),                 # 한 단계 위
        os.getcwd(),                           # 현재 작업 폴더
        os.path.join(os.getcwd(), "cli_tools"),
    ]
    tried = []
    for d in candidates:
        p = os.path.join(d, name)
        if p in tried:
            continue
        tried.append(p)
        if os.path.exists(p):
            return p
    raise RuntimeError(
        f"'{name}' 을 찾지 못했습니다. 아래 위치를 모두 확인했습니다:\n  "
        + "\n  ".join(tried)
        + f"\n\n→ {name} 을 {here} 폴더에 두세요 "
          "(git clone 하면 자동으로 들어옵니다)."
    )


def load_cdecl_dll(name: str):
    """DLL을 찾아서 ctypes.CDLL로 로드. 실패 시 원인을 구분해 안내한다.

    파일은 분명히 있는데 로드가 실패하면 십중팔구 **의존 DLL 누락**이다.
    KXCIclient.dll은 MSVCR120.dll(Visual C++ 2013 재배포 패키지 x86)을
    필요로 하는데 Windows 기본 설치에는 없다 — 이때 파이썬이 내는 메시지가
    'Could not find module ... (or one of its dependencies)' 라서 마치
    경로 문제처럼 보인다. 실제로는 경로가 맞아도 나는 오류."""
    path = find_dll(name)
    try:
        return ctypes.CDLL(path)
    except OSError as e:
        raise RuntimeError(
            f"'{name}' 파일은 찾았지만 로드에 실패했습니다.\n"
            f"  경로: {path}\n"
            f"  원본 오류: {e}\n\n"
            "→ 파일이 있는데 이 오류가 나면 대부분 **의존 DLL 누락**입니다.\n"
            "   이 PC에 Visual C++ 2013 재배포 패키지(x86)를 설치하세요:\n"
            "   https://www.microsoft.com/en-us/download/details.aspx?id=40784\n"
            "   반드시 vcredist_x86.exe (64비트 OS에서도 x86!) 를 받으세요."
        ) from e


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return json.loads(json.dumps(default))  # deep copy


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def safe_filename(s: str) -> str:
    return re.sub(r"[^\w.+-]", "_", s)


# ==========================================================
# Keithley 4200 — KXCIClient.DLL(ctypes, cdecl) 래퍼
# ==========================================================
class Keithley4200:
    """DE/SS/SM/MD 페이지 명령을 감싼 범용 래퍼.
    호출 전에 반드시 configure_channels()로 채널 정의부터 보내야 한다(매뉴얼 규칙)."""

    def __init__(self, dry=False, log=print):
        self.dry = dry
        self.log = log
        self.dll = None
        if dry:
            return

        _check_bitness()
        dll = load_cdecl_dll(DLL_NAME)
        dll.OpenKXCIConnection_C.argtypes = [ctypes.c_char_p, ctypes.c_int,
                                             ctypes.POINTER(ctypes.c_int)]
        dll.OpenKXCIConnection_C.restype = ctypes.c_int
        dll.SendKXCICommand_C.argtypes = [ctypes.c_char_p, ctypes.c_char_p,
                                          ctypes.POINTER(ctypes.c_int)]
        dll.SendKXCICommand_C.restype = ctypes.c_int
        dll.GetKXCISpollByte_C.argtypes = [ctypes.POINTER(ctypes.c_ushort),
                                           ctypes.POINTER(ctypes.c_int)]
        dll.GetKXCISpollByte_C.restype = ctypes.c_int
        dll.CloseKXCIConnection_C.argtypes = []
        dll.CloseKXCIConnection_C.restype = None
        self.dll = dll

        sock_err = ctypes.c_int(0)
        ret = dll.OpenKXCIConnection_C(IP, PORT, ctypes.byref(sock_err))
        self.log(f"[4200] 연결 (DLL): ret={ret}, socket_err={sock_err.value}")
        if sock_err.value != 0:
            raise RuntimeError(f"KXCI 연결 실패 (socket_err={sock_err.value})")

        idn = self._raw_send("ID")
        self.log(f"[4200] 응답: {idn.strip()}")

    # ---------- 저수준 송수신 ----------
    def _raw_send(self, cmd: str) -> str:
        if self.dry:
            self.log(f"    [4200] {cmd}")
            return ""
        resp_buf = ctypes.create_string_buffer(BUF_SIZE)
        sock_err = ctypes.c_int(0)
        self.dll.SendKXCICommand_C(cmd.encode(), resp_buf, ctypes.byref(sock_err))
        if sock_err.value != 0:
            self.log(f"    ⚠ socket_err={sock_err.value} (cmd={cmd!r})")
        return resp_buf.value.decode(errors="ignore")

    def _w(self, cmd: str):
        self._raw_send(cmd)

    def _w_checked(self, cmd: str) -> bool:
        """전송 직후 상태 바이트를 확인해 Syntax Error를 즉시 잡아낸다.
        DE/SS/SM 명령은 실패해도 예외를 던지지 않고 조용히 무시되던 것이
        실기에서 확인됨(예: 6글자 넘는 채널 이름) — 그래서 DE/SS 등 설정
        명령은 전부 이 경로로 보내 문제를 바로 로그에 드러낸다."""
        self._raw_send(cmd)
        if not self.dry and (self.spoll() & BIT_SYNTAX_ERR):
            self.log(f"    ⚠ Syntax Error: {cmd!r}")
            return False
        return True

    def _log_fetch(self, name, raw, n):
        """조회 결과를 한 줄로 요약한다.

        예전엔 원본 응답을 통째로 찍었는데, 201점이면 한 줄이 수천 자라
        로그창이 그것만으로 가득 찼다. 평소엔 개수만 남기고, **점이 하나도
        안 왔을 때만** 원인 파악에 필요한 원본을 보여준다."""
        if n == 0:
            self.log(f"    [DO '{name}'] 0점 — 원본 응답: {raw[:200]!r}")
        else:
            self.log(f"    [DO '{name}'] {n}점 수신")

    def _fetch(self, name: str):
        raw = self._raw_send(f"DO '{name}'")
        out = []
        for tok in raw.split(","):
            m = _NUM.search(tok)
            if m:
                out.append(float(m.group()))
        self._log_fetch(name, raw, len(out))
        return out

    def fetch_with_status(self, name: str):
        """DO 응답의 각 토큰 앞에 붙는 한 글자 상태 코드(예: 'N'=Normal)까지
        같이 뽑아낸다. 컴플라이언스/오버플로 여부를 점 단위로 확인하려면
        이 코드가 필요하다 — 정확한 코드별 의미는 Reference Manual의 데이터
        상태 문자 표(9절 부근)로 재확인할 것, 'N'만 정상으로 잠정 취급한다."""
        raw = self._raw_send(f"DO '{name}'")
        out = []
        for tok in raw.split(","):
            m = _TOK_STATUS.search(tok)
            if m:
                status = (m.group(1) or "").strip()
                out.append((float(m.group(2)), status))
        self._log_fetch(name, raw, len(out))
        return out

    def spoll(self):
        """상태 바이트 1회 조회 (즉시 반환, 대기 없음)."""
        if self.dry:
            return 0
        spb = ctypes.c_ushort(0)
        sock_err = ctypes.c_int(0)
        self.dll.GetKXCISpollByte_C(ctypes.byref(spb), ctypes.byref(sock_err))
        return spb.value

    def wait_done(self, poll_s=0.2, max_wait_s=120, on_tick=None, should_abort=None,
                  warn_first=True):
        """측정 완료(Data Ready)를 기다린다.

        should_abort: 매 폴링마다 호출되는 함수. True를 돌려주면 장비에 중단
        명령(ME6)을 보내고 False를 반환한다 — 사용자가 '측정 중단'을 누른 경우."""
        if self.dry:
            return True
        t0 = time.time()
        first_poll = True
        while time.time() - t0 < max_wait_s:
            if should_abort is not None and should_abort():
                self.log("    측정 중단 요청 — 장비에 ME6 전송")
                try:
                    self.abort()
                except Exception as e:  # noqa: BLE001
                    self.log(f"    ⚠ 중단 명령 실패(무시): {e}")
                return False
            status = self.spoll()
            if status & BIT_SYNTAX_ERR:
                self.log("    ⚠ KXCI Syntax Error 비트 감지 — 직전 명령 문법 확인 필요")
            if status & BIT_DATA_READY:
                # 트리거 직후 첫 폴링에서 이미 완료로 나오는 건 물리적으로
                # 이상하다(스윕에 최소한의 시간은 걸린다). BC로 비트를 지웠는데도
                # 이러면 장비가 명령을 안 받았거나 이전 데이터가 남은 것.
                if first_poll and warn_first:
                    self.log("    ⚠ 트리거 직후 첫 조회에서 이미 'Data Ready' — 측정이 실제로 "
                            "수행되지 않았거나 이전 데이터일 수 있습니다(스윕 설정/채널 정의 확인)")
                self._last_wait_s = time.time() - t0
                return True
            first_poll = False
            if on_tick:
                on_tick(time.time() - t0)
            time.sleep(poll_s)
        self._last_wait_s = time.time() - t0
        self.log("    ⚠ wait_done 타임아웃 — Data Ready 비트가 서지 않음")
        return False

    # ---------- DE 페이지: 채널 정의 ----------
    def configure_channels(self, channels):
        """channels: [{ch,enabled,vname,iname,mode,func}, ...] (최대 8개, ch=1~8).
        mode: 1=전압원 2=전류원 3=Common   func: 1=VAR1 2=VAR2 3=Constant 4=VAR1'
        Common(3)이면 func도 반드시 3이어야 한다(매뉴얼 규칙 — 호출자가 보장)."""
        # 이전 동작에서 남은 Syntax Error 비트를 먼저 읽어 치운다. 안 그러면 멀쩡한
        # 첫 채널 정의(CH1)가 실패한 것처럼 로그에 찍힌다(2026-12-22 실기 로그:
        # 같은 CH1 명령이 한 번은 Syntax Error, 바로 다음 측정에서는 정상).
        if not self.dry and (self.spoll() & BIT_SYNTAX_ERR):
            self.log("    · 이전 명령에서 남은 Syntax Error 표시를 정리했습니다 (이번 측정과 무관)")
        self._w_checked("DE")
        for c in channels:
            if not c.get("enabled"):
                self._w(f"CH{c['ch']}")  # 아무것도 안 붙이면 해당 채널 꺼짐
                continue
            mode = 3 if c["mode"] == 3 else c["mode"]
            func = 3 if mode == 3 else c["func"]
            self._w_checked(f"CH{c['ch']},'{c['vname']}','{c['iname']}',{mode},{func}")

    # ---------- SS 페이지: 소스 설정 ----------
    def wait_idle(self, max_s=10.0):
        """앞 측정(특히 중단한 측정)이 끝날 때까지 기다린다. 잇따라 두 번 한가해야 끝난 것으로 본다."""
        if self.dry:
            return True
        t0, calm = time.time(), 0
        while time.time() - t0 < max_s:
            calm = 0 if self.spoll() & BIT_BUSY else calm + 1
            if calm >= 2:
                return True
            time.sleep(0.1)
        return False

    def setup_sources(self, channels, sweep_type=1, strict=False):
        """VAR1(func=1) 채널은 호출자가 별도로 vr_sweep()/ir_sweep()으로 값을 넣는다.
        여기서는 Constant(func=3)로 지정된 채널들만 VC/IC로 값을 채운다.
        strict: 전압 설정이 거부되면 다시 보내고, 세 번 모두 거부되면 멈춘다. 그냥 진행하면
        앞 측정의 전압으로 재고 기록만 새 값으로 남을 수 있다."""
        self._w("SS")
        for c in channels:
            if not c.get("enabled") or c["mode"] == 3:
                continue
            if c.get("func") == 3:
                val = c.get("const_value", 0.0)
                comp = c.get("const_compliance", 1e-3)
                cmd = "VC" if c["mode"] == 1 else "IC"
                for _ in range(3 if strict else 1):
                    if self._w_checked(f"{cmd}{c['ch']},{val:g},{comp:g}"):
                        break
                    if strict:
                        time.sleep(0.5)
                        self._w("SS")
                else:
                    if strict:
                        raise RuntimeError(f"4200이 전압 설정({val:g} V)을 받지 않아 측정하지 않았습니다. "
                                           "4200 화면을 확인하세요.")

    def vr_sweep(self, ch, start, stop, step, compliance_A, sweep_type=1):
        step = abs(step) * (1 if stop >= start else -1)
        self._w_checked(f"VR{sweep_type},{start:g},{stop:g},{step:g},{compliance_A:g}")

    def ir_sweep(self, ch, start, stop, step, compliance_A, sweep_type=1):
        step = abs(step) * (1 if stop >= start else -1)
        self._w_checked(f"IR{sweep_type},{start:g},{stop:g},{step:g},{compliance_A:g}")

    def vc_constant(self, ch, value, compliance_A):
        self._w_checked(f"VC{ch},{value:g},{compliance_A:g}")

    # ---------- SM 페이지: 측정 설정 ----------
    def _send_li(self, names):
        """LI = 리스트 모드에서 **측정할 함수**를 지정한다 (매뉴얼 5.4절).

        ⚠ 이걸 안 보내면 스윕 변수(전압)는 돌려주지만 **전류가 측정 대상으로
        등록되지 않아 전부 0.00000E+00으로 돌아온다.** 실기에서 정확히 이
        증상이 나왔다(V는 201점 정상, I는 201개 전부 정확히 0). 측정 자체도
        전류를 적분하지 않으니 예상보다 빨리 끝난다.
        이름은 DE 페이지에서 붙인 것을 그대로 써야 하고 최대 6개."""
        names = [n for n in (names or []) if n]
        if not names:
            return
        self._w_checked("LI " + ",".join(f"'{n}'" for n in names[:6]))

    def setup_measure_iv(self, measure_names=None):
        self._w("SM")
        self._w_checked("DM2")  # 리스트 데이터 모드
        self._send_li(measure_names)

    def setup_measure_it(self, wait_s, interval_s, n_reads, measure_names=None):
        self._w("SM")
        self._w_checked(f"WT {wait_s:g}")
        self._w_checked(f"IN {interval_s:g}")
        self._w_checked(f"NR {n_reads}")
        self._w_checked("DM2")
        self._send_li(measure_names)

    # ---------- 전역 설정 ----------
    def set_integration(self, mode, custom=None):
        """mode: 1=Short 2=Medium 3=Long, 4=Custom(custom=(delay,filter,plc))"""
        if mode == 4 and custom:
            d, f, plc = custom
            self._w_checked(f"IT 4,{d:g},{f:g},{plc:g}")
        else:
            self._w_checked(f"IT {mode}")

    def set_resolution(self, digits):
        self._w_checked(f"RS {digits}")

    def set_range_fixed(self, ch, range_A, compliance_A):
        """RI(즉시 고정)를 우선 시도하고, Syntax Error 비트가 뜨면 RG(하한만 지정)로
        자동 폴백한다.

        ⚠ **컴플라이언스는 고정 레인지의 105%까지만 가능하다**
        (COMPLIANCE_OVERRANGE, 설정 탭 자동 보정과 같은 기준). 예전 기본값이
        Range 10uA + 컴플라이언스 1mA(100배)라 모순된 조합이었고, 이것이
        RI Syntax Error의 원인으로 보인다(장비가 RI를 지원하지 않아서가
        아니라). 실제 KITE 측정 파일도 Range 100uA / 컴플라이언스 11uA로
        레인지 안쪽 값을 쓴다."""
        cap = max_compliance_for(range_A)
        if compliance_A > cap * (1 + 1e-9):
            self.log(f"    ⚠ 컴플라이언스({compliance_A:g}A)가 Range I({range_A:g}A)의 상한 "
                    f"{cap:g}A(105%)를 넘습니다 — RI가 거부될 수 있습니다. 설정 탭에서 "
                    "컴플라이언스를 낮추거나 Range를 올리세요(거부되면 RG 폴백으로 "
                    "오토레인징이 됩니다).")
        self._w(f"RI{ch},{range_A:g},{compliance_A:g}")
        if not self.dry and (self.spoll() & BIT_SYNTAX_ERR):
            self.log(f"    ⚠ RI{ch} Syntax Error — RG{ch}로 폴백 "
                    "(컴플라이언스가 Range의 105%를 넘으면 이게 원인)")
            self._w("BC")  # 에러/버퍼 비트 클리어
            self._w(f"RG{ch},{range_A:g}")

    # ---------- MD 페이지: 트리거 + 조회 ----------
    def trigger(self):
        """측정 시작. **반드시 BC로 이전 측정의 Data Ready 비트를 먼저 지운다.**

        BC를 안 보내면 직전 측정에서 세워진 Data Ready(B0)가 그대로 남아 있어,
        wait_done()이 첫 폴링에서 곧바로 '완료'로 판단하고 빠져나온다. 그러면
        스윕이 실제로 끝나기도 전에 DO로 데이터를 읽어서 **측정이 비정상적으로
        빨리 끝난 것처럼 보이고, 직전 측정의 낡은 데이터를 가져올 수 있다.**
        (매뉴얼 5.6절: BC = 데이터 버퍼 및 DataReady 비트 클리어)"""
        self._w("BC")
        self._w("MD")
        self._w("ME1")

    def abort(self):
        """진행 중인 측정을 장비 쪽에서 중단시킨다 (매뉴얼 5.5절: ME6 = 중단)."""
        self._w("MD")
        self._w("ME6")
        # ME6 직후에는 장비가 아직 스윕을 정리하는 중일 수 있다. 바로 BC만 보내면
        # 중단 전까지 쌓인 점이 버퍼에 남은 채 다음 측정이 이어붙는다. Busy 비트가
        # 내려갈 때까지(최대 10초) 기다린 뒤 버퍼를 지운다.
        t0 = time.time()
        while not self.dry and time.time() - t0 < 10.0:
            if not (self.spoll() & BIT_BUSY):
                break
            time.sleep(0.2)
        else:
            if not self.dry:
                self.log("    ⚠ 중단 후 10초가 지나도 장비가 Busy 상태입니다 — 장비 화면 확인 필요")
        self._w("BC")   # 중단하면서 남은 버퍼/Data Ready 비트도 정리
        self._w("BC")   # 정리 중 새로 세워진 비트가 있을 수 있어 한 번 더

    def fetch(self, name):
        return self._fetch(name)

    def read_point(self, name, index):
        """측정이 도는 중에 index번째 점 하나를 읽는다 (매뉴얼 RD 명령).
        0.0이면 아직 재지 않은 점, None이면 숫자가 아닌 응답이다."""
        m = _NUM.search(self._raw_send(f"RD '{name}',{index}"))
        return float(m.group()) if m else None

    def close(self):
        if not self.dry and self.dll:
            self.dll.CloseKXCIConnection_C()


# ==========================================================
# BioLED (Mightex BLS-SA02-U) — ctypes HID DLL, bioled_controller.py 와
# 설정/프리셋 파일 공유
# ==========================================================
# 2026-07-30 확인: 이 장치는 시리얼(COM 포트) 장치가 아니라 USB HID 장치다
# (Mightex SDK 매뉴얼 "the BIOLED Control driver is designed as a HID
# device"). 그래서 장치관리자에 COM 포트로 절대 안 뜨고 pyserial로 열
# 방법 자체가 없었다 — 이전 코드의 ASCII 시리얼 명령(MODE/NORMAL/CURRENT)은
# 전부 추측이었고 틀렸음. 공식 SDK DLL(Mightex_BLSDriver_SDK.dll,
# cdecl, 32비트 전용 — Keithley KXCIclient.dll과 동일 패턴)을 ctypes로
# 직접 불러써야 한다. 세기(%)는 장치 API 자체가 "0.1% 단위"로 받는다
# (예: 500 = 50.0%) — 그래서 max_mA 환산이 필요 없다. 상세: cli_tools/
# bls_dll_test.py, SDK/Documents/Mightex bioLED Controller SDK Manual.pdf.
BLS_DLL_NAME = "Mightex_BLSDriver_SDK.dll"
BLS_MODE_DISABLE = 0
BLS_MODE_NORMAL = 1
BLS_MODE_TRIGGER = 3


class BioLED:
    def __init__(self, dry=False, log=print):
        self.dry = dry
        self.log = log
        self.dll = None
        self.handle = None
        self.channels = None     # 장비가 실제로 가진 채널 수 (연결 후 조회)
        self.serial = ""
        self.lit = {}            # 켜라고 보낸 채널 -> % (BioLED는 되읽을 수 없어 보낸 값을 적는다)
        if dry:
            return

        bits = 8 * ctypes.sizeof(ctypes.c_void_p)
        if bits != 32:
            raise RuntimeError(
                f"Mightex_BLSDriver_SDK.dll은 32비트 전용인데 현재 파이썬은 {bits}비트입니다.\n"
                "  터미널에서: py -3.13-32 " + os.path.basename(__file__))
        dll = load_cdecl_dll(BLS_DLL_NAME)
        dll.MTUSB_BLSDriverInitDevices.restype = ctypes.c_int
        dll.MTUSB_BLSDriverOpenDevice.argtypes = [ctypes.c_int]
        dll.MTUSB_BLSDriverOpenDevice.restype = ctypes.c_int
        dll.MTUSB_BLSDriverCloseDevice.argtypes = [ctypes.c_int]
        dll.MTUSB_BLSDriverCloseDevice.restype = ctypes.c_int
        dll.MTUSB_BLSDriverGetSerialNo.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        dll.MTUSB_BLSDriverGetSerialNo.restype = ctypes.c_int
        dll.MTUSB_BLSDriverGetChannels.argtypes = [ctypes.c_int]
        dll.MTUSB_BLSDriverGetChannels.restype = ctypes.c_int
        dll.MTUSB_BLSDriverSetMode.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
        dll.MTUSB_BLSDriverSetMode.restype = ctypes.c_int
        dll.MTUSB_BLSDriverSetNormalCurrent.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
        dll.MTUSB_BLSDriverSetNormalCurrent.restype = ctypes.c_int
        self.dll = dll

        n = dll.MTUSB_BLSDriverInitDevices()
        self.log(f"[LED] InitDevices: {n}개 발견")
        if n <= 0:
            raise RuntimeError("BioLED 장치를 찾지 못했습니다 — 전원/USB 케이블/"
                              "BioLEDController.exe 종료 여부를 확인하세요.")
        handle = dll.MTUSB_BLSDriverOpenDevice(0)
        self.log(f"[LED] OpenDevice(0): handle={handle}")
        if handle < 0:
            raise RuntimeError("BioLED 장치 열기 실패 — 다른 프로그램이 이미 사용 중일 수 있습니다"
                              "(BioLEDController.exe를 완전히 종료했는지 확인).")
        self.handle = handle

        buf = ctypes.create_string_buffer(32)
        dll.MTUSB_BLSDriverGetSerialNo(handle, buf, 32)
        self.serial = buf.value.decode(errors="ignore")
        # ⚠ 장비가 실제로 가진 채널 수. BLS-SA02-U는 이름 그대로 채널이 몇 개
        # 없는데, 예전 코드는 파장 8개를 ch1~ch8에 기계적으로 배정해놓고 이
        # 값을 **조회만 하고 검증하지 않았다** — 없는 채널(ch6 등)에 명령을
        # 보내면 SDK가 ret=-1을 돌려주는데, 매뉴얼상 -1이 "invalid handle"로
        # 적혀 있어 핸들 문제로 오해하기 딱 좋았다. 이제 미리 막는다.
        self.channels = dll.MTUSB_BLSDriverGetChannels(handle)
        self.log(f"[LED] Serial={self.serial!r}, 사용 가능한 채널 수={self.channels}")

    def _check_channel(self, channel):
        """장비에 없는 채널이면 즉시 사람이 이해할 수 있는 오류로 막는다."""
        if self.dry:
            return
        if self.channels is not None and self.channels > 0 and not (1 <= channel <= self.channels):
            raise RuntimeError(
                f"이 BioLED 장비에는 채널 {channel}번이 없습니다 "
                f"(사용 가능: 1~{self.channels}번).\n\n"
                "파장↔채널 배정이 실제 장비와 다릅니다. 설정 탭의 'LED 포트 배정'에서 "
                "실제로 LED가 꽂힌 채널 번호로 고쳐주세요."
            )

    def set_percent(self, channel, percent):
        """percent: 0~100 (%). 장치 API는 '0.1%' 단위 정수를 받는다
        (예: 50.0% -> 500)."""
        self._check_channel(channel)
        self.lit[channel] = percent
        if self.dry:
            self.log(f"    [LED] ch{channel} NORMAL, {percent}%")
            return
        self.dll.MTUSB_BLSDriverSetMode(self.handle, channel, BLS_MODE_NORMAL)
        tenths = int(round(percent * 10))
        ret = self.dll.MTUSB_BLSDriverSetNormalCurrent(self.handle, channel, tenths)
        if ret not in (0, None):
            self.log(f"    ⚠ SetNormalCurrent(ch{channel}, {percent}%) ret={ret} "
                    f"(-1=핸들/채널 오류, 1=장치 오류 / 이 장비 채널 수={self.channels})")

    def turn_on(self, channel, percent, ramp_s=0.0, should_abort=None):
        """꺼진 광원을 0%에서 목표 세기까지 ramp_s초에 걸쳐 올린다 (0.1% 단위).

        출력 모드를 먼저 켜면 장치에 남은 이전 세기로 번쩍일 수 있으므로, 0%를
        먼저 넣고 켠다. SDK에 SoftStart 함수가 있지만 인자를 확인하지 못해 쓰지 않는다."""
        self._check_channel(channel)
        self.lit[channel] = percent
        if self.dry:
            self.log(f"    [LED] ch{channel} 0 → {percent}% ({ramp_s:g}s)")
            return
        self.dll.MTUSB_BLSDriverSetNormalCurrent(self.handle, channel, 0)
        self.dll.MTUSB_BLSDriverSetMode(self.handle, channel, BLS_MODE_NORMAL)
        goal, sent, t0 = int(round(percent * 10)), 0, time.time()
        while ramp_s > 0:
            frac = (time.time() - t0) / ramp_s
            if frac >= 1.0:
                break
            if should_abort is not None and should_abort():
                return
            now = int(goal * frac)
            if now != sent:
                self.dll.MTUSB_BLSDriverSetNormalCurrent(self.handle, channel, now)
                sent = now
            time.sleep(0.01)
        self.set_percent(channel, percent)

    def off(self, channel):
        if self.dry:
            self.log(f"    [LED] ch{channel} OFF")
            self.lit.pop(channel, None)
            return
        self._check_channel(channel)
        try:    # 다음에 켤 때 이전 세기가 남아 있지 않도록 0%로 내려 둔다
            self.dll.MTUSB_BLSDriverSetNormalCurrent(self.handle, channel, 0)
        finally:
            self.dll.MTUSB_BLSDriverSetMode(self.handle, channel, BLS_MODE_DISABLE)
        self.lit.pop(channel, None)

    def close(self):
        if not self.dry and self.dll and self.handle is not None:
            self.dll.MTUSB_BLSDriverCloseDevice(self.handle)
            self.handle = None      # 닫은 핸들을 다시 쓰지 않도록 무효화


# ==========================================================
# Session — 측정 누적, 즉시 CSV 기록, pd_app 호환 엑셀 내보내기
# ==========================================================
def save_csv(path, header, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    import csv
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


IT_RANGE_AUTO = "자동 (2초 미리 재기)"
OD_RANGE_DARK = "_dark"       # OD별 Range 표에서 I-T 다크 모드가 쓰는 키
LED_RAMP_DEFAULT_S = 0.5     # 광원을 서서히 켜는 시간
LED_RAMP_MAX_S = 5.0
IT_AUTO_RANGE_MIN_A = 1e-7   # 프리앰프가 없어도 되는 최저 Range
# 분석 스크립트가 앞의 4열을 읽으므로 순서와 이름을 바꾸지 말고 뒤에만 덧붙인다.
# B hole power는 교정표 기능과 함께 쓰지 않게 되어 항상 빈칸이다 (열 위치를 지키려고 남긴다).
# LED (%)와 Preset은 항상 광원 A의 값이다. 뒤의 열은 듀얼광 측정에서만 채운다.
IT_EVENT_HEAD = ["Elapsed (s)", "Segment", "LED (%)", "Preset",
                 "B LED (nm)", "B set (mA)", "B measured (mA)", "B hole power (uW)", "A on", "B on",
                 "B preset"]
IT_DUAL_RANGE = "10uA"       # 듀얼광 I-T의 기본 Range
IT_LEGEND_ROWS = 2           # I-T 그래프 범례의 최대 줄 수 (그래프 높이를 지킨다)
IT_B_READ_S = 2.0            # 측정 중 광원 B 전류를 되읽는 간격
IT_RUN_EXTRA_S = 5.0         # 예상 시간에 더하는 측정 1회당 준비 시간 (어림값)
# 타임라인의 한 구간. a = 광원 A의 % (None이면 끔), b = 광원 B의 전류 A (None이면 끔)
Seg = namedtuple("Seg", "a name dur b a_label", defaults=(None, ""))


def dual_timeline(steady, off_name, blink, t):
    """듀얼광 I-T 한 번의 순서: 모두 끔 → 고정광 → 고정광 + 점멸광 반복 → 모두 끔.
    steady: 고정광 {"a","b","a_label"}, blink: 점멸광 [{"a","b","a_label","name"}, ...]"""
    on = {"a": None, "b": None, "a_label": "", **steady}
    hold = Seg(on["a"], off_name, t["steady_s"], on["b"], on["a_label"])
    line = [Seg(None, "dark", t["pre_s"]), hold]
    for q in blink:
        x = {**on, **q}
        line.append(Seg(x["a"], x["name"], t["on_s"], x["b"], x["a_label"]))
        line.append(hold._replace(dur=t["off_s"]))
    return line + [Seg(None, "dark", t["post_s"])]


def _tint(color, k=0.13):
    """색을 흰색과 섞어 옅게 만든다."""
    return "#" + "".join(f"{round(255 + (int(color[i:i + 2], 16) - 255) * k):02x}" for i in (1, 3, 5))


def event_states(rec):
    """저장된 I-T 기록에서 (시각, A 글자, B 글자, 켜진 점멸광 "A"/"B")를 만든다.
    꺼짐은 None."""
    steady, out = rec["info"].get("steady_light"), []
    for e in rec["events"]:
        if len(e) > 4:
            a = (e[3] or f"{e[2]:g} %") if e[8] else None
            b = f"{e[5]:g} mA" if e[9] else None
        else:
            a, b = (e[3] or f"{e[2]:g} %") if len(e) > 2 and e[2] else None, None
        out.append((e[0], a, b, (b and "B") if steady == "A" else (a and "A")))
    return out


IT_MAX_READS = 4096          # KXCI NR 명령 상한
IT_COLORS = ["#000000", "#D00000", "#0050D0", "#008000", "#A000A0",
             "#008080", "#806000", "#6A5ACD"]


class _SHFILEOPSTRUCTW(ctypes.Structure):
    if ctypes.sizeof(ctypes.c_void_p) == 4:
        _pack_ = 1          # 32비트 Windows 헤더는 이 구조체를 1바이트로 정렬한다
    _fields_ = [("hwnd", ctypes.c_void_p), ("wFunc", ctypes.c_uint),
                ("pFrom", ctypes.c_void_p), ("pTo", ctypes.c_void_p),
                ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", ctypes.c_int),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", ctypes.c_void_p)]


def send_to_recycle_bin(path):
    """파일을 Windows 휴지통으로 보낸다. 휴지통이 없는 드라이브(USB, 네트워크)면
    영구 삭제되므로 시도하지 않고 False를 돌려준다."""
    if os.name != "nt":
        return False
    path = os.path.abspath(path)
    root = os.path.splitdrive(path)[0] + "\\"
    if ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)) != 3:   # 3 = 고정 디스크
        return False
    src = ctypes.create_unicode_buffer(path + "\0")     # 목록 끝 표시로 널 문자가 두 개 필요
    op = _SHFILEOPSTRUCTW()
    op.wFunc = 3                                        # FO_DELETE
    op.pFrom = ctypes.addressof(src)
    # ALLOWUNDO(휴지통) | NOCONFIRMATION | SILENT | NOERRORUI | WANTNUKEWARNING(영구 삭제면 경고)
    op.fFlags = 0x0040 | 0x0010 | 0x0004 | 0x0400 | 0x4000
    ret = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return ret == 0 and not op.fAnyOperationsAborted and not os.path.exists(path)


def discard_file(path):
    """삭제한 측정 파일을 휴지통으로 보낸다. 안 되면 세션 폴더의 _deleted로 옮긴다.
    어떤 경우에도 영구 삭제하지 않는다. 옮긴 곳을 돌려준다."""
    if not os.path.exists(path):
        return "파일 없음"
    try:
        if send_to_recycle_bin(path):
            return "휴지통"
    except Exception:  # noqa: BLE001
        pass
    folder = os.path.join(os.path.dirname(path), "_deleted")
    try:
        os.makedirs(folder, exist_ok=True)
        stem, ext = os.path.splitext(os.path.basename(path))
        dst, n = os.path.join(folder, stem + ext), 1
        while os.path.exists(dst):
            n += 1
            dst = os.path.join(folder, f"{stem}_{n}{ext}")
        os.replace(path, dst)
        return "_deleted 폴더"
    except OSError:
        return "원래 위치(옮기지 못함)"


class ITSession:
    """I-T 측정 묶음. 측정이 끝날 때마다 CSV로 바로 저장한다."""

    def __init__(self, sample_name, base_dir):
        self.sample_name = sample_name
        stamp = datetime.now().strftime("%y%m%d_%H%M%S")
        self.dir = os.path.join(base_dir, f"{safe_filename(sample_name)}_IT_{stamp}")
        os.makedirs(self.dir, exist_ok=True)
        self.traces = []
        self._next = 1      # 삭제 후에도 파일 번호가 겹치지 않도록 계속 증가

    def add_trace(self, label, range_A, data, events, info):
        base = os.path.join(self.dir, f"it_{self._next:02d}_{safe_filename(label)}")
        self._next += 1
        rec = {"label": label, "range_i_str": format_range_i(range_A), "data": data,
               "events": events, "info": info,
               "csv_path": base + ".csv", "events_path": base + "_events.csv"}
        t_head = "Time (s)" if info["time_source"] == "instrument" else "Time (s, estimated)"
        save_csv(rec["csv_path"], [t_head, "Current (A)", "Status"], data)
        save_csv(rec["events_path"], IT_EVENT_HEAD,
                 [list(e) + [""] * (len(IT_EVENT_HEAD) - len(e)) for e in events])
        self.traces.append(rec)
        self._save_meta()
        return rec

    def remove_at(self, idx):
        rec = self.traces.pop(idx)
        rec["discarded_to"] = discard_file(rec["csv_path"])
        discard_file(rec["events_path"])
        self._save_meta()
        return rec

    def _save_meta(self):
        save_json(os.path.join(self.dir, "session.json"), {
            "sample_name": self.sample_name,
            "traces": [{"label": t["label"], "range_i_str": t["range_i_str"],
                        "csv_path": t["csv_path"], **t["info"]} for t in self.traces]})

    def export_excel(self, out_dir, sample_name=None, tag="", blind=False):
        """blind: 데모 단계의 세기를 알 수 있는 칸을 비운 사본을 만든다."""
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Summary"
        ws.append(["Sheet", "Label", "Range I", "Bias (V)", "Interval (s)", "Time source",
                   "Wavelength", "OD", "Presets", "LED ramp (s)", "Mode", "Steady light",
                   "B LED (nm)", "B set (mA)", "B hole power (uW)", "B calibration date", "B preset",
                   "Start time", "Measurement preset", "Step", "Check"])
        for k, t in enumerate(self.traces, 1):
            i = t["info"]
            hide = blind and i.get("blind")
            ws.append([f"IT{k}", t["label"], t["range_i_str"], i["bias_V"],
                       i["interval_s"], i["time_source"], i.get("wavelength", ""), i.get("od", ""),
                       ", ".join(f"{q['label']} ({q['percent']}%)" for q in i.get("presets", [])), i.get("ramp_s", ""),
                       *([i["mode"], i["steady_light"], i["b_led_nm"],
                          ", ".join(f"{x:g}" for x in i["b_set_mA"]),
                          "", "", ", ".join(i.get("b_presets", []))]
                         if i.get("mode") == "dual" else [""] * 7),
                       i.get("started_at", ""), i.get("auto_preset", ""), i.get("auto_step", ""),
                       i.get("check", "")])
            if hide:
                for col in (2, 9, 14, 15, 17):      # Label, Presets, B set, B hole power, B preset
                    ws.cell(row=ws.max_row, column=col).value = None
            s = wb.create_sheet(f"IT{k}")
            s.append(["Time (s)", "Current (A)", "Status", None, *IT_EVENT_HEAD])
            for r, d in enumerate(t["data"]):
                e = t["events"][r] if r < len(t["events"]) else ()
                if hide:        # 시각과 A on / B on, B LED 파장만 남긴다
                    e = [x if c in (0, 4, 8, 9) else None for c, x in enumerate(e)]
                s.append([d[0], d[1], d[2], None, *(None if x == "" and k > 3 else x
                                                    for k, x in enumerate(e))])
        stamp = datetime.now().strftime("%y%m%d_%H%M%S")
        path = os.path.join(out_dir, f"({safe_filename(sample_name or self.sample_name)})"
                                     f"_IT_{stamp}{'_' + safe_filename(tag) if tag else ''}"
                                     f"{'_blind' if blind else ''}.xlsx")
        wb.save(path)
        return path


class Session:
    def __init__(self, sample_name, base_dir=SESSIONS_DIR):
        self.sample_name = sample_name
        self.base_dir = base_dir
        stamp = datetime.now().strftime("%y%m%d_%H%M%S")
        self.dir = os.path.join(base_dir, f"{safe_filename(sample_name)}_{stamp}")
        os.makedirs(self.dir, exist_ok=True)
        # 파일 번호는 삭제 후에도 계속 늘린다. 목록 순번을 쓰면 중간 항목을 지운 뒤
        # 같은 라벨을 다시 쟀을 때 남아 있는 CSV를 덮어쓴다.
        self._next = 1
        self.traces = []  # [{index,label,range_i_A,range_i_str,data,csv_path}]
        self._save_meta()

    def add_trace(self, label, range_i_A, data):
        idx = len(self.traces) + 1
        rec = {
            "index": idx,
            "label": label,
            "range_i_A": range_i_A,
            "range_i_str": format_range_i(range_i_A),
            "data": data,
        }
        rec["csv_path"] = os.path.join(
            self.dir, f"trace_{self._next:02d}_{safe_filename(label)}.csv")
        self._next += 1
        # data는 (V, I, Status) 3튜플 — Status는 KXCI가 각 점에 붙이는 상태
        # 코드('N'=Normal, 그 외는 컴플라이언스/오버플로 가능성).
        save_csv(rec["csv_path"], ["Voltage (V)", "Current (A)", "Status"], data)
        self.traces.append(rec)
        self._save_meta()
        return rec

    def remove_last(self):
        return self.remove_at(len(self.traces) - 1)

    def remove_at(self, idx):
        """실제 4200(KITE)은 실행/Append만 가능해 중간 트레이스를 못 지우지만,
        여기서는 엑셀을 우리가 직접 생성하므로 순서·구성에 제약이 없다."""
        if not self.traces or idx < 0 or idx >= len(self.traces):
            return None
        rec = self.traces.pop(idx)
        rec["discarded_to"] = discard_file(rec["csv_path"])
        self._renumber()
        self._save_meta()
        return rec

    def update_label(self, idx, new_label):
        if 0 <= idx < len(self.traces):
            self.traces[idx]["label"] = new_label
            self._save_meta()

    def move(self, idx, delta):
        j = idx + delta
        if not (0 <= idx < len(self.traces) and 0 <= j < len(self.traces)):
            return False
        self.traces[idx], self.traces[j] = self.traces[j], self.traces[idx]
        self._renumber()
        self._save_meta()
        return True

    def _renumber(self):
        for i, t in enumerate(self.traces):
            t["index"] = i + 1

    def bracket_code(self):
        return "".join(LABEL_TO_SYMBOL.get(t["label"], "?") for t in self.traces)

    def _save_meta(self):
        meta = {
            "sample_name": self.sample_name,
            "traces": [
                {"index": t["index"], "label": t["label"],
                 "range_i_str": t["range_i_str"], "csv_path": t["csv_path"]}
                for t in self.traces
            ],
        }
        save_json(os.path.join(self.dir, "session.json"), meta)

    def export_excel(self, out_dir=".", sample_name=None):
        if not self.traces:
            raise ValueError("내보낼 트레이스가 없습니다.")
        from openpyxl import Workbook
        display_name = sample_name or self.sample_name

        wb = Workbook()
        ws0 = wb.active
        for i, t in enumerate(self.traces):
            sheet_name = "Data" if i == 0 else f"Append{i}"
            ws = ws0 if i == 0 else wb.create_sheet(sheet_name)
            ws.title = sheet_name
            # pd_app는 AnodeV/AnodeI 두 컬럼만 이름으로 골라 읽으므로 Status
            # 열이 추가로 있어도 무시될 뿐 호환에 영향 없음(재검증 완료).
            ws.append(["AnodeV", "AnodeI", "Status"])
            for v, i_, status in t["data"]:
                ws.append([v, i_, status])

        ws_set = wb.create_sheet("Settings")
        for i, t in enumerate(self.traces):
            block = "Initial Run" if i == 0 else f"Append {i}"
            ws_set.append([SEP_TOKEN])
            ws_set.append([block])
            ws_set.append(["Range I", t["range_i_str"]])
            ws_set.append(["Label", t["label"]])
        ws_set.append([SEP_TOKEN])

        bracket = self.bracket_code()
        # 파일명 서식: (샘플명)[측정순서].xlsx
        # pd_app 파서는 소괄호/대괄호를 각각 독립적으로 re.search 하므로 순서
        # 자체는 무관하지만, 기존 파일들과 통일하기 위해 이 순서를 쓴다.
        fname = f"({safe_filename(display_name)})[{bracket}].xlsx"
        path = os.path.join(out_dir, fname)
        wb.save(path)
        return path


# ==========================================================
# 기본 설정값
# ==========================================================
DEFAULT_STATION_CONFIG = {
    "sample_name": "Sample",
    "output_dir": SESSIONS_DIR,
    # 기본 결선: example/15s_1 [dd876543].xls (실제 KITE 산출물) Settings 시트에서
    # 확인된 실측 배선 그대로 — SMU1=Cathode(Common), SMU2=Anode(Voltage Sweep).
    # HANDOFF 9번 미해결 항목 #1 여기서 해소됨. 배선이 다르면 설정 탭 SMU 구성에서 바꾸면 된다.
    # 채널 이름(vname/iname)은 매뉴얼 표기 'BBBBBB'/'CCCCCC'가 정확히 6글자라 —
    # 6글자를 넘기면 DE 정의 자체가 조용히 Syntax Error 날 수 있다(실기에서 확인됨).
    # "VA"/"IA"는 4.3절에서 41점 수신까지 검증된 이름이라 그대로 재사용.
    "smu_channels": [
        {"ch": 1, "enabled": True, "vname": "VK", "iname": "IK", "mode": 3, "func": 3,
         "const_value": 0.0, "const_compliance": 1e-3},
        {"ch": 2, "enabled": True, "vname": "VA", "iname": "IA", "mode": 1, "func": 1,
         "const_value": 0.0, "const_compliance": 1e-3},
    ] + [
        {"ch": n, "enabled": False, "vname": f"V{n}", "iname": f"I{n}", "mode": 1, "func": 3,
         "const_value": 0.0, "const_compliance": 1e-3}
        for n in range(3, 9)
    ],
}

DEFAULT_STATION_PRESETS = {
    "presets": {
        "default": {
            # 전압 스텝 기본 0.01 V — Dark는 101점, 광전류(-1~+1)는 201점이 된다
            # 컴플라이언스는 **Range I를 넘으면 안 된다**(고정 레인지보다 큰
            # 컴플라이언스는 모순이라 RI가 Syntax Error를 낸다). Range 100uA에
            # 맞춰 100uA로 둔다. 소자 보호를 더 강하게 하려면 낮출 것 —
            # 참고로 실제 KITE 측정 파일은 11uA(1.1e-5)를 썼다.
            "dark_neg": {"start": 0.0, "stop": -1.0, "step": 0.01, "compliance": 1e-4},
            "dark_pos": {"start": 0.0, "stop": 1.0, "step": 0.01, "compliance": 1e-4},
            "photo": {"start": -1.0, "stop": 1.0, "step": 0.01, "compliance": 1e-4},
            "sweep_type": 1,
            # 적분시간 = KITE의 "Speed"에 해당. 실제 랩 측정 파일(example/15s_1)이
            # Speed=Normal 이었으므로 그에 맞춰 Medium(2)을 기본으로 둔다.
            # (기존 기본값 Short(1)=Fast 라서 평소보다 측정이 빨리 끝났던 것)
            "integration": {"mode": 2, "delay": 0, "filter": 0, "plc": 1.0},
            "resolution_digits": 6,
            "range_mode": "RI",       # auto / RI / RG
            "range_A": 1e-4,          # 100 uA — 실제 KITE 측정 파일과 동일

            "range_dark_same": True,
        }
    },
    "active_preset": "default",
}

# HID 장치라 포트/보드레이트 개념이 없다 — 파장 -> BioLED 채널 번호만 있으면 됨.
#
# ⚠ 기본값은 **전부 1번 포트**다. 예전 기본값은 파장 순서대로 1~8번을 배정했는데,
#   이건 8채널 장비를 가정한 것이라 실제 장비에서 거의 항상 틀렸다. 실측 사례:
#   2채널 장비(BLS)에 LED를 1번 포트 하나에만 꽂아 쓰는데, 940 nm는 1번으로
#   배정돼 불이 들어오고 850 nm는 2번으로 배정돼 조용히 안 들어왔다. 2번은 장비에
#   실제로 있는 채널이라 _check_channel 도 못 걸러낸다("포트는 있는데 아무것도
#   안 꽂혀 있다"는 건 소프트웨어가 알 방법이 없다). 게다가 드롭다운 표시가
#   "8: 940 nm"라서 8번 포트로 나갈 것처럼 보이는데 실제로는 1번이었다 — 그
#   숫자는 엑셀 브래킷 코드지 포트 번호가 아니다.
#   전부 1번이면 최소한 "LED가 꽂힌 포트"일 확률이 가장 높고, 채널이 몇 개인
#   장비든 1번은 반드시 존재한다. 포트를 여러 개 쓰는 환경에서만 상단
#   'LED 포트 배정'에서 바꾸면 된다.
DEFAULT_BIOLED_SETTINGS = {
    "channels": {wl: {"channel": 1} for wl in WAVELENGTHS},
}
DEFAULT_OD = "OD0"
# 프리셋을 파장 -> OD(ND필터 값) -> [{"label","percent"}, ...] 로 묶어둔다.
# OD는 "ND 필터를 쓰냐 안 쓰냐, 어떤 OD 값이냐"에 따라 세기(%)가 실제로 내는
# 광량이 달라지기 때문에 구분이 필요하다(ND 필터 자체는 사람이 수동으로 낀다).
DEFAULT_BIOLED_PRESETS = {wl: {} for wl in WAVELENGTHS}


def normalize_led_presets(presets):
    """예전(OD 구분 없는 평면 리스트) 포맷으로 저장된 파일을 만나면
    {"OD0": [...]}로 감싸 새 포맷과 호환되게 만든다 — 데이터 손실 없이."""
    for wl, v in list(presets.items()):
        if isinstance(v, list):
            presets[wl] = {DEFAULT_OD: v} if v else {}
    return presets


HELP_TEXT = """\
⚠ 이 프로그램은 아직 파일럿(베타) 단계입니다.
   실기 연결과 기본 I-V 스윕은 확인되었지만, BioLED 실측·I-T 탭·엣지 케이스는
   아직 검증 중입니다. 이상 동작이 보이면 로그 창 내용을 그대로 기록해두세요.


1. 실행 전 준비물
────────────────
  - K4200에서 KITE를 완전히 종료하고 KXCI를 실행해 둘 것 (동시 실행 불가)
  - 32비트 파이썬으로 실행: 터미널에서
        py -3.13-32 pd_iv_station.py
  - 처음 한 번은 패키지 설치 필요(32비트 파이썬 기준):
        py -3.13-32 -m pip install openpyxl
    (pyserial은 더 이상 필요 없음 — 아래 참고)
  - BioLED(BLS-SA02-U)는 시리얼(COM 포트) 장치가 아니라 **USB HID 장치**다
    (Mightex 공식 SDK 매뉴얼에 명시된 사실). 그래서 장치관리자에 COM 포트로
    절대 안 뜨고, "포트 번호를 입력"하는 절차 자체가 없다 — 그냥 USB로
    연결하고 오른쪽 위 "BioLED 연결" 버튼만 누르면 된다. 내부적으로는 Mightex
    공식 SDK DLL(Mightex_BLSDriver_SDK.dll + HIDDLL.dll, 이 파일과 같은
    폴더에 있어야 함)을 ctypes로 직접 호출한다.
  - ⚠ BLS 전용 소프트웨어(BioLEDController.exe)가 이미 켜져 있으면 장치를
    독점 사용 중이라 이 프로그램이 못 엽니다 — 연결하기 전에 완전히 종료할 것.
  - 개별 연결 점검: cli_tools\\bls_dll_test.py
  - 프리셋(세기 %) 등록은 cli_tools\\bioled_controller.py를 한 번 열어 등록해
    두면 이 프로그램 I-V 탭에서 그대로 불러온다(같은 bioled_presets.json 공유).


2. 창 오른쪽 위
──────────────
  - 맨 오른쪽 "Dry-run / 실측 모드": 누를 때마다 바뀐다. Dry-run이면 실제
    명령을 장비로 보내지 않고 로그만 찍는다. 실제로 재려면 "실측 모드"여야
    한다. 연결한 뒤에 바꿨다면 장비를 해제했다가 다시 연결할 것.
  - "4200 / BioLED / 2400": 누르면 연결하고, 연결된 뒤 누르면 해제한다.
    "모두 해제"는 광원을 끄고 세 장비의 연결을 한꺼번에 해제한다.
    ●(초록)이면 연결된 상태다. 4200 연결에 성공하면 로그에
        [4200] 연결 (DLL): ret=1, socket_err=0
        [4200] 응답: KI4200 V9.1-SP1
    가 뜨면 정상. ret=1이 정상이고 0이 아니라는 점 주의(직관과 반대).


3. 탭별 사용법
──────────────
  [I-V 측정] — 왼쪽을 위에서 아래로: 세션 → 광원 A·B → Range → 측정.
    - "새 세션 시작"을 먼저 눌러야 측정 버튼들이 동작한다(세션 = 하나의
      샘플에 대한 측정 묶음, sessions\\폴더에 즉시 CSV로 백업됨).
    - 파장 드롭다운은 "8: 940 nm"처럼 분석 앱 브래킷 코드 번호를 같이 보여주고,
      큰 파장(940)이 위로 오도록 정렬돼 있다.
    - ⚠ 헷갈리기 쉬운 두 가지 번호 구분:
        · 파장 목록의 "8: 940 nm" 앞 번호 = **브래킷 코드**.
          엑셀 파일명 (샘플명)[dd8].xlsx 에 들어가고, 분석 앱이 이 글자로
          트레이스가 무슨 파장인지 복원한다. 고정값이라 건드릴 일이 없다.
        · 설정 탭 "LED 포트 배정" = **BioLED 하드웨어의 출력 포트 번호**.
          그 파장 LED 케이블을 본체 몇 번 포트에 꽂았는지를 알려주는 값이다.
          케이블을 다른 포트로 옮겨 꽂았을 때만 바꾸면 된다.
    - "OD(ND필터)" 칸으로 세기 프리셋을 OD별로 나눠 관리한다. ND 필터는
      사람이 손으로 끼우는 것이라 프로그램이 알 수 없지만, 같은 %라도 OD가
      다르면 실제 광량이 다르므로 "이 파장 · 이 OD"로 묶어서 등록해야
      나중에 헷갈리지 않는다. 새 OD 값(예: OD2)은 그 칸에 직접 입력하고
      "프리셋 추가"를 누르면 새로 생긴다.

    - ★ A(BioLED) 칸의 슬라이더 — BioLED 전용 소프트웨어를 따로 띄울 필요 없이
      여기서 바로 광량을 맞춘다. 사용 순서:
        ① 파장·OD 선택 → ② "켜기" → ③ 슬라이더를 드래그하거나 숫자칸을
        클릭하고 ↑/↓ 키로 0.1 %씩 미세조정 (BioLED에 즉시 반영됨)
        → ④ 파워미터가 원하는 값(예: 1 mW)을 가리키면
        → ⑤ "프리셋 추가" → 이름만 입력(예: `1 mW`)
      **세기를 다시 타이핑할 필요가 없다** — 지금 슬라이더에 있는 값이 그대로
      저장된다. 이름 입력창은 **커서가 자동으로 들어가 있어** 바로 타이핑하면
      되고, Enter로 확인 / Esc로 취소된다.
      · 켠 상태에서 파장을 바꾸면 이전 파장은 자동으로 꺼진다(광원 하나만 켜짐).
      · 측정을 실행하면 측정 쪽이 광원을 제어하고 끝나면 꺼지므로, 실시간
        조절도 자동으로 해제된다.
    - 프리셋은 cli_tools\\bioled_controller.py와 같은 파일을 공유하므로 거기서
      등록한 것도 그대로 보인다(그쪽도 OD별로 나뉘어 있다). 파장·OD를 바꾸면
      그 조합에 등록된 프리셋만 자동으로 드롭다운에 나타난다.
    - "값만 수정": 프리셋을 고르고 파워미터를 보며 세기(% 또는 mA)를 맞춘 뒤
      누르면, 이름은 그대로 두고 값만 지금 값으로 바뀐다. 배치마다 세기를 다시
      맞출 때 쓴다. 이름 수정과 삭제도 프리셋을 고른 뒤 누른다.
    - Dark 세 가지와 광원 A / B / A+B 단추로 한 트레이스씩 쌓는다.
    - 가운데 그래프에 측정된 트레이스가 |전류| 로그스케일로 즉시 겹쳐 그려진다
      (KITE 화면처럼 누적해서 볼 수 있다). 전류가 정확히 0으로 읽히면 그래프
      맨 아래에 평평한 선으로 표시된다(사라지지 않음 — "0으로 측정됐다"는
      뜻이지 "그래프가 고장났다"는 뜻이 아니다).
    - 목록에서 줄을 눌러 체크(☑)하면: 보기·숨기기 / 삭제(여러 개 가능) / 라벨 수정 / 위·아래로 이동이
      가능하다. 실제 4200(KITE)은 실행·Append만 되고 중간 삭제나 시트 이름
      바꾸기가 안 되지만, 이 프로그램은 엑셀 파일을 우리가 직접 새로 만들기
      때문에 중간 트레이스를 지우거나 순서를 바꿔도 내보내기 결과에는 아무
      문제가 없다.
    - "엑셀 내보내기"를 누르기 전까지 위쪽 "샘플명" 입력란은 자유롭게 바꿀 수
      있고, 그 시점의 값이 파일명에 들어간다(세션 폴더 이름 자체는 세션을
      시작할 때 이름으로 고정되지만, 이건 내부 백업 폴더일 뿐 파일명과는 별개).
      목록 아래 "파일명"에 실제로 저장될 이름이 실시간으로
      미리 보인다.
    - 브래킷 코드(예: dd4)는 분석 앱(pd_app)이 트레이스 라벨을 복원하는 데
      쓰는 코드다. 라벨을 바꾸거나 순서를 바꾸면 자동으로 다시 계산된다.

  [I-T 측정] — 시간에 따른 전류 측정.
    · 다크만: 측정 시간(예: 120초)을 넣고 시작. 광원은 한 번도 켜지 않는다.
    · 광원 켜고 끄기 반복: 파장·OD에 등록한 세기 프리셋을 낮은 것부터 사용.
      Range를 '자동'으로 두면 시작 전에 가장 강한 세기를 약 3초 켠다.
    · 듀얼광: 고정광을 켜 둔 채 점멸광을 약한 세기부터 켜고 끈다.
      '세기 고르기'에서 쓸 프리셋을 고른다. 고정광을 여러 개 고르거나 Bias를
      "-1, 1"처럼 넣으면 차례로 측정하고, 하나가 끝날 때마다 저장한다.
      Range는 고정값만 쓴다(기본 10uA). 그래프 위 막대로 순서를 확인할 것.
    · 자동: 측정 프리셋(여러 단계의 목록)을 체크하고 시작하면 위에서부터 끝까지
      재고 엑셀로 저장한다. 세기는 프리셋 '이름'으로 찾으므로 "값만 수정"으로
      다시 맞추면 그대로 따라간다. 표의 줄을 눌러 그 단계를 빼거나, 고른 줄부터
      시작할 수 있다. 데모는 "데모 세기"에서 3개씩 정한 뒤에 시작한다.
    · 측정이 끝나면 CSV가 자동 저장되고 그래프에 겹쳐 그려진다.
    · 새 소자를 잴 때는 '새 I-T 세션 시작'을 누른다.

  [장비 · 측정 설정] 왼쪽, SMU 구성 — 소자에 실제로 연결된 배선대로 채널을 정의하는 곳.
    - 채널/사용/전압이름/전류이름/소스모드/소스함수를 채우고
      "4200에 적용(DE 전송)"을 누르면 그 즉시 장비에 채널 정의가 전송된다.
    - 전압/전류 "이름"은 반드시 6글자 이하! (Keithley 매뉴얼 제한, 넘기면
      조용히 Syntax Error가 나서 데이터가 안 잡힌다 — 6글자 넘으면 프로그램이
      자동으로 잘라주고 로그에 경고를 남긴다)
    - 소스모드를 Common(3)으로 바꾸면 소스함수가 자동으로 Constant(3)로
      고정된다 (매뉴얼 규칙).
    - 기본값은 실측 예시 파일에서 확인된 배선(SMU1=Common, SMU2=전압스윕)으로
      채워져 있다. 실제 소자 배선이 다르면 여기서 바꾸면 된다.
    - "설정 저장"을 누르면 station_config.json에 저장되어 다음 실행 때도
      그대로 유지된다.

  [장비 · 측정 설정] 오른쪽, 측정 설정 — Dark(음/양 분리 2회) / 광전류(한 번에 스윕) 값, 적분시간,
    분해능, Range I 방식을 정하는 곳. "프리셋"으로 이름 붙여 여러 세트를
    저장/전환할 수 있다(예: 저잡음용 vs 빠른측정용).
    - **적분시간(IT)**: 한 점을 잴 때 SMU가 신호를 얼마나 오래 평균化(적분)
      하는지. Short(가장 빠름, 노이즈 큼) → Medium → Long(가장 느림, 가장
      깨끗함) 순. 전원 노이즈(60Hz/50Hz)를 걸러내려고 PLC(Power Line Cycle)
      단위로 적분한다 — Custom을 쓰면 지연/필터/PLC를 직접 지정 가능.
    - **분해능(RS, 3~7 digits)**: 한 번 읽은 값의 유효자릿수. 낮으면(3자리)
      빠르고 거칠고, 높으면(7자리) 느리지만 미세한 전류 차이까지 구분된다.
      적분시간과 별개 설정이지만 둘 다 "느릴수록 깨끗하다"는 같은 트레이드오프.
    - **Range I**: 전류계가 사용할 고정 범위(예: 10uA). 이 범위를 넘는 전류가
      들어오면 컴플라이언스에 걸려 값이 그 이상 못 올라가고 클리핑된다 —
      그래서 광전류들의 최댓값보다는 크게, 그러나 노이즈 바닥을 위해 가능한
      한 작게 잡아야 한다(1번 프로토콜 규칙과 동일한 이유).
    - **컴플라이언스 확인**: 트레이스마다 CSV/엑셀에 "Status" 열이 같이
      저장된다. 각 점 앞에 KXCI가 붙이는 상태 코드('N'=Normal 추정, 그 외
      문자는 컴플라이언스/오버플로 가능성)를 그대로 옮겨 적은 것이다. 측정
      직후 로그에도 "⚠ N개 포인트 상태코드가 'N'이 아님"으로 요약되어 뜬다.
      ⚠ 정확한 코드별 의미는 아직 매뉴얼로 100% 확인 전이니, 애매하면
      Reference Manual의 상태 문자 표와 대조할 것.
    - Range I 모드: RI(즉시 고정)를 우선 시도하고, 장비가 문법 오류를 내면
      자동으로 RG(하한만 지정)로 바꿔 다시 보낸다 — 로그에
          ⚠ RI2 Syntax Error — RG2로 폴백
      이 보이면 정상 동작이다(에러가 아니라 자동 복구가 실행된 것). 이미
      실기에서 이 장비는 RG로 폴백해야 한다는 게 확인됐다.


4. 로그 읽는 법
───────────────
  - 일반 텍스트: 정상 진행 상황
  - "⚠"로 시작: 경고. 대부분 자동으로 복구되거나(RI→RG 폴백 등) 그냥 참고만
    하면 되는 것들이지만, 반복되면 원인을 봐야 한다.
  - "✘ 오류:": 실제로 동작이 중단된 경우. 메시지를 그대로 캡처해서 물어볼 것.
  - "[DO '이름'] raw=...": 장비가 실제로 돌려준 원본 응답. 트레이스가 "0점"
    으로 나오면 이 줄에 무엇이 찍혔는지가 원인 파악의 핵심 단서다.
  - "N개 포인트 상태코드가 'N'이 아님": 컴플라이언스/오버플로가 의심되는
    점이 있다는 뜻. CSV/엑셀의 Status 열에서 정확히 몇 번째 점인지 볼 수 있다.
  - 맨 아래 줄에 마지막 로그가 보인다(경고·오류는 빨간색). "로그 펼치기"를
    누르면 전체가 보이고, 펼친 상태는 다음 실행 때도 유지된다.


5. 문제가 생기면
────────────────
  - 이 파일과 같은 폴더의 HANDOFF_keithley_automation.md 에 지금까지 겪은
    문제/해결/실패 기록이 전부 있다. 특히 "3. 실패한 접근" 절에 적힌 방법은
    이미 안 되는 게 확인된 것들이니 다시 시도하지 말 것.
  - cli_tools\\kxci_dll_test.py 로 DLL 연결 자체만 따로 점검할 수 있다.


6. 광원 B (2400) / 듀얼광
─────────────────────────
  - 오른쪽 위에서 2400을 연결하고, I-V 탭의 B 칸에서 LED와 전류(mA)를
    정한다. 파워미터를 보며 맞춘 뒤 "프리셋 추가"로 이름을 붙여 저장한다.
  - B: 광원 B만 켜고 측정.  A+B: 위에서 고른 BioLED와 동시에 켜고 측정.
  - A → B → A+B: 같은 조건으로 세 번 이어서 측정. Dark는 따로 잰다.
  - 4 V로 부족하면 넘겨서 켤지 묻는다. "예"를 누르면 10 V까지 허용한다.
    두 LED를 함께 연결한 배선에서는 꺼진 LED에 전압이 걸리므로 주의할 것.
  - 창 맨 위 줄에 지금 켜진 빛이 항상 보인다. A는 보낸 설정값, B는 2400에서
    되읽은 전류다. 4 V를 넘으면 전압도 함께 적는다. 940·850 nm는 켜져 있어도 눈에 보이지 않는다.
  - 측정별 광원 조건은 세션 폴더의 light_log.csv에 남는다.
  - 프로그램이 멈추거나 GPIB가 빠지면 2400 앞면 OUTPUT 버튼으로 끈다.
"""


# ==========================================================
# GUI
# ==========================================================
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("PD 측정 스테이션 — Keithley 4200 + BioLED + 2400 LED")
        # 크기는 테마 적용 후 화면 배율에 맞춰 정한다(_apply_scaled_geometry)
        self.geometry("1280x900")
        # 이보다 좁으면 설정 탭의 SMU 표나 I-V 탭의 측정 단추가 잘린다
        self.minsize(1180, 680)

        self.station_cfg = load_json(STATION_CONFIG_FILE, DEFAULT_STATION_CONFIG)
        self.presets_cfg = load_json(STATION_PRESETS_FILE, DEFAULT_STATION_PRESETS)
        self.led_settings = load_json(BIOLED_SETTINGS_FILE, DEFAULT_BIOLED_SETTINGS)
        self.led_presets = normalize_led_presets(
            load_json(BIOLED_PRESETS_FILE, DEFAULT_BIOLED_PRESETS))
        self.it_cfg = load_json(IT_CONFIG_FILE, None)

        self.smu = None          # Keithley4200
        self.led = None          # BioLED
        self.tl = None           # LED2400 (광원 B)
        self.session = None      # Session
        self.it_session = None   # ITSession (I-T 탭)
        self._it_live = None     # I-T 측정 중 실시간으로 그릴 점
        self._it_live_total = 0.0
        self._it_now = None      # 진행 중인 I-T의 순서와 시작 시각 (막대 표시용)
        self._a_ctx = ("", "")   # 광원 A로 지금 쓰는 (파장 키, OD)
        self._tl_over = set()    # 전압 제한을 넘겨 켜도 된다고 허용한 광원 B (프로그램을 닫을 때까지)
        self.seq_cfg = auto.clean_config(load_json(IT_SEQ_FILE, None))   # 자동 측정 프리셋
        self._auto_running = False
        self._auto_rows = []     # 자동 측정 단계 표의 줄
        self._auto_from = 0      # 시작할 줄 번호
        self._auto_open = {}     # 멈춘 프리셋의 세션 (이어서 잴 때 쓴다)
        self._auto_stop_evt = threading.Event()     # '이 단계 끝나고 멈춤'
        self._it_started = ""    # 마지막 I-T 측정의 시작 시각
        self._bias_now = None    # I-T에서 지금 걸린 전압
        self.led_ramp_var = tk.StringVar(
            value=str(self.presets_cfg.get("led_ramp_s", LED_RAMP_DEFAULT_S)))
        self._comp_limit = {}    # Range를 낮추기 전의 (일부러 낮게 둔) 컴플라이언스
        self._it_dt = {}         # 측정 조건별 실제 점 간격(초)
        # Dry-run 상태를 껐다 켰다 했는데 앱을 재시작하면 기본값(True)으로
        # 되돌아가서 "분명 껐는데 왜 로그가 dry-run 형태로 나오지" 하고 혼란을
        # 겪을 수 있다 — station_config.json에 저장해 재시작해도 유지되게 함.
        self.dry_run = tk.BooleanVar(value=self.station_cfg.get("dry_run", True))
        self.dry_run.trace_add("write", lambda *_: self._on_dry_run_change())
        self.q = queue.Queue()   # 워커 스레드 -> UI 로그
        self.tl_store = self._load_tl_store()
        self.busy = False
        # 실시간 광원 세기 조절 상태 (슬라이더 드래그는 이벤트가 초당 수십 번
        # 발생하므로 debounce 후 마지막 값만 장치로 보낸다)
        self._live_after_id = None
        self._live_is_on = False
        self._live_wl = None     # 현재 실제로 출력 중인 파장(파장 전환 시 이전 채널 소등용)
        self._live_applying = False   # 스냅용 set()의 재진입 방지
        self._live_error = None       # 마지막 적용 실패 사유(예외 대신 여기 담음)
        self._busy_widgets = []       # 측정 중 잠글 위젯들
        self._abort_evt = threading.Event()   # '측정 중단' 요청 플래그
        self._live_partial = None     # 측정 중 실시간으로 그릴 부분 데이터

        # 디자인 토큰/테마 적용 (실패해도 기본 모양으로 그대로 동작)
        try:
            import ui_theme
            self.theme = ui_theme.apply(self)
            self._apply_scaled_geometry(ui_theme)
        except Exception as e:  # noqa: BLE001
            self.theme = {"ui": "TkDefaultFont", "plot": "TkDefaultFont",
                          "themed": False, "scale": 1.0}
            print(f"[테마] 적용 실패(무시하고 계속): {e}")

        self._build()
        self._on_dry_run_change()
        self._refresh_conn_ui()      # 시작 시 버튼/상태 표시를 미연결로 맞춤
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self._drain_after_id = self.after(150, self._drain_queue)

    def _on_dry_run_change(self):
        self.station_cfg["dry_run"] = self.dry_run.get()
        save_json(STATION_CONFIG_FILE, self.station_cfg)
        if self.dry_run.get():
            self.dry_banner.config(text="Dry-run (장비 없이 연습)",
                                   background="#fff3cd", foreground="#7a5b00")
        else:
            self.dry_banner.config(text="실측 모드", background="#f8d7da", foreground="#7a1c1c")

    # ---------- 공통 ----------
    def log(self, msg):
        self.q.put(str(msg))

    def _drain_queue(self):
        try:
            while True:
                msg = self.q.get_nowait()
                self.log_text.insert("end", msg + "\n")
                self.log_text.see("end")
                bad = "✘" in msg or "⚠" in msg
                self.log_last_lbl.config(text=msg.strip().split("\n")[0],
                                         fg="#c0392b" if bad else "#1a1a1a")
        except queue.Empty:
            pass
        self._refresh_light_strip()
        self._drain_after_id = self.after(150, self._drain_queue)

    def _apply_scaled_geometry(self, ui_theme):
        """창·최소 크기를 화면 배율에 맞게 키운다.

        DPI 인식을 켜면 1논리픽셀 = 1실제픽셀이 되어 예전 픽셀값 그대로는
        150% 모니터에서 창이 2/3 크기로 쪼그라든다. 그래서 배율만큼 곱해준다.
        화면보다 커지지 않도록 상한도 둔다."""
        sc = self.theme.get("scale", 1.0)
        w, h = int(1360 * sc), int(860 * sc)
        mw, mh = int(1180 * sc), int(680 * sc)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(w, sw - 40), min(h, sh - 80)
        self.geometry(f"{w}x{h}")
        self.minsize(min(mw, sw - 40), min(mh, sh - 80))

    def _center_dialog(self, win):
        """팝업을 메인 창 한가운데에 띄운다.

        위치를 지정하지 않으면 Windows가 화면 좌측 상단 근처에 배치해서,
        큰 모니터에서는 눈이 한참 이동해야 한다."""
        win.update_idletasks()
        w, h = win.winfo_width(), win.winfo_height()
        if w <= 1:                       # 아직 배치 전이면 요청 크기를 쓴다
            w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        px, py = self.winfo_rootx(), self.winfo_rooty()
        pw, ph = self.winfo_width(), self.winfo_height()
        x, y = px + (pw - w) // 2, py + (ph - h) // 3   # 살짝 위쪽이 보기 편하다
        # 화면 밖으로 나가지 않게
        x = max(0, min(x, self.winfo_screenwidth() - w))
        y = max(0, min(y, self.winfo_screenheight() - h))
        win.geometry(f"+{x}+{y}")

    def _register_busy_widget(self, w):
        """측정 중 잠글 위젯 등록. 측정과 무관한 것(로그창, 그래프, 폴더 열기)은
        등록하지 않아 측정 중에도 계속 볼 수 있게 한다."""
        self._busy_widgets.append(w)
        return w

    def _set_busy_ui(self, busy, what=""):
        """측정 중임을 화면에 표시하고 조작 버튼을 잠근다."""
        for w in self._busy_widgets:
            try:
                w.state(["disabled"] if busy else ["!disabled"])
            except Exception:  # noqa: BLE001 — 파괴된 위젯 등
                pass
        # 중단 버튼만 반대로 — 측정 중에 눌러야 하는 버튼이다 (I-V 탭, I-T 탭)
        self.auto_stop_btn.state(["!disabled"] if busy and self._auto_running
                                 and not self._auto_stop_evt.is_set() else ["disabled"])
        for btn in (self.abort_btn, self.it_abort_btn):
            try:
                btn.state(["!disabled"] if busy and not self._abort_evt.is_set()
                          else ["disabled"])
            except Exception:  # noqa: BLE001
                pass
        for lbl in (self.busy_lbl, self.it_busy_lbl):
            if busy:
                lbl.config(text=f"● 측정 중… {what}".rstrip(),
                           background="#fff3cd", foreground="#7a5b00")
            else:
                # 빈 문자열은 tk가 색 이름으로 해석해 오류를 낸다 — 생성 시점의
                # 기본 배경색을 기억해뒀다가 그 값으로 되돌린다.
                lbl.config(text="○ 대기", background=self._busy_lbl_bg,
                           foreground="#666")
        if not busy:
            self._refresh_it_plan()     # 지금 시각 선을 지우고 다음 순서를 보인다

    def abort_measurement(self):
        """진행 중인 측정을 중단한다.

        워커 스레드를 강제로 죽이지 않는다(장비가 어중간한 상태로 남는다).
        대신 플래그를 세우고, 측정 루프가 안전한 지점에서 스스로 빠져나오며
        장비에 ME6(중단)를 보내고 광원을 끄도록 한다."""
        if not self.busy:
            return
        if not messagebox.askyesno(
                "측정 중단",
                "진행 중인 측정을 중단할까요?\n\n"
                "중단된 측정은 트레이스로 저장되지 않습니다.\n"
                "(광원은 자동으로 꺼집니다)",
                icon="warning", default="no"):
            return
        self._abort_evt.set()
        self.log("■ 측정 중단 요청 — 안전한 지점에서 정지합니다…")
        self.abort_btn.state(["disabled"])   # 중복 클릭 방지
        self.it_abort_btn.state(["disabled"])

    def _run_worker(self, fn, *args, what=""):
        if self.busy:
            messagebox.showwarning("측정 중", "이전 측정이 아직 끝나지 않았습니다.")
            return
        # 어떤 측정이든 시작 전에 수동으로 켜 둔 광원 B를 끈다 (Dark 오염 방지)
        if self.tl and self.tl.active:
            if not self._tl_try("광원 B 끄기 실패 — 측정을 시작하지 않았습니다", self.tl.off):
                return
            self._tl_show()
            self.log("[2400] 측정 시작 전 광원 B를 껐습니다")
        self._save_last_used()   # 측정을 시작한 설정값을 다음 실행 때 복원하도록 저장
        self.busy = True
        self._busy_what = what
        self._abort_evt.clear()
        self._set_busy_ui(True, what)

        def _wrap():
            try:
                fn(*args)
            except MeasurementAborted:
                # 사용자가 의도한 중단이므로 오류가 아니다
                self.log("■ 측정을 중단했습니다. (이 측정은 저장되지 않음)")
            except Exception as e:  # noqa: BLE001
                self.log(f"✘ 오류: {e}")
            finally:
                # 중단이든 오류든 광원은 반드시 끈다 (소자 보호)
                try:
                    if self._live_is_on or self._live_wl:
                        self.after(0, self.live_off)
                except Exception:  # noqa: BLE001
                    pass
                self.busy = False
                self._abort_evt.clear()
                # UI 조작은 반드시 메인 스레드에서
                self.after(0, lambda: self._set_busy_ui(False))

        threading.Thread(target=_wrap, daemon=True).start()

    def _build(self):
        # 맨 아래: 로그 한 줄. '펼치기'를 누르면 전체 로그가 보인다 (모든 탭 공용).
        self._build_log_bar()
        self._build_light_strip()

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=8, pady=(6, 0))
        self.nb = ttk.Notebook(body)
        self.nb.pack(fill="both", expand=True)
        # I-V·I-T 탭이 설정 탭의 변수를 쓰므로 설정부터 만들고, 보이는 순서는 뒤에 정한다
        self._build_tab_help()
        self._build_tab_setup()
        self._build_tab_run()
        self._build_tab_it()
        for pos, tab in enumerate((self._run_tab, self._it_tab, self._setup_tab)):
            self.nb.insert(pos, tab)
        self.nb.select(self._run_tab)
        self._show_log(bool(self.station_cfg.get("log_open", False)))
        self.nb.bind("<<NotebookTabChanged>>",
                     lambda e: self._show_log(self._log_open), add="+")

        # 오른쪽 위: 장비 연결과 Dry-run. 탭 줄의 빈 자리에 올려 세로 공간을 아낀다.
        bar = ttk.Frame(body)
        bar.place(relx=1.0, y=0, anchor="ne")
        self.smu_btn = ttk.Button(bar, text="○ 4200 연결", command=self.toggle_smu)
        self.led_btn = ttk.Button(bar, text="○ BioLED 연결", command=self.toggle_led)
        self.tl_btn = self._register_busy_widget(
            ttk.Button(bar, text="○ 2400 연결", command=self.toggle_tl))
        self.all_off_btn = self._register_busy_widget(
            ttk.Button(bar, text="모두 해제", width=-1, command=self.disconnect_all))
        for b in (self.smu_btn, self.led_btn, self.tl_btn, self.all_off_btn):
            b.pack(side="left", padx=2)
        # 실측/Dry-run 표시이자 전환 단추. 글자와 색은 _on_dry_run_change가 정한다.
        self.dry_banner = tk.Label(bar, padx=12, pady=5, cursor="hand2", font=("", 9, "bold"))
        self.dry_banner.bind("<Button-1>", lambda e: self._toggle_dry_run())
        self.dry_banner.pack(side="left", padx=(8, 0))
        self._tl_show()

    def _toggle_dry_run(self):
        if self.busy:
            messagebox.showinfo("측정 중", "측정이 끝난 뒤에 바꿀 수 있습니다.")
            return
        self.dry_run.set(not self.dry_run.get())

    # ---------- 지금 켜진 빛 (모든 탭 공용) ----------
    def _build_light_strip(self):
        strip = ttk.Frame(self, padding=(14, 7, 14, 0))
        strip.pack(side="top", fill="x")
        self.light_lbls = {}
        for key, side in (("A", "left"), ("B", "left"), ("both", "left"), ("bias", "right")):
            lbl = tk.Label(strip, font=("", 11, "bold"), anchor="w")
            lbl.pack(side=side, padx=(0, 22) if side == "left" else 0)
            self.light_lbls[key] = lbl
        self._strip_now = None
        self._refresh_light_strip()

    def _light_texts(self):
        """상태 띠에 적을 {칸: (글자, 색)}. 손으로 켰든 측정이 켰든 장비에 보낸 명령을 따른다."""
        out = {}
        lit = dict(self.led.lit) if self.led is not None else {}
        if self.led is None:
            out["A"] = ("○ A 미연결", "#999")
        elif not lit:
            out["A"] = ("○ A 꺼짐", "#777")
        else:
            wl, od = self._a_ctx
            name, pct = PRETTY_LABEL.get(wl, "BioLED"), next(iter(lit.values()))
            label = next((q["label"] for q in self.led_presets.get(wl, {}).get(od, [])
                          if abs(q["percent"] - pct) < 0.05), "")
            level = f"{label} ({pct:g} %)" if label else f"{pct:g} %"
            out["A"] = (f"● A {name} · {od} · {level} 설정값"
                        + (" · 눈에 안 보임" if name in INVISIBLE else ""),
                        LIGHT_COLORS.get(name, UI_OK))
        tl = self.tl
        led, last = (tl.active, tl.last) if tl is not None else (None, None)
        if tl is None:
            out["B"] = ("○ B 미연결", "#999")
        elif not led:
            out["B"] = ("○ B 꺼짐", "#777")
        else:
            text = f"● B {led} nm · "
            if last is None:
                text += "켜는 중"
            else:
                name = self._b_name(led, last[1])
                text += (f"{name} · " if name else "") + f"{abs(last[1]) * 1e3:.4g} mA"
                lim = self.tl_store.led(led)["compliance_v"]
                if abs(last[0]) > lim:
                    text += f" · ⚠ {abs(last[0]):.2f} V ({lim:g} V 초과)"
            out["B"] = (text, LIGHT_COLORS.get(f"{led} nm", UI_OK))
        out["both"] = ("A+B 동시 조사 중" if lit and led else "", "#c53a17")
        out["bias"] = ("" if self._bias_now is None else f"Bias {self._bias_now:+g} V", "#1a1a1a")
        return out

    def _refresh_light_strip(self):
        now = self._light_texts()
        if now != self._strip_now:
            self._strip_now = now
            for key, (text, color) in now.items():
                self.light_lbls[key].config(text=text, fg=color)

    def _build_log_bar(self):
        line = ttk.Frame(self, padding=(10, 3))
        line.pack(side="bottom", fill="x")
        self.log_toggle_btn = ttk.Button(line, style="Small.TButton", command=self._toggle_log)
        self.log_toggle_btn.pack(side="right")
        ttk.Label(line, text="로그", style="Muted.TLabel").pack(side="left", padx=(0, 8))
        self.log_last_lbl = tk.Label(line, anchor="w", text="")
        self.log_last_lbl.pack(side="left", fill="x", expand=True)
        self._log_box = box = ttk.Frame(self, padding=(8, 4, 8, 0))
        sb = ttk.Scrollbar(box, orient="vertical")
        self.log_text = tk.Text(box, height=11, wrap="word", yscrollcommand=sb.set)
        sb.config(command=self.log_text.yview)
        sb.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        self._log_line, self._log_open, self._log_hosts = line, False, {}

    def _show_log(self, on):
        self._log_open = on
        if on:
            # I-V·I-T 탭에서는 그래프 아래에만 펼쳐 왼쪽 조작 칸을 가리지 않는다
            tab = self.nb.nametowidget(self.nb.select()) if hasattr(self, "nb") else None
            host = self._log_hosts.get(tab)
            if host is not None:
                self._log_box.pack(in_=host, side="bottom", fill="x", before=host.winfo_children()[0])
                self._log_box.lift()
            else:
                self._log_box.pack(in_=self, side="bottom", fill="x", after=self._log_line)
            self.after_idle(self.log_text.see, "end")
        else:
            self._log_box.pack_forget()
        self.log_toggle_btn.config(text="로그 접기 ▾" if on else "로그 펼치기 ▴")

    def _toggle_log(self):
        self._show_log(not self._log_open)
        self.station_cfg["log_open"] = self._log_open
        save_json(STATION_CONFIG_FILE, self.station_cfg)

    # ---------- 화면 조각 (I-V 탭·I-T 탭 공용) ----------
    @staticmethod
    def _line(parent):
        return tk.Frame(parent, background="#e3deda", width=1, height=1)

    def _section(self, parent, title="", mark="", gap=5):
        """왼쪽 조작 칸의 한 구획. 상자 대신 얇은 선으로 나눈다. (본문, 제목 줄)을 준다."""
        box = ttk.Frame(parent)
        box.pack(fill="x", pady=(0, gap))
        self._line(box).pack(fill="x", pady=(0, 6))
        head = ttk.Frame(box)
        if title:
            head.pack(fill="x", pady=(0, 3))
            if mark:
                ttk.Label(head, text=mark, style="Accent.TLabel").pack(side="left", padx=(0, 6))
            ttk.Label(head, text=title, style="Head.TLabel").pack(side="left")
        return box, head

    def _row(self, parent, pady=(0, 4)):
        f = ttk.Frame(parent)
        f.pack(fill="x", pady=pady)
        return f

    def _button_row(self, parent, items, lock=False):
        """폭을 똑같이 나눈 작은 단추 한 줄."""
        row = self._row(parent, pady=(5, 0))
        for k, (text, cmd) in enumerate(items):
            b = ttk.Button(row, text=text, style="Small.TButton", command=cmd, width=-1)
            b.pack(side="left", fill="x", expand=True, padx=(0 if k == 0 else 4, 0))
            if lock:
                self._register_busy_widget(b)
        return row

    def _status_row(self, parent):
        """측정 상태 + 중단 단추."""
        row = self._row(parent, pady=(2, 0))
        # 중단 단추는 busy 위젯으로 등록하면 안 된다 (측정 중에 눌러야 하므로)
        btn = ttk.Button(row, text="■ 측정 중단", command=self.abort_measurement)
        btn.pack(side="right", fill="y")
        btn.state(["disabled"])
        lbl = tk.Label(row, text="○ 대기", anchor="w", justify="left", padx=6, pady=4,
                       font=("", 9, "bold"), fg="#666",
                       wraplength=int(215 * self.theme.get("scale", 1.0)), height=2)
        lbl.pack(side="left", fill="both", expand=True, padx=(0, 6))
        return lbl, btn

    def _left_column(self, frame):
        """왼쪽 조작 칸. 화면이 낮아도 측정 단추가 잘리지 않게 아래 칸을 먼저 놓는다."""
        left = ttk.Frame(frame, width=int(388 * self.theme.get("scale", 1.0)))
        left.pack(side="left", fill="y", padx=(0, 10))
        left.pack_propagate(False)
        bottom = ttk.Frame(left)
        # 화면이 낮으면 위쪽 칸만 스크롤한다 (측정 단추는 항상 바닥에 보인다)
        host = ttk.Frame(left)
        cv = tk.Canvas(host, highlightthickness=0, background=ttk.Style(self).lookup("TFrame", "background"),
                       width=1, height=1)
        left._sb = ttk.Scrollbar(host, orient="vertical", command=cv.yview)
        cv.config(yscrollcommand=left._sb.set)
        cv.pack(side="left", fill="both", expand=True)
        upper = ttk.Frame(cv)
        win = cv.create_window(0, 0, window=upper, anchor="nw")
        cv.bind("<Configure>", lambda e: cv.itemconfig(win, width=e.width))
        left._host, left._cv = host, cv
        return left, upper, bottom

    def _pack_left(self, left, upper, bottom):
        """공간이 넉넉하면 위에서부터 이어 붙이고, 모자라면 측정 칸을 바닥에 고정한다."""
        host, cv, sb = left._host, left._cv, left._sb

        def place(_e=None):
            need = upper.winfo_reqheight()
            cv.config(height=need, scrollregion=(0, 0, 1, need))
            tight = need + bottom.winfo_reqheight() > left.winfo_height() > 1
            if getattr(left, "_tight", None) == tight:
                return
            left._tight = tight
            host.pack_forget()
            bottom.pack_forget()
            if tight:
                bottom.pack(side="bottom", fill="x", pady=(4, 0))
                sb.pack(side="right", fill="y", before=cv)
                host.pack(side="top", fill="both", expand=True)
            else:
                sb.pack_forget()
                cv.yview_moveto(0)
                host.pack(side="top", fill="x")
                bottom.pack(side="top", fill="x")

        def wheel(e):
            # 숫자 칸·목록 위에서는 값이 바뀌므로 스크롤하지 않는다
            if left._tight and str(e.widget).startswith(str(upper)) and \
                    e.widget.winfo_class() not in ("TSpinbox", "TCombobox", "TScale"):
                cv.yview_scroll(-1 if e.delta > 0 else 1, "units")
        self.bind_all("<MouseWheel>", wheel, add="+")
        left.bind("<Configure>", place)
        upper.bind("<Configure>", place)
        left._tight = None
        place()

    def _entry(self, parent, label, var, width=6, unit=""):
        ttk.Label(parent, text=label, style="Muted.TLabel").pack(side="left")
        e = ttk.Entry(parent, textvariable=var, width=width)
        e.pack(side="left", padx=(4, 3 if unit else 10))
        if unit:
            ttk.Label(parent, text=unit, style="Muted.TLabel").pack(side="left", padx=(0, 8))
        return e

    def _export_box(self, parent, name_lbl_text, dir_var, choose, open_, export, readonly=False):
        """오른쪽 아래 내보내기 구획. 파일명 라벨을 돌려준다."""
        reg = self._register_busy_widget
        box = ttk.Frame(parent)
        box.pack(side="bottom", fill="x", pady=(6, 0))
        self._line(box).pack(fill="x", pady=(0, 6))
        ttk.Label(box, text="내보내기", style="Head.TLabel").pack(anchor="w")
        lbl = ttk.Label(box, text=name_lbl_text, foreground="#555", justify="left",
                        wraplength=int(270 * self.theme.get("scale", 1.0)))
        lbl.pack(anchor="w", pady=(2, 3))
        ttk.Entry(box, textvariable=dir_var, state="readonly" if readonly else "normal").pack(fill="x")
        row = self._row(box, pady=(4, 4))
        for k, (text, cmd) in enumerate((("폴더 선택...", choose), ("폴더 열기", open_))):
            b = ttk.Button(row, text=text, style="Small.TButton", command=cmd)
            b.pack(side="left", fill="x", expand=True, padx=(0 if k == 0 else 4, 0))
            if readonly:
                reg(b)
        reg(ttk.Button(box, text="엑셀 내보내기", style="Accent.TButton", command=export)).pack(fill="x")
        return lbl

    # ---------- 연결 ----------
    # ⚠ 아래 두 핸들러는 `except Exception`이 아니라 `except BaseException`을
    # 쓴다. SystemExit/KeyboardInterrupt 같은 BaseException 직속 예외가 올라오면
    # tkinter 콜백 밖으로 조용히 빠져나가 **오류창도 없이 버튼이 먹통인 것처럼**
    # 보이기 때문. (실측 모드 연결 실패를 며칠간 못 찾은 원인이 정확히 이것)
    def connect_smu(self):
        if self.smu is not None:
            self.log("[4200] 이미 연결되어 있습니다")
            return
        self.log(f"[4200] 연결 중… {IP.decode()}:{PORT}")
        try:
            self.smu = Keithley4200(dry=self.dry_run.get(), log=self.log)
            self.log("[4200] 연결 완료")
            self._refresh_conn_ui()
        except BaseException as e:  # noqa: BLE001 — 위 주석 참조
            self.log(f"✘ Keithley 연결 실패: {type(e).__name__}: {e}")
            messagebox.showerror("연결 실패", f"{type(e).__name__}\n\n{e}")

    def connect_led(self):
        if self.led is not None:
            self.log("[LED] 이미 연결되어 있습니다")
            return
        self.log("[LED] 연결 중…")
        try:
            self.led = BioLED(dry=self.dry_run.get(), log=self.log)
            self.log("[LED] 연결됨")
            self._refresh_conn_ui()
            self._warn_channel_mapping(self.led.channels)
        except BaseException as e:  # noqa: BLE001
            self.log(f"✘ BioLED 연결 실패: {type(e).__name__}: {e}")
            messagebox.showerror(
                "BioLED 연결 실패",
                f"{type(e).__name__}\n\n{e}\n\nBLS 박스 전원이 켜져 있는지, "
                "USB 케이블이 데이터선 포함인지, "
                "BioLEDController.exe가 완전히 종료됐는지 확인하세요.")

    # ---------- 연결/해제 토글 ----------
    def toggle_smu(self):
        if self.smu is None:
            self.connect_smu()
        else:
            if self.busy:
                messagebox.showwarning("측정 중", "측정이 진행 중입니다.\n"
                                                 "'측정 중단'을 먼저 누르세요.")
                return
            if not messagebox.askyesno(
                    "Keithley 연결 해제",
                    "Keithley 4200 연결을 해제할까요?\n\n"
                    "해제해도 지금까지 측정한 트레이스는 남아 있고,\n"
                    "'4200 연결'을 다시 눌러 재연결할 수 있습니다.",
                    icon="question", default="no"):
                return
            self.disconnect_smu()

    def toggle_led(self):
        if self.led is None:
            self.connect_led()
        else:
            if self.busy:
                messagebox.showwarning("측정 중", "측정이 진행 중입니다.\n"
                                                 "'측정 중단'을 먼저 누르세요.")
                return
            extra = "\n\n⚠ 지금 광원이 켜져 있습니다 — 해제하면서 끕니다." if self._live_is_on else ""
            if not messagebox.askyesno(
                    "BioLED 연결 해제",
                    f"BioLED 연결을 해제할까요?{extra}",
                    icon="question", default="no"):
                return
            self.disconnect_led()

    def disconnect_smu(self):
        """Keithley만 개별 해제. (장비가 혼자 끊겼을 때 재연결용)"""
        if self.smu:
            try:
                self.smu.close()
            except Exception as e:  # noqa: BLE001
                self.log(f"⚠ Keithley 해제 중 오류(무시): {e}")
            self.smu = None
            self.log("[4200] 연결 해제됨")
        self._refresh_conn_ui()

    def disconnect_led(self):
        """BioLED만 개별 해제."""
        if self.led:
            # 해제 전에 실시간 출력부터 끈다 — 광원이 켜진 채 연결만 끊기면
            # 프로그램에서 더 이상 끌 방법이 없어진다.
            try:
                self.live_off()
            except Exception:  # noqa: BLE001
                pass
            for ch in list(self.led.lit):       # 측정이 켠 다른 포트도 남기지 않는다
                try:
                    self.led.off(ch)
                except Exception as e:  # noqa: BLE001
                    self.log(f"⚠ BioLED {ch}번을 끄지 못했습니다. 본체 전원을 확인하세요: {e}")
            try:
                self.led.close()
            except Exception as e:  # noqa: BLE001
                self.log(f"⚠ BioLED 해제 중 오류(무시): {e}")
            self.led = None
            self.log("[LED] 연결 해제됨")
        self._live_is_on = False
        self._live_wl = None
        self._refresh_conn_ui()

    def disconnect_all(self):
        try:
            if self.tl is not None:
                self.disconnect_tl()
        finally:
            self.disconnect_led()      # 광원부터 (소자 보호)
            self.disconnect_smu()

    def _refresh_conn_ui(self):
        """연결 상태에 맞게 오른쪽 위 단추를 갱신한다."""
        for btn, dev, name in ((self.smu_btn, self.smu, "4200"), (self.led_btn, self.led, "BioLED")):
            btn.config(text=f"● {name}" if dev is not None else f"○ {name} 연결",
                       style="On.TButton" if dev is not None else "TButton")
        self._refresh_live_state()

    def _warn_channel_mapping(self, nch):
        """지금 파장이 어느 포트로 나가는지 로그에 남기고, 장비 채널 수보다 큰
        번호로 배정된 파장이 있으면 미리 경고한다.
        (예전에는 없는 채널로 명령을 보내 ret=-1만 뜨고 원인을 알 수 없었다)

        배정을 항상 찍는 이유: 불이 안 들어올 때 원인이 "포트 배정"이라는 걸
        알아채기가 매우 어렵다. 드롭다운의 "8: 940 nm"는 엑셀 브래킷 코드고
        포트 번호가 아닌데, 둘 다 1~8이라 같은 것처럼 보인다. 실제로 940 nm가
        1번 포트로 나가는 것을 눈으로 확인할 수 있어야 한다."""
        chans = self.led_settings.get("channels", {})
        self.log("[LED] 파장 -> 포트 배정: " + ", ".join(
            f"{PRETTY_LABEL[wl]}=포트{chans.get(wl, {}).get('channel', '?')}"
            for wl in WAVELENGTHS if wl in PRETTY_LABEL))
        self.log("       (드롭다운의 '8: 940 nm' 앞 숫자는 엑셀 브래킷 코드이지 "
                "포트 번호가 아닙니다)")
        if not nch or nch <= 0:
            return
        bad = [PRETTY_LABEL[wl] for wl, info in self.led_settings.get("channels", {}).items()
               if wl in PRETTY_LABEL and info.get("channel", 0) > nch]
        if bad:
            self.log(f"[LED] ⚠ 이 장비는 채널이 {nch}개뿐인데 다음 파장이 그보다 큰 번호로 "
                    f"배정돼 있습니다: {', '.join(bad)} — 설정 탭의 'LED 포트 배정'에서 고치세요.")

    # ======================================================
    #  사용법
    # ======================================================
    def _build_tab_help(self):
        frame = ttk.Frame(self.nb, padding=10)
        self.nb.add(frame, text="사용법")

        box = ttk.Frame(frame)
        box.pack(fill="both", expand=True)
        scroll = ttk.Scrollbar(box, orient="vertical")
        text = tk.Text(box, wrap="word", yscrollcommand=scroll.set,
                       font=(self.theme.get("ui", ""), 10), padx=12, pady=10,
                       background="#ffffff", relief="flat",
                       spacing1=1, spacing3=3)
        scroll.config(command=text.yview)
        scroll.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        text.insert("1.0", HELP_TEXT)
        text.config(state="disabled")

    # ======================================================
    # 설정 탭 · SMU 구성
    # ======================================================
    def _build_tab_setup(self):
        """자주 바꾸지 않는 설정: SMU 구성, 스윕·Range, 광원 공통."""
        tab = ttk.Frame(self.nb, padding=10)
        self.nb.add(tab, text="장비 · 측정 설정")
        self._setup_tab = tab
        left, right = ttk.Frame(tab), ttk.Frame(tab)
        left.pack(side="left", fill="y", anchor="n")
        self._line(tab).pack(side="left", fill="y", padx=14)
        right.pack(side="left", fill="both", expand=True, anchor="n")
        self._build_smu_panel(left)
        self._build_light_panel(left)
        self._build_measure_panel(right)

    def _build_light_panel(self, parent):
        self._line(parent).pack(fill="x", pady=(10, 10))
        ttk.Label(parent, text="광원 · 연결", style="Head.TLabel").pack(anchor="w", pady=(0, 4))
        row = self._row(parent)
        ttk.Button(row, text="LED 포트 배정", command=self.edit_led_channels).pack(side="left")
        self._register_busy_widget(ttk.Button(
            row, text="OD별 Range I 설정", command=self.edit_od_ranges)).pack(side="left", padx=6)
        row = self._row(parent, pady=(4, 0))
        self._entry(row, "광원 서서히 켜기", self.led_ramp_var, 6, "초 (0 = 바로 켜기, 최대 5)")
        self.tl_single_var = tk.BooleanVar(value=self.tl_store.data.get("wiring") == "single")
        self._register_busy_widget(ttk.Checkbutton(
            parent, text="광원 B: LED를 하나씩 HI/LO에 연결함 (체크 해제 = HI 625, LO 530)",
            variable=self.tl_single_var, command=self._set_tl_wiring)).pack(anchor="w", pady=(4, 0))

    def _build_smu_panel(self, parent):
        ttk.Label(parent, text="SMU 구성", style="Head.TLabel").pack(anchor="w", pady=(0, 4))
        frame = ttk.Frame(parent)
        frame.pack(anchor="w")

        headers = ["채널", "사용", "전압이름", "전류이름", "소스모드", "소스함수",
                   "고정 출력값", "고정 컴플(A)"]
        for j, h in enumerate(headers):
            ttk.Label(frame, text=h, style="Muted.TLabel").grid(row=0, column=j, padx=3, pady=3)

        self.smu_rows = []
        chans = self.station_cfg["smu_channels"]
        mode_opts = ["1:전압원", "2:전류원", "3:Common"]
        func_opts = ["1:VAR1스윕", "2:VAR2스텝", "3:Constant", "4:VAR1'"]

        for i, c in enumerate(chans):
            r = i + 1
            ttk.Label(frame, text=str(c["ch"])).grid(row=r, column=0)
            use_var = tk.BooleanVar(value=c["enabled"])
            ttk.Checkbutton(frame, variable=use_var).grid(row=r, column=1)
            vname_var = tk.StringVar(value=c["vname"])
            ttk.Entry(frame, textvariable=vname_var, width=7).grid(row=r, column=2)
            iname_var = tk.StringVar(value=c["iname"])
            ttk.Entry(frame, textvariable=iname_var, width=7).grid(row=r, column=3)
            mode_var = tk.StringVar(value=mode_opts[c["mode"] - 1])
            mode_cb = ttk.Combobox(frame, textvariable=mode_var, values=mode_opts,
                                   width=10, state="readonly")
            mode_cb.grid(row=r, column=4)
            func_var = tk.StringVar(value=func_opts[c["func"] - 1])
            func_cb = ttk.Combobox(frame, textvariable=func_var, values=func_opts,
                                   width=11, state="readonly")
            func_cb.grid(row=r, column=5)
            cv_var = tk.DoubleVar(value=c.get("const_value", 0.0))
            ttk.Entry(frame, textvariable=cv_var, width=8).grid(row=r, column=6)
            cc_var = tk.DoubleVar(value=c.get("const_compliance", 1e-3))
            ttk.Entry(frame, textvariable=cc_var, width=9).grid(row=r, column=7)

            row = {"ch": c["ch"], "use": use_var, "vname": vname_var, "iname": iname_var,
                   "mode": mode_var, "func": func_var, "cv": cv_var, "cc": cc_var}
            self.smu_rows.append(row)

            def on_mode_change(_e=None, mv=mode_var, fv=func_var, fcb=func_cb):
                if mv.get().startswith("3"):
                    fv.set(func_opts[2])  # Common -> Constant 강제
                    fcb.config(state="disabled")
                else:
                    fcb.config(state="readonly")
            mode_cb.bind("<<ComboboxSelected>>", on_mode_change)
            on_mode_change()

        btns = ttk.Frame(frame)
        btns.grid(row=len(chans) + 1, column=0, columnspan=8, pady=10, sticky="w")
        ttk.Button(btns, text="설정 저장", command=self.save_smu_config).pack(side="left", padx=4)
        self._register_busy_widget(ttk.Button(btns, text="4200에 적용(DE 전송)",
                                              command=self.apply_smu_config)
        ).pack(side="left", padx=4)
        ttk.Label(frame, text="Common(3)을 고르면 소스함수는 자동으로 Constant(3)로 고정됩니다.",
                  foreground="gray").grid(row=len(chans) + 2, column=0, columnspan=8, sticky="w")

    def _collect_smu_channels(self):
        chans = []
        for row in self.smu_rows:
            mode = int(row["mode"].get().split(":")[0])
            func = int(row["func"].get().split(":")[0])
            if mode == 3:
                func = 3
            vname = row["vname"].get().strip() or f"V{row['ch']}"
            iname = row["iname"].get().strip() or f"I{row['ch']}"
            # 매뉴얼 표기 'BBBBBB'/'CCCCCC' = 6글자. 넘기면 DE 정의가 조용히
            # Syntax Error 날 수 있음(실기에서 확인) — 눈치채기 전에 여기서 자른다.
            if len(vname) > 6 or len(iname) > 6:
                self.log(f"    ⚠ 채널{row['ch']} 이름이 6자를 넘어 잘림: "
                        f"'{vname}'/'{iname}' -> '{vname[:6]}'/'{iname[:6]}'")
                vname, iname = vname[:6], iname[:6]
            chans.append({
                "ch": row["ch"], "enabled": row["use"].get(),
                "vname": vname, "iname": iname,
                "mode": mode, "func": func,
                "const_value": row["cv"].get(), "const_compliance": row["cc"].get(),
            })
        return chans

    def save_smu_config(self):
        self.station_cfg["smu_channels"] = self._collect_smu_channels()
        save_json(STATION_CONFIG_FILE, self.station_cfg)
        self.log("[설정] SMU 구성 저장됨")

    def apply_smu_config(self):
        if self.smu is None:
            messagebox.showwarning("미연결", "먼저 Keithley를 연결하세요.")
            return
        chans = self._collect_smu_channels()
        self._run_worker(self._apply_smu_config_worker, chans)

    def _apply_smu_config_worker(self, chans):
        self.smu.configure_channels(chans)
        self.log("[SMU] 채널 정의(DE) 전송 완료")

    def _sweep_channel(self, chans):
        cands = [c for c in chans if c["enabled"] and c["func"] == 1]
        if not cands:
            raise ValueError("VAR1(스윕) 채널이 설정되어 있지 않습니다 (설정 탭 SMU 구성에서 확인).")
        return cands[0]

    # ======================================================
    # 설정 탭 · 측정 설정
    # ======================================================
    def _build_measure_panel(self, frame):
        p = self._initial_measure_settings()

        def title(text, pady=(10, 3)):
            ttk.Label(frame, text=text, style="Head.TLabel").pack(anchor="w", pady=pady)

        # 스윕 조건 세 가지를 표 하나로
        title("스윕 조건", pady=(0, 4))
        grid = ttk.Frame(frame)
        grid.pack(anchor="w")
        for j, h in enumerate(("시작 V", "종료 V", "스텝 V", "컴플라이언스 A"), start=1):
            ttk.Label(grid, text=h, style="Muted.TLabel").grid(row=0, column=j, padx=3, sticky="w")
        self.mvars = {}
        for r, (key, text) in enumerate((("dark_neg", "Dark 0→−1V"), ("dark_pos", "Dark 0→+1V"),
                                         ("photo", "광전류 (한번에)")), start=1):
            ttk.Label(grid, text=text).grid(row=r, column=0, sticky="w", padx=(0, 8), pady=2)
            self.mvars[key] = {}
            for j, k in enumerate(("start", "stop", "step", "compliance"), start=1):
                var = tk.DoubleVar(value=p[key][k])
                ttk.Entry(grid, textvariable=var, width=10 if k == "compliance" else 8).grid(row=r, column=j, padx=3, pady=2)
                self.mvars[key][k] = var
        row = self._row(frame, pady=(5, 0))
        ttk.Label(row, text="스윕 타입").pack(side="left")
        self.sweep_type_var = tk.StringVar(value=SWEEP_OPTS[p["sweep_type"] - 1])
        ttk.Combobox(row, textvariable=self.sweep_type_var, values=SWEEP_OPTS,
                     width=10, state="readonly").pack(side="left", padx=(6, 0))

        title("적분시간 · 분해능")
        row = self._row(frame)
        self.it_mode_var = tk.StringVar(value=IT_OPTS[p["integration"]["mode"] - 1])
        ttk.Combobox(row, textvariable=self.it_mode_var, values=IT_OPTS,
                     width=22, state="readonly").pack(side="left", padx=(0, 12))
        ttk.Label(row, text="분해능 (3~7자리)").pack(side="left")
        self.resolution_var = tk.IntVar(value=p["resolution_digits"])
        ttk.Spinbox(row, from_=3, to=7, textvariable=self.resolution_var, width=4).pack(
            side="left", padx=(6, 0))
        row = self._row(frame)
        self.it_delay_var = tk.DoubleVar(value=p["integration"]["delay"])
        self.it_filter_var = tk.DoubleVar(value=p["integration"]["filter"])
        self.it_plc_var = tk.DoubleVar(value=p["integration"]["plc"])
        self._entry(row, "지연계수(0~100)", self.it_delay_var, 5)
        self._entry(row, "필터계수(0~100)", self.it_filter_var, 5)
        self._entry(row, "A/D 적분(PLC)", self.it_plc_var, 5)

        title("Range I")
        row = self._row(frame)
        self.range_mode_var = tk.StringVar(value=p["range_mode"])
        ttk.Combobox(row, textvariable=self.range_mode_var, values=["auto", "RI", "RG"],
                     width=6, state="readonly").pack(side="left")
        range_val_opts = [RANGE_LABELS[v] for v in FIXED_RANGES_A]
        self.range_val_var = tk.StringVar(value=RANGE_LABELS.get(p["range_A"], range_val_opts[0]))
        ttk.Combobox(row, textvariable=self.range_val_var, values=range_val_opts,
                     width=8, state="readonly").pack(side="left", padx=6)
        self.range_dark_same_var = tk.BooleanVar(value=p["range_dark_same"])
        ttk.Checkbutton(row, text="Dark도 동일 Range 적용",
                        variable=self.range_dark_same_var).pack(side="left", padx=(6, 0))
        self.rc_note_lbl = ttk.Label(frame, foreground="#555", justify="left", text="",
                                     wraplength=int(470 * self.theme.get("scale", 1.0)))
        self.rc_note_lbl.pack(anchor="w", pady=(2, 0))

        # Range ↔ 컴플라이언스 양방향 자동 보정 (KITE와 동일한 동작).
        # 위젯이 다 만들어진 뒤에 연결해야 초기화 도중 콜백이 터지지 않는다.
        self.range_mode_var.trace_add("write", lambda *_: self._sync_range_compliance("range"))
        self.range_val_var.trace_add("write", lambda *_: self._sync_range_compliance("range"))
        for key in ("dark_neg", "dark_pos", "photo"):
            self.mvars[key]["compliance"].trace_add(
                "write", lambda *_: self._sync_range_compliance("compliance"))
        self._sync_range_compliance("init")

        title("측정 설정 프리셋")
        row = self._row(frame)
        self.preset_name_var = tk.StringVar(value=self.presets_cfg["active_preset"])
        self.preset_combo = ttk.Combobox(row, textvariable=self.preset_name_var,
                                         values=list(self.presets_cfg["presets"].keys()),
                                         width=11, state="readonly")
        self.preset_combo.pack(side="left")
        for text, cmd in (("불러오기", self.load_preset), ("현재 프리셋에 저장", self.save_preset),
                          ("다른 이름으로 저장", self.save_preset_as)):
            ttk.Button(row, text=text, style="Small.TButton", width=-1,
                       command=cmd).pack(side="left", padx=(6, 0))

    def _current_range_A(self):
        for r in FIXED_RANGES_A:
            if RANGE_LABELS[r] == self.range_val_var.get():
                return r
        return FIXED_RANGES_A[0]

    def _sync_range_compliance(self, source):
        """Range I ↔ 컴플라이언스 양방향 자동 보정 (KITE와 동일한 동작).

        제약: 컴플라이언스 ≤ Range × 1.05. 고정 레인지(RI)일 때만 구속력이
        있으므로 그 모드에서만 값을 건드린다.
          - Range를 바꾸면  -> 범위를 넘는 컴플라이언스를 상한으로 클램프
          - 컴플라이언스를 바꾸면 -> 그걸 담을 수 있는 최소 Range로 상향
        Range는 스윕 3종이 공유하므로, 상향 판단은 **가장 큰 컴플라이언스**
        기준으로 한다.
        """
        if getattr(self, "_rc_syncing", False):
            return  # 한쪽을 고치면 다른 쪽 trace가 다시 불려 무한루프가 된다
        keys = ("dark_neg", "dark_pos", "photo")
        try:
            comps = {k: self.mvars[k]["compliance"].get() for k in keys}
            range_A = self._current_range_A()
        except Exception:  # noqa: BLE001 — 입력칸을 지우는 중이면 get()이 실패한다
            return

        if self.range_mode_var.get() != "RI":
            self.rc_note_lbl.config(
                text="※ 고정 레인지(RI)가 아니면 Range↔컴플라이언스 자동 보정을 하지 않습니다.")
            self._last_range_A = range_A
            return

        self._rc_syncing = True
        try:
            if source in ("range", "init"):
                cap = max_compliance_for(range_A)
                prev_A = getattr(self, "_last_range_A", None)
                raised = (source == "range" and prev_A is not None
                          and range_A > prev_A * (1 + 1e-9))
                for k in keys:
                    # Range를 키웠을 때, 이전 Range에 맞춰 둔 컴플라이언스(이전 Range의
                    # 95% 이상)는 같은 비율로 새 Range를 따라 올린다. 일부러 낮게 잡아 둔
                    # 값(95% 미만)은 소자 보호용일 수 있으므로 그대로 둔다.
                    if raised and comps[k] >= prev_A * 0.95 - 1e-30:
                        new_c = float(f"{comps[k] * range_A / prev_A:.6g}")
                        new_c = min(new_c, cap)
                        if abs(new_c - comps[k]) > 1e-30:
                            self.mvars[k]["compliance"].set(new_c)
                            self.log(f"[설정] {k} 컴플라이언스 {comps[k]:g} A → {new_c:g} A 자동 상향 "
                                    f"(Range {format_range_i(prev_A)} → {format_range_i(range_A)})")
                        continue
                    if comps[k] > cap * (1 + 1e-9):
                        self.mvars[k]["compliance"].set(cap)
                        self.log(f"[설정] {k} 컴플라이언스 {comps[k]:g} A → {cap:g} A 자동 조정 "
                                f"(Range {format_range_i(range_A)}의 105% 상한)")
            else:  # compliance
                need = max(comps.values())
                new_r = min_range_for(need)
                if new_r > range_A:
                    self.range_val_var.set(RANGE_LABELS[new_r])
                    self.log(f"[설정] 컴플라이언스 {need:g} A를 담기 위해 Range I "
                            f"{format_range_i(range_A)} → {format_range_i(new_r)} 자동 상향")
                    range_A = new_r
        finally:
            self._rc_syncing = False
            self._last_range_A = self._current_range_A()

        cap = max_compliance_for(self._current_range_A())
        self.rc_note_lbl.config(
            text=f"※ 고정 레인지(RI) 규칙: 컴플라이언스 ≤ Range × 1.05. "
                 f"현재 Range {format_range_i(self._current_range_A())} → 컴플라이언스 상한 {cap:g} A. "
                 "Range를 바꾸면 초과분이 자동으로 낮춰지고, 컴플라이언스를 키우면 Range가 자동으로 올라갑니다.")

    def _collect_measure_settings(self):
        def sw(key):
            v = self.mvars[key]
            return {k: var.get() for k, var in v.items()}

        range_A = next(r for r in FIXED_RANGES_A if RANGE_LABELS[r] == self.range_val_var.get())
        return {
            "dark_neg": sw("dark_neg"), "dark_pos": sw("dark_pos"), "photo": sw("photo"),
            "sweep_type": int(self.sweep_type_var.get().split(":")[0]),
            "integration": {
                "mode": int(self.it_mode_var.get().split(":")[0]),
                "delay": self.it_delay_var.get(), "filter": self.it_filter_var.get(),
                "plc": self.it_plc_var.get(),
            },
            "resolution_digits": self.resolution_var.get(),
            "range_mode": self.range_mode_var.get(),
            "range_A": range_A,
            "range_dark_same": self.range_dark_same_var.get(),
        }

    def _initial_measure_settings(self):
        """설정 탭 입력칸의 시작값: 마지막으로 쓴 값(last_used)이 있으면 그것, 없거나
        일부 키가 빠졌으면 활성 프리셋(없으면 코드 기본값)으로 메운다."""
        base = self.presets_cfg["presets"].get(self.presets_cfg["active_preset"])
        if base is None:
            base = DEFAULT_STATION_PRESETS["presets"]["default"]
        lu = self.presets_cfg.get("last_used")
        if not isinstance(lu, dict):
            return base
        merged = dict(base)
        for k, v in lu.items():
            if k not in base:
                continue
            if isinstance(v, dict) and isinstance(base[k], dict):
                merged[k] = {**base[k], **v}
            else:
                merged[k] = v
        return merged

    def _save_last_used(self):
        """현재 설정 탭 값을 station_presets.json의 last_used에 자동 저장한다.
        측정 시작 때와 창을 닫을 때 호출 — 입력칸이 비어 있는 등 값을 못 읽는
        상태면 조용히 건너뛴다(저장 실패가 측정을 막으면 안 된다)."""
        try:
            try:
                self.presets_cfg["led_ramp_s"] = self._led_ramp_s()
            except ValueError:
                pass
            self.presets_cfg["last_used"] = self._collect_measure_settings()
            save_json(STATION_PRESETS_FILE, self.presets_cfg)
        except Exception:  # noqa: BLE001
            pass

    def save_preset(self):
        name = self.presets_cfg["active_preset"]
        self.presets_cfg["presets"][name] = self._collect_measure_settings()
        save_json(STATION_PRESETS_FILE, self.presets_cfg)
        self.log(f"[프리셋] '{name}' 저장됨")

    def save_preset_as(self):
        name = self._ask_focused("프리셋 저장", "새 프리셋 이름:")
        if not name:
            return
        self.presets_cfg["presets"][name] = self._collect_measure_settings()
        self.presets_cfg["active_preset"] = name
        save_json(STATION_PRESETS_FILE, self.presets_cfg)
        self.preset_combo.config(values=list(self.presets_cfg["presets"].keys()))
        self.preset_name_var.set(name)
        self.log(f"[프리셋] '{name}' 이름으로 저장됨")

    def load_preset(self):
        name = self.preset_name_var.get()
        p = self.presets_cfg["presets"].get(name)
        if not p:
            return
        self.presets_cfg["active_preset"] = name
        for key in ("dark_neg", "dark_pos", "photo"):
            for k, var in self.mvars[key].items():
                var.set(p[key][k])
        self.sweep_type_var.set(SWEEP_OPTS[p["sweep_type"] - 1])
        self.it_mode_var.set(IT_OPTS[p["integration"]["mode"] - 1])
        self.it_delay_var.set(p["integration"]["delay"])
        self.it_filter_var.set(p["integration"]["filter"])
        self.it_plc_var.set(p["integration"]["plc"])
        self.resolution_var.set(p["resolution_digits"])
        self.range_mode_var.set(p["range_mode"])
        # 프리셋 값은 이미 서로 맞는 조합이므로, Range 상향 연동(컴플라이언스 동반 상향)이
        # 불러온 값을 덮어쓰지 않도록 이전 Range 기록을 지우고 설정한다.
        self._last_range_A = None
        self.range_val_var.set(RANGE_LABELS.get(p["range_A"], RANGE_LABELS[FIXED_RANGES_A[0]]))
        self.range_dark_same_var.set(p["range_dark_same"])
        self._comp_limit.clear()
        self._apply_od_range()
        self.log(f"[프리셋] '{name}' 불러옴")

    # ======================================================
    # I-V 탭 · 측정 실행
    # ======================================================
    def _build_tab_run(self):
        frame = ttk.Frame(self.nb, padding=10)
        self.nb.add(frame, text="I-V 측정")
        self._run_tab = frame
        reg = self._register_busy_widget
        left, upper, bottom = self._left_column(frame)

        # ---- 세션 ----
        row = self._row(upper)
        ttk.Label(row, text="샘플명", style="Muted.TLabel").pack(side="left", padx=(0, 5))
        self.sample_name_var = tk.StringVar(value=self.station_cfg["sample_name"])
        reg(ttk.Button(row, text="새 세션 시작", style="Accent.TButton",
                       command=self.start_session)).pack(side="right")
        ttk.Entry(row, textvariable=self.sample_name_var, width=8).pack(
            side="left", fill="x", expand=True, padx=(0, 6))
        self.session_lbl = ttk.Label(upper, text="세션: (없음)", style="Muted.TLabel")
        self.session_lbl.pack(anchor="w", pady=(0, 3))

        # ---- 광원 A ----
        box, head = self._section(upper, "BioLED", "A", gap=14)
        # 지금 실제로 빛이 나오고 있는지를 항상 표시 (버튼만으로는 상태를 알 수 없음)
        self.live_state_lbl = tk.Label(head, text="○ 꺼짐", anchor="e",
                                       font=("", 9, "bold"), fg="#666")
        self.live_state_lbl.pack(side="right")
        row = self._row(box)
        self.wl_var = tk.StringVar(value=WL_DISPLAY[WAVELENGTHS[0]])
        ttk.Combobox(row, textvariable=self.wl_var, values=[WL_DISPLAY[wl] for wl in WAVELENGTHS],
                     width=8, state="readonly").pack(side="left")
        self.od_var = tk.StringVar(value=DEFAULT_OD)
        self.od_combo = ttk.Combobox(row, textvariable=self.od_var, width=5)
        self.od_combo.pack(side="left", padx=5)
        self.preset_pct_var = tk.StringVar()
        self.pct_combo = ttk.Combobox(row, textvariable=self.preset_pct_var, width=10, state="readonly")
        self.pct_combo.pack(side="left", fill="x", expand=True)
        # 변수 trace가 아니라 <<ComboboxSelected>>로 거는 이유는 _on_preset_selected 참고.
        self.pct_combo.bind("<<ComboboxSelected>>", self._on_preset_selected)

        # 실시간 세기 조절 (파워미터 보면서 맞추고 그대로 프리셋 저장)
        row = self._row(box, pady=0)
        self.live_off_btn = ttk.Button(row, text="끄기", style="Small.TButton", width=4, command=self.live_off)
        self.live_off_btn.pack(side="right", padx=(3, 0))
        self.live_on_btn = ttk.Button(row, text="켜기", style="Small.TButton", width=4, command=self.live_on)
        self.live_on_btn.pack(side="right")
        ttk.Label(row, text="%").pack(side="right", padx=(2, 5))
        self.live_pct_var = tk.DoubleVar(value=0.0)
        # Spinbox는 위/아래 화살표키가 기본 동작이라 미세조정에 유리.
        # 슬라이더(드래그)와 같은 변수를 공유해 양쪽이 항상 동기화된다.
        self.live_spin = ttk.Spinbox(row, from_=0.0, to=100.0, increment=0.1,
                                     textvariable=self.live_pct_var, width=5,
                                     style="Big.TSpinbox", format="%.1f",
                                     command=self._apply_live_percent)
        self.live_spin.pack(side="right")
        self.live_scale = ttk.Scale(row, from_=0.0, to=100.0, orient="horizontal",
                                    variable=self.live_pct_var, length=60, takefocus=True,
                                    command=lambda _v: self._on_live_scale())
        self.live_scale.pack(side="left", fill="x", expand=True, padx=(0, 6))
        # 클릭하면 포커스를 받아, 그 뒤 ↑↓키로 숫자칸과 똑같이 0.1 %씩 미세조정.
        # ⚠ 여기서 "break"를 돌려주면 ttk.Scale 본래의 클릭-드래그가 죽는다.
        self.live_scale.bind("<Button-1>", lambda e: self.live_scale.focus_set(), add="+")
        for _key, _delta in (("<Up>", 0.1), ("<Right>", 0.1),
                             ("<Down>", -0.1), ("<Left>", -0.1)):
            self.live_scale.bind(_key, lambda e, d=_delta: self._on_live_scale_key(d))

        self._button_row(box, (("프리셋 추가", self.add_led_preset),
                               ("값만 수정", self.update_led_preset),
                               ("이름 수정", self.edit_led_preset),
                               ("삭제", self.delete_led_preset)))

        # ---- 광원 B ----
        self._build_tl_box(upper)

        # ---- 공통 조건 (낮은 화면에서도 보이게 바닥 쪽에 둔다) ----
        box, _ = self._section(bottom)
        row = self._row(box, pady=0)
        ttk.Label(row, text="Range I", style="Muted.TLabel").pack(side="left")
        ranges = [RANGE_LABELS[v] for v in FIXED_RANGES_A]
        more = "OD별 설정..."
        self.run_range_var = tk.StringVar()
        cb = reg(ttk.Combobox(row, textvariable=self.run_range_var, width=10, state="readonly",
                              values=["auto"] + ranges + [more]))
        cb.pack(side="left", padx=(5, 0))

        def show_range(*_):
            self.run_range_var.set("auto" if self.range_mode_var.get() == "auto"
                                   else self.range_val_var.get())

        def pick_range(_e=None):
            v = self.run_range_var.get()
            show_range()                    # 창을 취소해도 지금 값이 보이게 되돌려 둔다
            if v == more:
                self.edit_od_ranges()
            elif v == "auto":
                self.range_mode_var.set("auto")
            else:
                if self.range_mode_var.get() == "auto":
                    self.range_mode_var.set("RI")
                self.range_val_var.set(v)
        cb.bind("<<ComboboxSelected>>", pick_range)
        self.range_val_var.trace_add("write", show_range)
        self.range_mode_var.trace_add("write", show_range)
        show_range()
        ttk.Label(row, text="초", style="Muted.TLabel").pack(side="right")
        reg(ttk.Entry(row, textvariable=self.tl_settle, width=5)).pack(side="right", padx=4)
        ttk.Label(row, text="B 켠 뒤 대기", style="Muted.TLabel").pack(side="right")

        # ---- 측정 ----
        box, _ = self._section(bottom, "측정")
        for text, items, style in (
                ("Dark", (("0→−1V", lambda: self._run_worker(self._measure_dark, "neg", what="Dark 0→−1V")),
                          ("0→+1V", lambda: self._run_worker(self._measure_dark, "pos", what="Dark 0→+1V")),
                          # 광전류와 같은 방식(설정 탭 '광전류' 스윕 설정 그대로)으로 재는 Dark.
                          # 반반 Dark와 한 번에 잰 광전류는 스윕 방향이 달라 빼기에 오프셋이
                          # 생길 수 있어서 광전류와 동일 조건의 Dark를 따로 재는 용도다.
                          ("한번에", lambda: self._run_worker(self._measure_dark, "same", what="Dark 한번에"))),
                 "TButton"),
                ("광원", (("A", lambda: self._run_worker(self._measure_photo, what="광전류 I-V")),
                          ("B", lambda: self.start_dual(["B"])),
                          ("A+B", lambda: self.start_dual(["AB"]))), "Outline.TButton")):
            row = self._row(box)
            ttk.Label(row, text=text, style="Muted.TLabel", width=5).pack(side="left")
            cells = ttk.Frame(row)
            cells.pack(side="left", fill="x", expand=True)
            for k, (label, cmd) in enumerate(items):
                cells.columnconfigure(k, weight=1, uniform="m")
                reg(ttk.Button(cells, text=label, style=style, command=cmd, width=6)).grid(
                    row=0, column=k, sticky="ew", padx=(0 if k == 0 else 4, 0))
        reg(ttk.Button(box, text="A → B → A+B 이어서 측정", style="Accent.TButton",
                       command=lambda: self.start_dual(["A", "B", "AB"]))).pack(fill="x", pady=(0, 3))
        self.busy_lbl, self.abort_btn = self._status_row(box)
        self._busy_lbl_bg = self.busy_lbl.cget("background")
        self._pack_left(left, upper, bottom)

        self.wl_var.trace_add("write", lambda *_: self._refresh_od_options())
        self.od_var.trace_add("write", lambda *_: self._refresh_led_presets())
        self._refresh_od_options()
        self._apply_od_range()
        self.od_var.trace_add("write", self._apply_od_range)

        # ---- 그래프 | 목록·내보내기 (가운데 선을 드래그해 폭 조절) ----
        mid = ttk.PanedWindow(frame, orient="horizontal")
        mid.pack(side="left", fill="both", expand=True)
        sc = self.theme.get("scale", 1.0)
        pf = ttk.Frame(mid)
        self._log_hosts[frame] = pf
        self.plot_canvas = tk.Canvas(pf, width=int(560 * sc), height=int(440 * sc),
                                     background="white",
                                     highlightthickness=1, highlightbackground="#ccc")
        self.plot_canvas.bind("<Configure>", lambda e: self._redraw_plot())
        side = ttk.Frame(mid, padding=(10, 0, 0, 0))
        self.plot_canvas.pack(fill="both", expand=True)
        mid.add(pf, weight=1)
        mid.add(side, weight=0)

        self.export_dir_var = tk.StringVar(
            value=self.station_cfg.get("export_dir") or os.path.abspath("."))
        self.filename_lbl = self._export_box(side, "파일명: (세션 없음)", self.export_dir_var,
                                             self.choose_export_dir, self.open_export_dir,
                                             self.export_excel)
        self.sample_name_var.trace_add("write", lambda *_: self._refresh_trace_list())
        head = self._row(side, pady=(0, 3))
        ttk.Label(head, text="측정 목록", style="Head.TLabel").pack(side="left")
        self.bracket_lbl = ttk.Label(head, text="", style="Muted.TLabel")
        self.bracket_lbl.pack(side="right")
        btns = ttk.Frame(side)
        btns.pack(side="bottom", fill="x", pady=(4, 0))
        for k in range(6):
            btns.columnconfigure(k, weight=1, uniform="b")
        for r, c, span, text, cmd, lock in (
                (0, 0, 3, "보기/숨기기", self.toggle_selected_visibility, False),
                (0, 3, 3, "라벨 수정", self.edit_selected_label, True),
                (1, 0, 2, "위로 ▲", lambda: self.move_selected(-1), True),
                (1, 2, 2, "아래로 ▼", lambda: self.move_selected(1), True),
                (1, 4, 2, "삭제", self.delete_selected_trace, True)):
            b = ttk.Button(btns, text=text, style="Small.TButton", command=cmd, width=6)
            b.grid(row=r, column=c, columnspan=span, sticky="ew", padx=2, pady=2)
            if lock:
                reg(b)
        ttk.Label(side, text="줄 클릭 = 체크,  '그래프' 칸 클릭 = 표시/숨김",
                  style="Muted.TLabel").pack(side="bottom", anchor="w", pady=(3, 0))
        self.trace_tree = self._make_check_list(
            side, 6, lambda: self.session.traces if self.session else [], self._refresh_trace_list)
        self.trace_tree.pack(fill="both", expand=True)

    def _wl_key(self):
        """콤보박스에는 '8: 940 nm'처럼 브래킷 코드 번호를 붙여 보여주지만,
        내부적으로는 원래 키('940nm')로 되돌려써야 led_settings/it_config 등과 맞는다."""
        return WL_DISPLAY_TO_KEY.get(self.wl_var.get(), WAVELENGTHS[0])

    def _od_list(self):
        """OD 목록은 **모든 파장이 공유**한다. ND 필터는 파장과 무관하게 같은 것을
        끼우므로, 한 파장에서 등록한 OD는 다른 파장에서도 바로 고를 수 있어야 한다.
        (예전에는 그 파장에 프리셋을 저장한 OD만 보여서 940 nm에만 OD가 있었다)
        세기 프리셋(%)은 파장마다 광량이 달라 공유하지 않는다."""
        ods = {DEFAULT_OD}
        for by_od in self.led_presets.values():
            ods.update(by_od.keys())

        def key(od):
            m = _NUM.search(od)
            return (float(m.group()) if m else float("inf"), od)
        return sorted(ods, key=key)

    def _led_ramp_s(self):
        """서서히 켜는 시간(초). 잘못된 값이면 ValueError."""
        try:
            v = float(self.led_ramp_var.get())
        except ValueError:
            v = -1.0
        if not 0 <= v <= LED_RAMP_MAX_S:
            raise ValueError(f"서서히 켜기는 0~{LED_RAMP_MAX_S:g}초로 입력하세요 (0 = 바로 켜기).")
        return v

    # ---------- OD별 Range I ----------
    def _od_range(self, key):
        """OD별 Range 표에서 이 OD(또는 다크)에 정해 둔 라벨. 없으면 None."""
        label = (self.presets_cfg.get("od_ranges") or {}).get(key)
        valid = list(RANGE_LABELS.values()) + ([IT_RANGE_AUTO] if key == OD_RANGE_DARK else [])
        return label if label in valid else None

    def _apply_od_range(self, *_):
        """I-V 탭에서 고른 OD에 정해 둔 Range I를 설정 탭에 넣는다 (정한 값이 없으면 그대로)."""
        od = self.od_var.get().strip() or DEFAULT_OD
        label = self._od_range(od)
        if label is None:
            return
        try:
            comps = {k: self.mvars[k]["compliance"].get()
                     for k in ("dark_neg", "dark_pos", "photo")}
        except Exception:  # noqa: BLE001 — 입력칸이 비어 있는 중
            return
        old_A = self._current_range_A()
        # 소자 보호용으로 Range보다 낮게 둔 컴플라이언스는 기억해 둔다. 낮은 Range로
        # 갔다가 돌아올 때 자동 상향되어 보호값이 풀리는 것을 막는다.
        for k, c in comps.items():
            if c < old_A * 0.95:
                self._comp_limit[k] = c
            elif self._comp_limit.get(k, float("inf")) <= max_compliance_for(old_A):
                self._comp_limit.pop(k)      # 사용자가 직접 올린 경우
        changed = label != self.range_val_var.get() or self.range_mode_var.get() == "auto"
        if self.range_mode_var.get() == "auto":
            self.range_mode_var.set("RI")
        if label != self.range_val_var.get():
            self.range_val_var.set(label)
        cap = max_compliance_for(self._current_range_A())
        for k, c in self._comp_limit.items():
            if c <= cap and self.mvars[k]["compliance"].get() != c:
                self.mvars[k]["compliance"].set(c)
        if changed:
            self.log(f"[설정] {od} → Range I {label} (OD별 설정)")

    def _apply_it_od_range(self, *_):
        """I-T 탭: 다크 모드면 다크용, 광원 모드면 고른 OD의 Range I를 넣는다."""
        dark = self.it_mode_sel.get() == "dark"
        label = self._od_range(OD_RANGE_DARK if dark else self.it_od_var.get())
        if label is not None and label != self.it_range_var.get():
            self.it_range_var.set(label)

    def edit_od_ranges(self):
        """OD마다 쓸 Range I를 한 번에 정해 두는 창 (I-V 탭·I-T 탭 공용)."""
        top = tk.Toplevel(self)
        top.title("OD별 Range I 설정")
        top.transient(self)
        top.resizable(False, False)
        ttk.Label(top, text="OD를 고르면 여기서 정한 Range I가 자동으로 들어갑니다.",
                  style="H2.TLabel").pack(padx=14, pady=(14, 2), anchor="w")
        ttk.Label(top, justify="left", style="Muted.TLabel",
                  text="· OD 값은 I-V 측정과 광원 I-T 측정에 함께 쓰입니다.\n"
                       "· I-V 다크는 I-V 탭에서 고른 OD의 Range로 측정됩니다.\n"
                       "· '지정 안 함'이면 OD를 바꿔도 Range가 바뀌지 않습니다."
                  ).pack(padx=14, pady=(0, 8), anchor="w")
        body = ttk.Frame(top)
        body.pack(padx=14, anchor="w")
        none = "지정 안 함"
        saved = self.presets_cfg.get("od_ranges") or {}
        ods = self._od_list()
        ods += [k for k in [self.od_var.get().strip(), *saved]
                if k and k != OD_RANGE_DARK and k not in ods]
        picks = {}
        for i, key in enumerate(dict.fromkeys(ods + [OD_RANGE_DARK])):
            dark = key == OD_RANGE_DARK
            ttk.Label(body, text="I-T 다크 모드" if dark else key, width=14).grid(
                row=i, column=0, sticky="w", pady=2)
            var = tk.StringVar(value=self._od_range(key) or none)
            ttk.Combobox(body, textvariable=var, state="readonly", width=20,
                         values=[none] + ([IT_RANGE_AUTO] if dark else [])
                         + [RANGE_LABELS[r] for r in FIXED_RANGES_A]).grid(row=i, column=1, pady=2)
            picks[key] = var

        def save():
            self.presets_cfg["od_ranges"] = {
                k: v.get() for k, v in picks.items() if v.get() != none}
            save_json(STATION_PRESETS_FILE, self.presets_cfg)
            self.log("[설정] OD별 Range I 저장: " + (", ".join(
                f"{'다크 I-T' if k == OD_RANGE_DARK else k}={v}"
                for k, v in self.presets_cfg["od_ranges"].items()) or "(없음)"))
            top.destroy()
            self._apply_od_range()
            self._apply_it_od_range()

        btns = ttk.Frame(top)
        btns.pack(padx=14, pady=12)
        ttk.Button(btns, text="저장", style="Accent.TButton", command=save).pack(side="left", padx=4)
        ttk.Button(btns, text="취소", command=top.destroy).pack(side="left", padx=4)
        top.update_idletasks()
        self._center_dialog(top)
        top.grab_set()
        top.wait_window()

    def _refresh_od_options(self):
        ods = self._od_list()
        self.od_combo.config(values=ods)
        if self.od_var.get() not in ods:
            self.od_var.set(ods[0])
        else:
            self._refresh_led_presets()

    def _refresh_led_presets(self):
        wl = self._wl_key()
        od = self.od_var.get().strip() or DEFAULT_OD
        presets = self.led_presets.get(wl, {}).get(od, [])
        vals = [f"{p['label']} ({p['percent']} %)" for p in presets]
        self.pct_combo.config(values=vals)
        if vals:
            self.pct_combo.current(0)
        else:
            self.preset_pct_var.set("(프리셋 없음)")

    def _on_preset_selected(self, _event=None):
        """세기 프리셋을 **사용자가 드롭다운에서 직접 고른 경우에만** 그 %를
        실시간 세기 조절에 반영한다.

        preset_pct_var에 trace를 걸지 않는 이유: _refresh_led_presets()가 파장/OD가
        바뀔 때마다 current(0)으로, edit_led_preset()도 저장 후 current(idx)로 변수를
        덮어쓴다. trace로 걸면 파워미터 보며 애써 맞춰둔 슬라이더 값이 그런 자동
        갱신에 조용히 날아간다."""
        wl = self._wl_key()
        od = self.od_var.get().strip() or DEFAULT_OD
        presets = self.led_presets.get(wl, {}).get(od, [])
        idx = self.pct_combo.current()
        if idx < 0 or idx >= len(presets):
            return
        p = presets[idx]
        # 콤보박스 표시 문자열("라벨 (12.3 %)")을 파싱하지 않고 원본 값을 쓴다 —
        # 라벨에 괄호나 %가 들어가도 안전하다.
        try:
            percent = round(float(p["percent"]), 1)
        except (TypeError, ValueError, KeyError):
            return
        self.live_pct_var.set(percent)
        # set()이 Scale의 command를 유발해 60 ms debounce가 예약된다. 프리셋 선택은
        # '즉시 반영'이 의도이므로 그 예약을 취소하고 직접 적용한다(같은 값을 장비에
        # 두 번 보내지 않게).
        if self._live_after_id:
            self.after_cancel(self._live_after_id)
            self._live_after_id = None
        # 실패해도 예외를 밖으로 던지지 않는다 — _apply_live_percent가 이미 로그를 남긴다.
        self._apply_live_percent()
        self.log(f"[LED] 프리셋 선택: {PRETTY_LABEL[wl]} · {od} · "
                f"{p.get('label', '?')}({percent}%) → 실시간 세기 반영")

    # ---------- 실시간 세기 조절 ----------
    def _on_live_scale_key(self, delta):
        """슬라이더에 포커스가 있을 때 ↑↓(←→)로 숫자칸과 똑같이 0.1 %씩 조정.

        ⚠ 반드시 "break"를 돌려줘야 한다 — ttk::scale의 class binding이 화살표키를
        가상이벤트(<<PrevLine>>/<<NextChar>> 등)로 받아 1.0씩 움직인다. instance
        binding이 먼저 실행되므로 break하지 않으면 둘 다 적용돼, ↑ 한 번에
        +0.1−1.0 = −0.9로 오히려 반대로 간다(실측 확인).
        적용은 기존 debounce 경로(_on_live_scale)를 재사용한다. 키를 누르고 있으면
        auto-repeat로 초당 수십 번 들어오는데, 그때마다 장비를 호출하면 안 된다."""
        v = round(min(100.0, max(0.0, float(self.live_pct_var.get()) + delta)), 1)
        self.live_pct_var.set(v)
        self._on_live_scale()  # set()이 이미 건 타이머를 취소하고 하나만 남긴다
        return "break"

    def _on_live_scale(self):
        """슬라이더 드래그 중 호출. 이벤트가 매우 잦으므로 debounce."""
        if self._live_after_id:
            self.after_cancel(self._live_after_id)
        self._live_after_id = self.after(60, self._apply_live_percent)

    def _apply_live_percent(self):
        self._live_after_id = None
        if getattr(self, "_live_applying", False):
            return  # 스냅용 .set()이 Scale 콜백을 다시 부르는 재진입 방지
        pct = round(float(self.live_pct_var.get()), 1)
        # 슬라이더는 연속값이라 0.1 단위로 스냅해 표시/저장값을 깔끔하게 유지
        if abs(pct - float(self.live_pct_var.get())) > 1e-9:
            self._live_applying = True
            try:
                self.live_pct_var.set(pct)
            finally:
                self._live_applying = False
        if self.led is None or not self._live_is_on:
            self._refresh_live_state()
            return True  # 미연결이거나 '켜기' 전이면 값만 바꾸고 실제 출력은 안 건드림
        wl = self._wl_key()
        # ⚠ 여기서 예외를 던지면 안 된다 — 슬라이더 드래그는 after() 타이머
        # 콜백으로 들어오므로, 예외가 tkinter 밖으로 새면 화면에 아무것도 안
        # 뜨고 조용히 죽는다. 실패 사유는 _live_error에 담아 호출자가 쓴다.
        self._live_error = None
        try:
            # 켠 상태로 파장을 바꿨다면 이전 채널을 먼저 끈다
            # (단일 광원 측정 가정 — 두 파장이 동시에 켜지면 안 됨)
            if self._live_wl and self._live_wl != wl:
                self.led.off(self.led_settings["channels"][self._live_wl]["channel"])
                self.log(f"[LED] 파장 변경 — {PRETTY_LABEL[self._live_wl]} 끔")
            ch_info = self.led_settings["channels"][wl]
            self._a_ctx = (wl, self.od_var.get().strip() or DEFAULT_OD)
            if self._live_wl == wl:
                self.led.set_percent(ch_info["channel"], pct)
            else:       # 꺼져 있던 광원을 새로 켜는 경우에만 서서히 올린다
                self.led.turn_on(ch_info["channel"], pct, self._led_ramp_s())
            self._live_wl = wl
            return True
        except Exception as e:  # noqa: BLE001
            self._live_is_on = False
            self._live_wl = None
            self._live_error = e
            self.log(f"✘ LED 세기 적용 실패: {e}")
            return False
        finally:
            self._refresh_live_state()

    def _refresh_live_state(self):
        """'지금 빛이 나오고 있는가'를 화면에 항상 정확히 표시한다.
        버튼만 있으면 뭐가 눌린 상태인지 알 수 없어서 별도 표시가 필요하다."""
        if not hasattr(self, "live_state_lbl"):
            return
        if self.led is None:
            self.live_state_lbl.config(text="○ 미연결", fg="#999")
            self.live_on_btn.state(["disabled"])
            self.live_off_btn.state(["disabled"])
            return
        self.live_on_btn.state(["!disabled"])
        self.live_off_btn.state(["!disabled"])
        if self._live_is_on and self._live_wl:
            self.live_state_lbl.config(
                text=f"● {PRETTY_LABEL[self._live_wl]}  {self.live_pct_var.get():.1f} %",
                fg="#0a7d28")
            self.live_on_btn.state(["disabled"])   # 이미 켜져 있음
        else:
            self.live_state_lbl.config(text="○ 꺼짐", fg="#666")
            self.live_off_btn.state(["disabled"])  # 이미 꺼져 있음

    def live_on(self):
        if self.led is None:
            messagebox.showwarning("미연결", "먼저 오른쪽 위 'BioLED 연결'을 누르세요.")
            return
        self._live_is_on = True
        if not self._apply_live_percent():
            err = getattr(self, "_live_error", None)
            messagebox.showerror("LED 켜기 실패", str(err) if err else "알 수 없는 오류")
            return
        wl = self._wl_key()
        self.log(f"[LED] {PRETTY_LABEL[wl]} 실시간 조절 켜짐 @ {self.live_pct_var.get():.1f}% "
                "— 파워미터 보며 맞춘 뒤 '프리셋 추가'")
        self._refresh_live_state()

    def live_off(self):
        self._live_is_on = False
        if self.led is None:
            self._live_wl = None
            self._refresh_live_state()
            return
        wl = self._live_wl or self._wl_key()
        try:
            self.led.off(self.led_settings["channels"][wl]["channel"])
            self.log(f"[LED] {PRETTY_LABEL[wl]} 끔")
        except Exception as e:  # noqa: BLE001
            self.log(f"✘ LED 끄기 실패: {e}")
        finally:
            self._live_wl = None
            self._refresh_live_state()

    def edit_led_channels(self):
        """파장 ↔ BioLED 채널 번호 배정 편집.

        기본값은 파장 8개를 ch1~ch8에 기계적으로 배정하지만, 실제 장비는
        채널이 그보다 적을 수 있다(BLS-SA02 등). 실제로 LED가 꽂힌 채널
        번호로 맞춰줘야 한다."""
        top = tk.Toplevel(self)
        top.title("BioLED 채널 설정 — LED가 꽂힌 물리 포트 번호")
        top.transient(self)
        top.resizable(False, False)

        nch = self.led.channels if (self.led and self.led.channels) else None
        ttk.Label(top, text="BioLED 본체의 몇 번 출력 포트에 LED가 꽂혀 있는지",
                 style="H2.TLabel").pack(padx=14, pady=(14, 2), anchor="w")
        # 브래킷 코드와 헷갈리기 쉬워 차이를 명시한다(실제로 혼동 사례가 있었음)
        ttk.Label(top, justify="left", style="Muted.TLabel",
                 text="※ I-V 탭 파장 목록의 '8: 940 nm' 같은 번호와는 다릅니다.\n"
                      "   그 번호는 엑셀 파일명에 쓰이는 브래킷 코드이고,\n"
                      "   여기 번호는 BioLED 하드웨어의 출력 포트 번호입니다.\n"
                      "   LED 케이블을 다른 포트에 꽂았을 때만 바꾸면 됩니다."
                 ).pack(padx=14, pady=(0, 8), anchor="w")
        ttk.Label(top, justify="left",
                 text=(f"이 장비에서 사용 가능한 포트: 1 ~ {nch}번" if nch
                       else "장비 미연결 — 연결하면 사용 가능한 포트 수를 확인할 수 있습니다.")
                 ).pack(padx=14, pady=(0, 8), anchor="w")

        body = ttk.Frame(top)
        body.pack(padx=14)
        vars_ = {}
        for i, wl in enumerate(WAVELENGTHS):
            ttk.Label(body, text=PRETTY_LABEL[wl], width=10, anchor="w").grid(
                row=i, column=0, sticky="w", pady=2)
            ttk.Label(body, text="→ 포트", style="Muted.TLabel").grid(row=i, column=1, padx=(6, 4))
            v = tk.IntVar(value=self.led_settings["channels"].get(wl, {}).get("channel", i + 1))
            ttk.Spinbox(body, from_=1, to=(nch or 8), textvariable=v, width=6).grid(
                row=i, column=2, pady=2)
            vars_[wl] = v

        def save():
            for wl, v in vars_.items():
                self.led_settings.setdefault("channels", {}).setdefault(wl, {})["channel"] = int(v.get())
            save_json(BIOLED_SETTINGS_FILE, self.led_settings)
            self.log("[LED] 채널 배정 저장됨 — " + ", ".join(
                f"{PRETTY_LABEL[wl]}=ch{v.get()}" for wl, v in vars_.items()))
            top.destroy()

        btns = ttk.Frame(top)
        btns.pack(padx=14, pady=12)
        ttk.Button(btns, text="저장", command=save).pack(side="left", padx=4)
        ttk.Button(btns, text="취소", command=top.destroy).pack(side="left", padx=4)
        top.update_idletasks()
        self._center_dialog(top)
        top.grab_set()
        top.wait_window()

    def _ask_focused(self, title, prompt, initial=""):
        """입력칸에 **자동으로 커서가 들어가 있는** 한 줄 입력창.
        tkinter 기본 simpledialog는 포커스가 확실치 않아 매번 칸을 클릭해야
        했다 — 그 불편을 없애려고 직접 만든다. Enter=확인, Esc=취소."""
        top = tk.Toplevel(self)
        top.title(title)
        top.transient(self)
        top.resizable(False, False)
        ttk.Label(top, text=prompt, wraplength=380, justify="left").pack(
            padx=14, pady=(14, 6), anchor="w")
        var = tk.StringVar(value=initial)
        ent = ttk.Entry(top, textvariable=var, width=34)
        ent.pack(padx=14, pady=(0, 10))

        result = {"value": None}

        def ok(_e=None):
            result["value"] = var.get().strip()
            top.destroy()

        def cancel(_e=None):
            top.destroy()

        btns = ttk.Frame(top)
        btns.pack(padx=14, pady=(0, 12))
        ttk.Button(btns, text="확인", command=ok).pack(side="left", padx=4)
        ttk.Button(btns, text="취소", command=cancel).pack(side="left", padx=4)

        ent.bind("<Return>", ok)
        ent.bind("<Escape>", cancel)
        top.bind("<Escape>", cancel)

        # 창이 실제로 뜬 뒤에 포커스를 줘야 확실히 먹는다.
        top.update_idletasks()
        self._center_dialog(top)
        top.grab_set()
        ent.focus_force()
        ent.selection_range(0, "end")
        ent.icursor("end")
        top.wait_window()
        return result["value"] or None

    def add_led_preset(self):
        """현재 슬라이더 세기를 그대로 프리셋으로 저장한다.
        파워미터를 보며 맞춘 값을 다시 타이핑할 필요가 없도록, 세기는 묻지 않고
        **이름만** 물어본다(입력칸에 커서가 자동으로 들어가 있음)."""
        wl = self._wl_key()
        od = self.od_var.get().strip() or DEFAULT_OD
        percent = round(float(self.live_pct_var.get()), 1)
        label = self._ask_focused(
            "프리셋 추가",
            f"{PRETTY_LABEL[wl]} · {od} · 현재 세기 {percent} %\n\n"
            "이 세기의 이름을 입력하세요 (예: 1 mW):")
        if not label:
            return
        self.led_presets.setdefault(wl, {}).setdefault(od, []).append(
            {"label": label, "percent": percent})
        save_json(BIOLED_PRESETS_FILE, self.led_presets)
        self._refresh_od_options()
        self.od_var.set(od)
        self._refresh_led_presets()
        self.pct_combo.set(f"{label} ({percent} %)")
        self.log(f"[LED] 프리셋 추가: {PRETTY_LABEL[wl]} · {od} · {label} ({percent}%) "
                f"— bioled_presets.json에 저장, cli_tools\\bioled_controller.py에서도 보임")

    def edit_led_preset(self):
        wl = self._wl_key()
        od = self.od_var.get().strip() or DEFAULT_OD
        presets = self.led_presets.get(wl, {}).get(od, [])
        idx = self.pct_combo.current()
        if idx < 0 or idx >= len(presets):
            messagebox.showinfo("선택 없음", "수정할 프리셋을 먼저 드롭다운에서 선택하세요.")
            return
        cur = presets[idx]
        label = self._ask_focused(
            "이름 수정", f"{PRETTY_LABEL[wl]} · {od} · {cur['percent']} %\n\n새 이름:", initial=cur["label"])
        if not label or label == cur["label"]:
            return
        self._change_led_preset(wl, od, idx, label, cur["percent"])

    def update_led_preset(self):
        """고른 프리셋의 이름은 두고 세기만 지금 슬라이더 값으로 바꾼다.
        배치마다 파워미터로 다시 맞출 때 쓴다."""
        wl = self._wl_key()
        od = self.od_var.get().strip() or DEFAULT_OD
        presets = self.led_presets.get(wl, {}).get(od, [])
        idx = self.pct_combo.current()
        if idx < 0 or idx >= len(presets):
            messagebox.showinfo("선택 없음", "값을 바꿀 프리셋을 먼저 드롭다운에서 선택하세요.")
            return
        try:
            percent = round(float(self.live_pct_var.get()), 1)
        except (tk.TclError, ValueError):
            percent = -1.0
        if not 0.0 < percent <= 100.0:
            messagebox.showwarning("값만 수정", "세기를 0보다 크고 100 이하인 %로 맞춘 뒤 누르세요.")
            return
        cur = presets[idx]
        if not self._confirm_big_change(cur["label"], cur["percent"], percent, "%"):
            return
        self._change_led_preset(wl, od, idx, cur["label"], percent)
        if self._live_is_on:
            self._apply_live_percent()      # 숫자칸에 쓰기만 하고 아직 보내지 않은 값도 맞춘다

    def _confirm_big_change(self, label, old, new, unit):
        """30% 넘게 달라지면 다른 프리셋을 고른 실수일 수 있어 한 번 확인한다."""
        if abs(new - old) <= 0.3 * abs(old):
            return True
        return messagebox.askyesno("값만 수정", f"'{label}'의 값이 많이 달라집니다.\n\n"
                                   f"{old:g} {unit}  →  {new:g} {unit}\n\n이 프리셋이 맞습니까?")

    def _change_led_preset(self, wl, od, idx, label, percent):
        presets = self.led_presets[wl][od]
        cur = presets[idx]
        presets[idx] = {"label": label, "percent": percent}
        save_json(BIOLED_PRESETS_FILE, self.led_presets)
        self._refresh_led_presets()
        self.pct_combo.current(idx)
        self._rename_it_level(f"|A|{WL_DISPLAY[wl]}|{od}", f"{cur['label']} ({cur['percent']:g} %)",
                              f"{label} ({percent:g} %)")
        self.log(f"[LED] 프리셋 수정: {PRETTY_LABEL[wl]} · {od} · {cur['label']}({cur['percent']}%) "
                f"-> {label}({percent}%)")

    def delete_led_preset(self):
        wl = self._wl_key()
        od = self.od_var.get().strip() or DEFAULT_OD
        presets = self.led_presets.get(wl, {}).get(od, [])
        idx = self.pct_combo.current()
        if idx < 0 or idx >= len(presets):
            messagebox.showinfo("선택 없음", "삭제할 프리셋을 먼저 드롭다운에서 선택하세요.")
            return
        p = presets[idx]
        if not messagebox.askyesno("삭제", f"'{PRETTY_LABEL[wl]} · {od} · {p['label']} ({p['percent']}%)' 삭제할까요?"):
            return
        presets.pop(idx)
        save_json(BIOLED_PRESETS_FILE, self.led_presets)
        self._refresh_led_presets()
        self.log(f"[LED] 프리셋 삭제: {PRETTY_LABEL[wl]} · {od} · {p['label']} ({p['percent']}%)")

    def start_session(self):
        name = self.sample_name_var.get().strip() or "Sample"
        self.station_cfg["sample_name"] = name
        save_json(STATION_CONFIG_FILE, self.station_cfg)
        self.session = Session(name, self.station_cfg.get("output_dir", SESSIONS_DIR))
        self.session_lbl.config(text=f"세션: {os.path.basename(self.session.dir)}")
        self._refresh_trace_list()
        self.log(f"[세션] 시작: {self.session.dir}")

    def _refresh_trace_list(self):
        self.trace_tree.delete(*self.trace_tree.get_children())
        if not self.session:
            self.filename_lbl.config(text="파일명: (세션 없음)")
            self._redraw_plot()
            return
        self._fill_check_list(self.trace_tree, self.session.traces, self._trace_color)
        bracket = self.session.bracket_code()
        self.bracket_lbl.config(text=f"브래킷: {bracket}")
        # "엑셀 내보내기"를 누르면 실제로 저장될 이름을 미리 보여준다 —
        # (샘플명)[브래킷코드].xlsx 형식으로 자동 조합되며, 샘플명 칸을 고치면
        # 이 미리보기도 즉시 따라 바뀐다.
        name = self.sample_name_var.get().strip() or (self.session.sample_name if self.session else "")
        self.filename_lbl.config(text=f"파일명:  ({safe_filename(name)})[{bracket}].xlsx")
        self._redraw_plot()

    # ---------- 체크 목록 (I-V 탭·I-T 탭 공용) ----------
    # 체크(☑)는 '버튼을 적용할 대상'이라는 뜻 하나로만 쓴다. 그래프에 보이는지는
    # 옆의 '그래프' 칸에 글자로 따로 보여준다.
    def _make_check_list(self, parent, height, get_traces, refresh, label_w=110):
        sc = self.theme.get("scale", 1.0)
        tree = ttk.Treeview(parent, columns=("pick", "label", "range", "show"),
                            show="headings", height=height, selectmode="none")
        for col, text, width, stretch in (("pick", "☐", 30, False), ("label", "라벨", label_w, True),
                                          ("range", "Range I", 64, False),
                                          ("show", "그래프", 52, False)):
            tree.heading(col, text=text)
            tree.column(col, width=int(width * sc), minwidth=30, stretch=stretch,
                        anchor="w" if col == "label" else "center")
        tree.tag_configure("checked", background="#fde3da")

        def click(event):
            row = tree.identify_row(event.y)
            if row and tree.identify_region(event.x, event.y) == "cell":
                t = get_traces()[tree.index(row)]
                # '그래프' 칸은 그 줄만 바로 보이기/숨기기, 나머지 칸은 체크
                key = "hidden" if tree.identify_column(event.x) == "#4" else "checked"
                t[key] = not t.get(key, False)
                refresh()
                return "break"

        def check_all():
            traces = get_traces()
            on = not all(t.get("checked") for t in traces)
            for t in traces:
                t["checked"] = on
            refresh()

        tree.heading("pick", command=check_all)
        tree.bind("<Button-1>", click)
        return tree

    @staticmethod
    def _trace_color(idx, t):
        return TRACE_COLORS.get(t["label"], FALLBACK_TRACE_COLORS[idx % len(FALLBACK_TRACE_COLORS)])

    def _fill_check_list(self, tree, traces, color_of):
        """color_of(번호, 트레이스) = 그래프의 선 색. 목록 글자도 같은 색으로 써서 짝을 보인다."""
        top = tree.yview()[0]       # 다시 그려도 스크롤 위치를 유지한다
        tree.delete(*tree.get_children())
        for n, t in enumerate(traces):
            color = "#aaa" if t.get("hidden") else color_of(n, t)
            tree.tag_configure(f"c{color}", foreground=color)
            tags = [f"c{color}"] + (["checked"] if t.get("checked") else [])
            tree.insert("", "end", tags=tags, values=(
                "☑" if t.get("checked") else "☐", t["label"], t["range_i_str"],
                "숨김" if t.get("hidden") else "표시"))
        tree.heading("pick", text="☑" if traces and all(
            t.get("checked") for t in traces) else "☐")
        tree.yview_moveto(top)

    def _checked(self, session, one=False):
        """체크한 항목의 번호 목록. 없으면(one이면 하나가 아니면) 안내하고 빈 목록."""
        picks = [i for i, t in enumerate(session.traces) if t.get("checked")] if session else []
        if not picks:
            messagebox.showinfo("선택 없음", "목록에서 줄을 눌러 먼저 체크(☑)하세요.")
        elif one and len(picks) > 1:
            messagebox.showinfo("하나만 선택", "이 기능은 항목을 하나만 체크했을 때 쓸 수 있습니다.")
            return []
        return picks

    def _toggle_checked(self, session, refresh):
        """체크한 항목을 한꺼번에 숨긴다. 이미 모두 숨겨져 있으면 다시 보인다."""
        picks = self._checked(session)
        if picks:
            hide = any(not session.traces[i].get("hidden") for i in picks)
            for i in picks:
                session.traces[i]["hidden"] = hide
            refresh()

    def _delete_checked(self, session, refresh):
        picks = self._checked(session)
        if not picks:
            return
        names = [f"{i + 1}. {session.traces[i]['label']} ({session.traces[i]['range_i_str']})"
                 for i in picks]
        shown = "\n".join(names[:12]) + (f"\n… 외 {len(names) - 12}개" if len(names) > 12 else "")
        if not messagebox.askyesno(
                "삭제", f"체크한 {len(picks)}개를 삭제할까요?\n\n{shown}\n\n"
                "CSV 파일은 휴지통으로 이동합니다.",
                icon="warning", default="no"):
            return
        where = {session.remove_at(i)["discarded_to"] for i in reversed(picks)}
        self.log(f"[세션] {len(picks)}개 삭제: {', '.join(names)} → CSV 위치: {', '.join(sorted(where))}")
        refresh()

    def toggle_selected_visibility(self):
        self._toggle_checked(self.session, self._refresh_trace_list)

    def delete_selected_trace(self):
        self._delete_checked(self.session, self._refresh_trace_list)

    def _ask_label(self, current):
        top = tk.Toplevel(self)
        top.title("라벨 수정")
        top.transient(self)
        top.grab_set()
        opts = ["Dark"] + [PRETTY_LABEL[wl] for wl in WAVELENGTHS]
        var = tk.StringVar(value=current if current in opts else opts[0])
        ttk.Label(top, text="새 라벨 (브래킷 코드에 쓰일 값):").pack(padx=12, pady=(12, 4))
        ttk.Combobox(top, textvariable=var, values=opts, state="readonly", width=14).pack(padx=12, pady=4)
        result = {"value": None}

        def ok():
            result["value"] = var.get()
            top.destroy()
        ttk.Button(top, text="확인", command=ok).pack(pady=12)
        self._center_dialog(top)
        top.wait_window()
        return result["value"]

    def edit_selected_label(self):
        picks = self._checked(self.session, one=True)
        if not picks:
            return
        idx = picks[0]
        current = self.session.traces[idx]["label"]
        new_label = self._ask_label(current)
        if new_label and new_label != current:
            self.session.update_label(idx, new_label)
            self._refresh_trace_list()
            self.log(f"[세션] 라벨 변경: {current} -> {new_label}")

    def move_selected(self, delta):
        picks = self._checked(self.session, one=True)
        if picks and self.session.move(picks[0], delta):
            self._refresh_trace_list()      # 체크는 항목을 따라간다

    def choose_export_dir(self):
        cur = self.export_dir_var.get().strip()
        d = filedialog.askdirectory(
            parent=self, title="엑셀을 저장할 폴더 선택",
            initialdir=cur if os.path.isdir(cur) else os.path.abspath("."))
        if not d:
            return
        d = os.path.normpath(d)
        self.export_dir_var.set(d)
        self.station_cfg["export_dir"] = d
        save_json(STATION_CONFIG_FILE, self.station_cfg)
        self.log(f"[내보내기] 저장 폴더 지정: {d}")

    def open_export_dir(self):
        d = self.export_dir_var.get().strip()
        if not os.path.isdir(d):
            messagebox.showerror("폴더 없음", f"존재하지 않는 폴더입니다:\n{d}")
            return
        os.startfile(d)   # Windows 전용 — 이 프로그램 자체가 Windows 전용이라 무방

    def export_excel(self):
        if not self.session:
            messagebox.showwarning("세션 없음", "먼저 세션을 시작하세요.")
            return
        # 세션 폴더 이름은 시작할 때 고정되지만, 엑셀 파일명에 들어갈 샘플명은
        # 내보내기 직전까지 위 입력란에서 자유롭게 바꿀 수 있다.
        name = self.sample_name_var.get().strip() or self.session.sample_name
        out_dir = self.export_dir_var.get().strip() or os.path.abspath(".")
        if not os.path.isdir(out_dir):
            messagebox.showerror("폴더 없음",
                                 f"저장 폴더가 존재하지 않습니다:\n{out_dir}\n\n"
                                 "'폴더 선택...'으로 다시 지정하세요.")
            return
        try:
            path = self.session.export_excel(out_dir, sample_name=name)
            self.log(f"[내보내기] 저장됨: {path}")
            messagebox.showinfo("완료", f"저장됨:\n{path}")
        except ImportError:
            messagebox.showerror(
                "openpyxl 없음",
                "이 파이썬에 openpyxl이 설치되어 있지 않습니다.\n\n"
                "터미널에서 (32비트 파이썬으로):\n"
                "  py -3.13-32 -m pip install openpyxl")
        except Exception as e:
            messagebox.showerror("내보내기 실패", str(e))

    # ---------- 그래프 (tkinter Canvas, numpy/matplotlib 없이) ----------
    @staticmethod
    def _draw_legend(c, items, x0, x1, em, font, max_rows=None):
        """그림 위쪽에 가로로 범례를 그리고, 그 아래 y좌표(작도 영역의 위 끝)를 준다.
        max_rows를 넘으면 오래된 것부터 빼고 '이전 N개 생략'으로 적는다 (전체는 측정 목록에 있다)."""
        def width(text):
            item = c.create_text(0, 0, text=text, anchor="w", font=font)
            b = c.bbox(item)
            c.delete(item)
            return b[2] - b[0]

        def place(cells):
            """[(글자, 색, 폭)] -> [(글자, 색, x, 줄)]. 자리가 모자라면 다음 줄로 넘긴다."""
            out, x, row = [], x0, 0
            for text, color, w in cells:
                if x + w > x1 and x > x0:
                    x, row = x0, row + 1
                out.append((text, color, x, row))
                x += w + em * 1.2
            return out
        cells = [(t, color, width(t) + em * 2.2) for t, color in items]
        spots = place(cells)
        if max_rows:
            for skip in range(1, len(cells)):
                if spots[-1][3] < max_rows:
                    break
                note = f"이전 {skip}개 생략"
                spots = place([(note, None, width(note))] + cells[skip:])
        for text, color, x, row in spots:
            y = em * (1.1 + 1.6 * row)
            if color is None:
                c.create_text(x, y, text=text, anchor="w", font=font, fill="#777")
                continue
            c.create_line(x, y, x + em * 1.7, y, fill=color, width=2)
            c.create_text(x + em * 2.2, y, text=text, anchor="w", font=font)
        return int(em * (2.2 + 1.6 * (spots[-1][3] if spots else 0)))

    def _redraw_plot(self):
        c = self.plot_canvas
        c.delete("all")
        # 탭이 아직 한 번도 화면에 그려진 적 없으면 winfo_width/height가 실제
        # 크기 대신 1을 돌려주는 tkinter 특유의 함정이 있다 — 그럴 땐 생성 시
        # 지정한 크기로 대체한다.
        cw = c.winfo_width()
        ch_ = c.winfo_height()
        if cw <= 1:
            cw = int(c.cget("width"))
        if ch_ <= 1:
            ch_ = int(c.cget("height"))

        # 창을 어떻게 늘리든 작도 영역은 항상 8:10(가로:세로)을 유지한다.
        # 남는 쪽은 여백으로 두고(레터박스) 그림을 가운데 정렬 —— 이렇게 해야
        # 화면 크기에 따라 그래프가 찌그러지지 않는다.
        box_w, box_h = ASPECT_W, ASPECT_H
        scale = min(cw / box_w, ch_ / box_h)
        w = max(int(box_w * scale), 10)
        h = max(int(box_h * scale), 10)
        # 폭은 사용자가 구분선(sash)으로 직접 정하므로 코드가 캔버스 크기를
        # 건드리지 않는다 — 건드리면 드래그한 위치와 계속 싸우게 된다.
        off_x = (cw - w) // 2
        off_y = (ch_ - h) // 2
        # 이하 좌표는 전부 (0,0)~(w,h) 기준으로 계산하고, 함수 끝에서 한 번에
        # off_x/off_y 만큼 밀어 가운데 정렬한다.
        if not self.session or not self.session.traces:
            c.create_text(cw // 2, ch_ // 2, text="측정된 트레이스 없음", fill="gray")
            return

        all_traces = self.session.traces
        traces = [t for t in all_traces if not t.get("hidden")]
        if not traces:
            c.create_text(cw // 2, ch_ // 2, text="모든 트레이스가 숨겨져 있습니다\n"
                                                  "(목록에서 체크한 뒤 보기/숨기기를 누르면 다시 표시)",
                          fill="gray", justify="center")
            return
        all_v = [v for t in traces for v, i, *_ in t["data"]]
        if not all_v:
            c.create_text(cw // 2, ch_ // 2, text="표시할 데이터 포인트가 없습니다\n"
                                                  "(장비 미연결/Dry-run이면 정상)",
                          fill="gray", justify="center")
            return

        pf = self.theme.get("plot", "")   # 그래프 폰트(Myriad Pro 우선)
        # 글자와 여백은 그림 크기에 맞춰 7~11포인트로 정한다
        fs = max(7, min(11, int(w / self.theme.get("scale", 1.0) / 58)))
        em = fs * self.winfo_fpixels("1p")          # 글자 높이(픽셀)
        margin_l, margin_r = int(em * 5.6), int(em * 1.4)
        # 범례는 곡선을 가리지 않게 그림 위쪽에 가로로 놓는다
        margin_t = self._draw_legend(c, [(t["label"], self._trace_color(k, t))
                                         for k, t in enumerate(all_traces) if not t.get("hidden")],
                                     margin_l, w - margin_r, em, (pf, fs))
        margin_b = int(em * 3.8)
        plot_w = max(w - margin_l - margin_r, 10)
        plot_h = max(h - margin_t - margin_b, 10)

        vmin, vmax = min(all_v), max(all_v)
        if vmin == vmax:
            vmin, vmax = vmin - 0.5, vmax + 0.5
        # 전류가 모두 정확히 0으로 읽힐 수도 있다(측정 자체는 됐지만 값이 0인
        # 경우) — 그럴 땐 축이 정의되게 기본 범위로 대체하고, 0인 점은 숨기지
        # 않고 축 맨 아래에 붙여서 그린다(완전히 사라지면 "그래프가 안 보인다"
        # 는 오해를 산다).
        nonzero_absi = [abs(i) for t in traces for v, i, *_ in t["data"]
                        if i != 0 and math.isfinite(i)]
        if nonzero_absi:
            logmin = math.floor(math.log10(min(nonzero_absi)))
            logmax = math.ceil(math.log10(max(nonzero_absi)))
            if logmin == logmax:
                logmax = logmin + 1
        else:
            logmin, logmax = -11, -5

        def xpix(v):
            return margin_l + (v - vmin) / (vmax - vmin) * plot_w

        def ypix(i_abs):
            i_abs = max(i_abs, 10 ** logmin)
            frac = (math.log10(i_abs) - logmin) / (logmax - logmin)
            return margin_t + (1 - frac) * plot_h

        c.create_rectangle(margin_l, margin_t, margin_l + plot_w, margin_t + plot_h, outline="#999")
        for dec in range(logmin, logmax + 1):
            y = ypix(10 ** dec)
            c.create_line(margin_l - 4, y, margin_l + plot_w, y, fill="#eee")
            c.create_text(margin_l - 6, y, text=f"1e{dec}", anchor="e", font=(pf, fs))
        for k in range(5):
            v = vmin + (vmax - vmin) * k / 4
            x = xpix(v)
            c.create_line(x, margin_t, x, margin_t + plot_h, fill="#eee")
            c.create_text(x, margin_t + plot_h + em, text=f"{v:.2f}", font=(pf, fs))
        c.create_text(margin_l + plot_w / 2, h - em * 0.9, text="Voltage (V)", font=(pf, fs + 1))
        c.create_text(em * 0.9, margin_t + plot_h / 2, text="|Current| (A)", angle=90, font=(pf, fs + 1))

        for idx, t in enumerate(all_traces):
            if t.get("hidden"):
                continue   # 색 순서가 바뀌지 않게 숨긴 트레이스도 번호는 센다
            color = self._trace_color(idx, t)
            pts = []
            for v, i, *_ in t["data"]:
                i_plot = i if i != 0 else 10 ** logmin  # 0은 숨기지 않고 축 바닥에 그림
                pts.extend([xpix(v), ypix(abs(i_plot))])
            if len(pts) >= 4:
                c.create_line(*pts, fill=color, width=1.6)

        # 8:10 박스를 캔버스 가운데로 이동 (레터박스)
        if off_x or off_y:
            c.move("all", off_x, off_y)

    # ---------- 실제 측정 로직 (워커 스레드에서 실행) ----------
    def _prep_and_apply(self, chans, ms):
        """DE/IT/RS 전송. 채널 정의는 매 측정 전에 다시 보내 상태를 확정한다."""
        self.smu.configure_channels(chans)
        self.smu.set_integration(
            ms["integration"]["mode"],
            (ms["integration"]["delay"], ms["integration"]["filter"], ms["integration"]["plc"]))
        self.smu.set_resolution(ms["resolution_digits"])

    def _do_sweep(self, sweep_ch, chans, ms, start, stop, step, compliance, range_A):
        self._prep_and_apply(chans, ms)
        self.smu.setup_sources(chans, ms["sweep_type"])
        if sweep_ch["mode"] == 2:
            self.smu.ir_sweep(sweep_ch["ch"], start, stop, step, compliance, ms["sweep_type"])
        else:
            self.smu.vr_sweep(sweep_ch["ch"], start, stop, step, compliance, ms["sweep_type"])
        # 스윕 채널의 전압·전류 이름을 측정 대상으로 명시 (LI) — 없으면 전류가
        # 측정되지 않아 전부 0으로 돌아온다
        self.smu.setup_measure_iv([sweep_ch["vname"], sweep_ch["iname"]])
        if range_A is not None and ms["range_mode"] in ("RI", "RG"):
            if ms["range_mode"] == "RI":
                self.smu.set_range_fixed(sweep_ch["ch"], range_A, compliance)
            else:
                self.smu._w(f"RG{sweep_ch['ch']},{range_A:g}")
        expected = int(round(abs(stop - start) / abs(step))) + 1 if step else 0
        t_trig = time.time()
        self.smu.trigger()
        # 스윕이 도는 동안 경과 시간을 계속 표시한다. KXCI 리스트 모드는 측정이
        # 끝나야(Data Ready) DO로 데이터를 주기 때문에, 점이 찍히는 걸 실시간으로
        # 보여줄 수는 없다 — 대신 '얼마나 진행됐는지'를 숫자로 보여준다.
        base = getattr(self, "_busy_what", "")
        done = self.smu.wait_done(
            on_tick=lambda el: self.after(
                0, self._set_busy_ui, True, f"{base}  {el:4.1f}s / 예상 {expected}점"),
            should_abort=self._abort_evt.is_set)
        if not done and self._abort_evt.is_set():
            raise MeasurementAborted()
        elapsed = time.time() - t_trig
        v_pairs = self.smu.fetch_with_status(sweep_ch["vname"])
        i_pairs = self.smu.fetch_with_status(sweep_ch["iname"])
        n = min(len(v_pairs), len(i_pairs))
        # 이전(중단된) 측정의 점이 버퍼 앞쪽에 남아 있으면 수신 점수가 예상보다
        # 많아진다. 새 측정은 항상 버퍼 끝에 쌓이므로 마지막 expected점만 쓴다.
        if expected and n > expected:
            stale = n - expected
            self.log(f"    ⚠ 수신 점수({n})가 예상({expected})보다 {stale}점 많습니다 — "
                    "이전 측정(중단됐거나 남은 데이터)이 버퍼에 남은 것으로 보고 "
                    f"앞의 {stale}점을 버리고 마지막 {expected}점만 사용합니다")
            v_pairs = v_pairs[stale:n]
            i_pairs = i_pairs[stale:n]
            n = expected
        # 실제로 얼마나 걸렸는지 항상 남긴다 — "너무 빨리 지나간다" 같은 의심을
        # 감이 아니라 숫자로 확인할 수 있어야 한다.
        per_pt = (elapsed / n * 1000) if n else 0.0
        self.log(f"    측정 소요 {elapsed:.2f}s / {n}점 (점당 {per_pt:.1f}ms), "
                f"예상 점수 {expected}")
        if expected and n != expected:
            self.log(f"    ⚠ 수신 점수({n})가 설정값에서 계산한 점수({expected})와 다릅니다 "
                    "— 스윕이 끝나기 전에 읽었을 가능성")
        data = [(v_pairs[k][0], i_pairs[k][0], i_pairs[k][1]) for k in range(n)]
        # 첫 점 전압이 설정한 시작 전압과 다르면 다른 측정의 데이터가 섞였을 수 있다.
        if data and abs(data[0][0] - start) > max(abs(step), 1e-3) * 1.5:
            self.log(f"    ⚠ 첫 점 전압({data[0][0]:g} V)이 시작 전압({start:g} V)과 다릅니다 — "
                    "다른 측정의 데이터가 섞였을 수 있으니 이 트레이스를 확인하세요")
        # 전류가 '정확히' 전부 0이면 물리적 측정 결과로 보기 어렵다. 실제
        # 개방회로라도 미세한 누설/노이즈가 섞여 완전한 0이 되긴 힘들다.
        if n and all(i == 0.0 for _, i, _ in data):
            self.log(f"    ⚠ 전류 {n}점이 전부 정확히 0입니다 — 측정이 실제로 일어나지 "
                    "않았을 가능성이 큽니다. 확인 순서:\n"
                    "       ① 소자가 실제로 프로브에 물려 있는지\n"
                    "       ② 설정 탭 SMU 구성 SMU 배정이 실제 배선과 맞는지 (스윕=Anode쪽, Common=Cathode쪽)\n"
                    "       ③ 4200 SMU 출력 케이블 / Interlock 상태")
        # 'N'(Normal) 이외의 상태 코드는 컴플라이언스/오버플로 가능성을 뜻한다
        # (정확한 코드 의미는 매뉴얼 상태 문자 표로 재확인할 것).
        flagged = sum(1 for _, _, s in data if s and s != "N")
        if flagged:
            self.log(f"    ⚠ {flagged}/{n}개 포인트 상태코드가 'N'(정상)이 아님 "
                    "— 컴플라이언스/오버플로 가능성. Status 컬럼에서 어느 점인지 확인 가능")
        return data

    def _require_ready(self):
        if self.smu is None:
            raise RuntimeError("먼저 Keithley를 연결하세요.")
        if self.session is None:
            raise RuntimeError("먼저 '새 세션 시작'을 눌러 세션을 만드세요.")

    def _measure_dark(self, which):
        self._require_ready()
        chans = self._collect_smu_channels()
        sweep_ch = self._sweep_channel(chans)
        ms = self._collect_measure_settings()
        key = {"neg": "dark_neg", "pos": "dark_pos", "same": "photo"}[which]
        d = ms[key]
        # 광전류와 같은 조건이 목적이므로 "same"은 Range도 항상 광전류와 동일하게 쓴다.
        range_A = ms["range_A"] if (ms["range_dark_same"] or which == "same") else None
        label = "Dark"
        if self.led is not None and (self.led.lit or self._live_is_on):
            self.log("[측정] Dark를 재기 전에 켜져 있던 BioLED를 끕니다")
            self._it_all_leds_off()
        self.log(f"[측정] Dark {d['start']}V→{d['stop']}V ...")
        data = self._do_sweep(sweep_ch, chans, ms, d["start"], d["stop"], d["step"],
                              d["compliance"], range_A)
        rec = self.session.add_trace(label, range_A, data)
        self.log(f"[측정] Dark 완료: {len(data)}점 -> {rec['csv_path']}")
        self.after(0, self._refresh_trace_list)

    def _measure_photo(self):
        self._require_ready()
        chans = self._collect_smu_channels()
        sweep_ch = self._sweep_channel(chans)
        ms = self._collect_measure_settings()
        d = ms["photo"]
        range_A = ms["range_A"]
        wl = self._wl_key()
        label = PRETTY_LABEL[wl]

        od = self.od_var.get().strip() or DEFAULT_OD
        if self.led is not None:
            sel = self.pct_combo.current()
            presets = self.led_presets.get(wl, {}).get(od, [])
            if sel < 0 or sel >= len(presets):
                raise RuntimeError(f"먼저 {PRETTY_LABEL[wl]} · {od}의 세기 프리셋을 선택/등록하세요.")
            pct = presets[sel]["percent"]
            ch_info = self.led_settings["channels"][wl]
            self._a_ctx = (wl, od)
            self.led.turn_on(ch_info["channel"], pct, self._led_ramp_s(), self._abort_evt.is_set)
            self.log(f"[LED] {wl} · {od} @ {pct}% 켬")
        else:
            self.log("[LED] ⚠ BioLED 미연결 — 광원 수동 점등 가정하고 진행")

        self.log(f"[측정] {label} {d['start']}V→{d['stop']}V ...")
        try:
            data = self._do_sweep(sweep_ch, chans, ms, d["start"], d["stop"], d["step"],
                                  d["compliance"], range_A)
        finally:
            if self.led is not None:
                ch_info = self.led_settings["channels"][wl]
                self.led.off(ch_info["channel"])
                # 측정이 광원을 껐으므로 실시간 조절 상태도 실제와 맞춘다
                # (UI만 '켜짐'으로 남아 있으면 사용자가 오해한다)
                self._live_is_on = False
                self._live_wl = None
                self.after(0, self._refresh_live_state)

        rec = self.session.add_trace(label, range_A, data)
        self.log(f"[측정] {label} 완료: {len(data)}점 -> {rec['csv_path']}")
        self.after(0, self._refresh_trace_list)

    # ---------- 광원 B (Keithley 2400 + Thorlabs LED) · 듀얼광 ----------
    def _load_tl_store(self):
        """광원 B 설정을 읽는다. 파일이 깨져 있어도 I-V 측정은 할 수 있어야 하므로
        옆으로 치워 두고 기본값으로 시작한다."""
        try:
            store = Store(LED2400_CONFIG_FILE)
            store.data["leds"], store.data["presets"], store.data["calibration"]
            return store
        except Exception as e:  # noqa: BLE001
            bad = LED2400_CONFIG_FILE + ".broken"
            os.replace(LED2400_CONFIG_FILE, bad)
            msg = (f"{LED2400_CONFIG_FILE}을 읽지 못해 기본 설정으로 시작합니다.\n"
                   f"원래 파일은 {bad}에 남겨 두었습니다.\n\n"
                   "LED 배선(극성)을 바꾼 적이 있다면, 2400을 켜기 전에 설정을 되돌리세요.")
            self.log(f"⚠ 광원 B 설정 오류: {e}")
            self.after(500, lambda: messagebox.showwarning("광원 B 설정", msg))
            return Store(LED2400_CONFIG_FILE)

    def _build_tl_box(self, parent):
        """I-V 탭의 광원 B(2400) 구획."""
        reg = self._register_busy_widget
        box, head = self._section(parent, "Thorlabs LED (2400)", "B", gap=14)
        self.tl_state = tk.Label(head, anchor="e", font=("", 9, "bold"))
        self.tl_state.pack(side="right")
        row = self._row(box)
        names = list(self.tl_store.data["leds"])
        self.tl_led = tk.StringVar(value=names[0])
        for n in names:
            reg(ttk.Radiobutton(row, text=f"{n} nm", value=n, variable=self.tl_led,
                                command=self._tl_led_changed)).pack(side="left", padx=(0, 8))
        self.tl_combo = reg(ttk.Combobox(row, width=10, state="readonly"))
        self.tl_combo.pack(side="left", fill="x", expand=True)
        self.tl_combo.bind("<<ComboboxSelected>>", self._tl_preset_picked)
        row = self._row(box, pady=0)
        self.tl_ma = tk.StringVar(value="1.0")
        self.tl_spin = reg(ttk.Spinbox(row, textvariable=self.tl_ma, width=6, from_=0.1, to=100,
                                       increment=0.1, format="%.1f", style="Big.TSpinbox",
                                       command=self._tl_ma_changed))
        self.tl_spin.pack(side="left")
        self.tl_spin.bind("<Return>", lambda e: self._tl_ma_changed())
        self.tl_unit = ttk.Label(row, style="Muted.TLabel")
        self.tl_unit.pack(side="left", padx=(5, 0))
        for text, cmd, px in (("끄기", self.tl_off_clicked, (3, 0)), ("켜기", self.tl_on, 0)):
            reg(ttk.Button(row, text=text, style="Small.TButton", width=4,
                           command=cmd)).pack(side="right", padx=px)
        self._button_row(box, (("프리셋 추가", self.tl_add_preset),
                               ("값만 수정", self.tl_update_preset),
                               ("이름 수정", self.tl_rename_preset),
                               ("삭제", self.tl_del_preset)), lock=True)
        self.tl_settle = tk.StringVar(value=str(self.tl_store.data.get("settle_s", 2.0)))
        self._tl_led_changed()

    def _tl_limit_ma(self):
        return min(self.tl_store.led(self.tl_led.get())["max_a"], ABS_MAX_A) * 1e3

    def _tl_presets(self):
        return self.tl_store.data.setdefault("station_presets", {}).setdefault(self.tl_led.get(), [])

    def _tl_amps(self):
        try:
            ma = float(self.tl_ma.get())
        except ValueError:
            raise ValueError("광원 B의 전류(mA)를 숫자로 입력하세요.") from None
        if not 0 < ma <= self._tl_limit_ma() + 1e-9:
            raise ValueError(f"{self.tl_led.get()} nm는 0 초과 {self._tl_limit_ma():g} mA "
                             "이하만 가능합니다.")
        return ma / 1e3

    def _tl_show(self, vi=None):
        if self.tl is None:
            text, color = "○ 미연결", "#999"
        elif self.tl.active:
            text, color = f"● {self.tl.active} nm", UI_OK
            if vi:
                text += f"  {abs(vi[1]) * 1e3:.2f} mA  {abs(vi[0]):.2f} V"
        else:
            sim = " (모의)" if self.tl.resource == "SIMULATION" else ""
            text, color = "○ 꺼짐" + sim, "#666"
        self.tl_state.config(text=text, fg=color)
        if hasattr(self, "tl_btn"):         # 화면을 만드는 중에는 아직 없다
            self.tl_btn.config(text="○ 2400 연결" if self.tl is None else "● 2400",
                               style="TButton" if self.tl is None else "On.TButton")

    def _tl_try(self, title, fn):
        """실패하면 끄고 알린다. 성공 여부를 돌려준다."""
        try:
            fn()
            return True
        except Exception as e:  # noqa: BLE001
            self.log(f"✘ {title}: {e}")
            extra = "" if self._tl_force_off() else (
                "\n\n⚠ 출력을 끄지 못했습니다. 2400 앞면의 OUTPUT 버튼으로 끄세요.")
            self._tl_show()
            messagebox.showerror(title, f"{e}{extra}")
            return False

    def _tl_force_off(self):
        try:
            if self.tl:
                self.tl.off()
            return True
        except Exception as e:  # noqa: BLE001
            self.log(f"⚠ 광원 B를 끄지 못했습니다. 2400 앞면 OUTPUT 버튼으로 끄세요: {e}")
            return False

    # 연결 / 수동 조절
    def toggle_tl(self):
        if self.tl is not None:
            self.disconnect_tl()
            return

        def go():
            self.log("[2400] 연결 중…")
            self.tl = LED2400(self.tl_store, simulate=self.dry_run.get())
            self.tl.over_ok = self._tl_over
            self.log(f"[2400] 연결됨: {self.tl.resource} / {self.tl.idn}")
            self._tl_show()
        self._tl_try("2400 연결 실패", go)

    def disconnect_tl(self):
        if self.tl is not None:
            try:
                self.tl.close()
                self.log("[2400] 출력 끄고 연결 해제됨")
            except Exception as e:  # noqa: BLE001
                self.log(f"⚠ 2400 해제 중 오류. 앞면 OUTPUT이 꺼졌는지 확인하세요: {e}")
            self.tl = None
        self._tl_show()

    def _tl_led_changed(self):
        if self.tl and self.tl.active:
            self._tl_try("광원 B 끄기 실패", self.tl.off)
        lim = self._tl_limit_ma()
        self.tl_spin.config(to=lim)
        self.tl_unit.config(text=f"mA (최대 {lim:g})")
        self._tl_fill()
        presets = self._tl_presets()
        if presets:
            self.tl_combo.current(0)
            self.tl_ma.set(f"{presets[0]['mA']:g}")
        else:
            try:
                self._tl_amps()
            except ValueError:
                self.tl_ma.set("1.0")
        self._tl_show()

    def _tl_fill(self):
        vals = [f"{p['label']} ({p['mA']:g} mA)" for p in self._tl_presets()]
        self.tl_combo.config(values=vals)
        self._tl_sel = -1
        self.tl_combo.set("" if vals else "(프리셋 없음)")

    def _tl_preset_picked(self, _e=None):
        i = self.tl_combo.current()
        if 0 <= i < len(self._tl_presets()):
            self.tl_ma.set(f"{self._tl_presets()[i]['mA']:g}")
            self._tl_apply()

    def _tl_ma_changed(self):
        self._tl_mark_edited()
        self._tl_apply()

    def _tl_mark_edited(self):
        """직접 바꾼 값은 프리셋이 아니다. 다만 '값만 수정'에 쓰도록 무엇을 골랐는지 보여 준다."""
        i = self._tl_picked()
        self._tl_sel = i
        self.tl_combo.set(f"{self._tl_presets()[i]['label']} (바꾸는 중)" if i >= 0 else "")

    def _tl_apply(self):
        """켜져 있을 때만 새 전류를 바로 반영한다."""
        if self.tl and self.tl.active:
            self._tl_light("광원 B 세기 적용 실패", 0.0)

    def _tl_light(self, title, ramp):
        """화면의 LED와 전류로 켠다. 전압 제한에 걸리면 넘겨서 켤지 묻는다."""
        led, need = self.tl_led.get(), []

        def go():
            try:
                self._tl_show(self.tl.on(led, self._tl_amps(), ramp))
            except VoltageLimit as e:       # 이때 출력은 이미 꺼져 있다
                if led in self._tl_over:
                    raise
                need.append(e)
        if self._tl_try(title, go) and need:
            self._tl_show()
            if self._tl_ask_over(led, need[0]):
                ramp = self._led_ramp_s()
                self._tl_try(title, go)

    def _tl_ask_over(self, led, err):
        """전압 제한을 넘겨 켤지 사용자가 정한다. 허용하면 프로그램을 닫을 때까지 다시 묻지 않는다."""
        lim = self.tl_store.led(led)["compliance_v"]
        ok = messagebox.askyesno("광원 B 전압 확인", (
            f"{led} nm: {err}\n\n"
            f"{lim:g} V를 넘겨서 켤까요? (상한 {ABS_MAX_V:g} V)\n\n"
            "· 정격 전류에서 LED 하나의 전압은 625 nm 약 2.5 V, 530 nm 약 3.6 V입니다.\n"
            "· 두 LED를 HI/LO에 함께 연결했다면 나머지 전압이 꺼진 LED에 걸려 손상될 수 있습니다.\n"
            "· 케이블이 빠졌거나 극성이 반대여도 이 메시지가 나옵니다.\n\n"
            "'예'를 누르면 프로그램을 닫을 때까지 이 LED는 다시 묻지 않습니다."),
            icon="warning", default="no")
        if ok:
            self._tl_over.add(led)
        self.log(f"[2400] {led} nm {lim:g} V 초과: " + ("사용자가 허용함" if ok else "켜지 않음"))
        return ok

    def _tl_ask_over_wait(self, led, err):
        """측정 스레드에서 부른다. 화면 스레드가 묻고 답할 때까지 기다린다 (광원은 꺼진 상태)."""
        if led in self._tl_over:
            return False                    # 이미 허용했는데도 걸렸다면 배선 문제다
        box, done = {}, threading.Event()

        def ask():
            try:
                box["ok"] = self._tl_ask_over(led, err)
            finally:
                done.set()
        self.after(0, ask)
        while not done.wait(0.1):
            if self._abort_evt.is_set():
                return False
        return box.get("ok", False)

    def _set_tl_wiring(self):
        """광원 B 배선 설정. 극성도 함께 바뀌므로 출력을 끄고 바꾼다."""
        single = self.tl_single_var.get()
        if self.tl and self.tl.active and not self._tl_try("광원 B 끄기 실패", self.tl.off):
            self.tl_single_var.set(not single)
            return
        if not messagebox.askyesno("광원 B 배선", (
                "LED 하나만 연결한 배선으로 바꿉니다.\n\n  BNC 심선 → INPUT/OUTPUT HI\n  BNC 쉴드 → INPUT/OUTPUT LO\n\n"
                "530 nm의 극성이 +로 바뀝니다.\n실제 배선을 이렇게 바꾸셨습니까?"
                if single else
                "두 LED를 함께 연결한 배선으로 되돌립니다.\n\n  HI = 625 nm,  LO = 530 nm\n\n"
                "530 nm의 극성이 -로 바뀝니다. 실제 배선이 이렇습니까?"), icon="warning", default="no"):
            self.tl_single_var.set(not single)
            return
        key = "single" if single else "shared"
        for name, pol in WIRING[key].items():
            if name in self.tl_store.data["leds"]:
                self.tl_store.data["leds"][name]["polarity"] = pol
        self.tl_store.data["wiring"] = key
        self.tl_store.save()
        self._tl_show()
        self.log("[2400] 배선 설정: " + ("LED 하나씩 HI/LO" if single else "HI = 625, LO = 530"))

    def tl_on(self):
        if self.tl is None:
            messagebox.showwarning("미연결", "먼저 오른쪽 위 '2400 연결'을 누르세요.")
            return
        self._tl_light("광원 B 켜기 실패", self._led_ramp_s())

    def tl_off_clicked(self):
        if self.tl:
            self._tl_try("광원 B 끄기 실패", self.tl.off)
        self._tl_show()

    def tl_add_preset(self):
        try:
            ma = round(self._tl_amps() * 1e3, 4)
        except ValueError as e:
            messagebox.showwarning("프리셋", str(e))
            return
        label = self._ask_focused("프리셋 추가", f"{self.tl_led.get()} nm · 현재 {ma:g} mA\n\n"
                                  "이 세기의 이름을 입력하세요 (예: 500 uW):")
        if not label:
            return
        self._tl_presets().append({"label": label, "mA": ma})
        self.tl_store.save()
        self._tl_fill()
        self.tl_combo.current(len(self._tl_presets()) - 1)
        self.log(f"[2400] 프리셋 추가: {self.tl_led.get()} nm · {label} ({ma:g} mA)")

    def _tl_picked(self):
        """고른 프리셋의 번호. 고른 뒤 전류를 바꾼 상태면 바꾸기 전에 고른 것. 없으면 -1."""
        i = self.tl_combo.current()
        return i if i >= 0 else self._tl_sel

    def tl_update_preset(self):
        """고른 프리셋의 이름은 두고 전류만 지금 값으로 바꾼다."""
        i = self._tl_picked()
        if not 0 <= i < len(self._tl_presets()):
            messagebox.showinfo("선택 없음", "값을 바꿀 프리셋을 먼저 고르세요.")
            return
        try:
            ma = round(self._tl_amps() * 1e3, 4)
        except ValueError as e:
            messagebox.showwarning("값만 수정", str(e))
            return
        cur = self._tl_presets()[i]
        if not self._confirm_big_change(cur["label"], cur["mA"], ma, "mA"):
            return
        self._tl_change_preset(i, cur["label"], ma)
        if self.tl and self.tl.active and abs(self.tl._amps * 1e3 - ma) > 1e-6:
            self._tl_apply()                # 숫자칸에 쓰기만 하고 아직 보내지 않은 값도 맞춘다

    def tl_rename_preset(self):
        i = self._tl_picked()
        if not 0 <= i < len(self._tl_presets()):
            messagebox.showinfo("선택 없음", "이름을 바꿀 프리셋을 먼저 고르세요.")
            return
        cur = self._tl_presets()[i]
        label = self._ask_focused("이름 수정", f"{self.tl_led.get()} nm · {cur['mA']:g} mA\n\n새 이름:",
                                  initial=cur["label"])
        if label and label != cur["label"]:
            edited = self.tl_combo.current() < 0        # 전류를 바꾸던 중이면 그 값을 유지한다
            self._tl_change_preset(i, label, cur["mA"])
            if edited:
                self._tl_mark_edited()

    def _tl_change_preset(self, i, label, ma):
        led, cur = self.tl_led.get(), self._tl_presets()[i]
        self._tl_presets()[i] = {"label": label, "mA": ma}
        self.tl_store.save()
        self._tl_fill()
        self.tl_combo.current(i)
        self._rename_it_level(f"|B|{led}", f"{cur['label']} ({cur['mA']:g} mA)", f"{label} ({ma:g} mA)")
        self.log(f"[2400] 프리셋 수정: {led} nm · {cur['label']} ({cur['mA']:g} mA) -> {label} ({ma:g} mA)")

    def _rename_it_level(self, key_end, old, new):
        """프리셋을 고쳐도 듀얼광 I-T에서 골라 둔 세기가 풀리지 않게 이름을 함께 바꾼다."""
        for key, names in self.it_sel.items():
            if key.endswith(key_end):
                self.it_sel[key] = [new if n == old else n for n in names]
        dual = (self.presets_cfg.get("last_used_it") or {}).get("dual")
        if isinstance(dual, dict):
            dual["sel"] = self.it_sel
            try:
                save_json(STATION_PRESETS_FILE, self.presets_cfg)
            except OSError:
                pass
        self._refresh_it_plan()

    def tl_del_preset(self):
        i = self._tl_picked()
        if not 0 <= i < len(self._tl_presets()):
            messagebox.showinfo("선택 없음", "삭제할 프리셋을 먼저 고르세요.")
            return
        p = self._tl_presets()[i]
        if messagebox.askyesno("삭제", f"'{p['label']} ({p['mA']:g} mA)' 프리셋을 삭제할까요?"):
            self._tl_presets().pop(i)
            self.tl_store.save()
            self._tl_fill()

    # 측정
    def start_dual(self, steps):
        """입력값을 화면 스레드에서 모두 읽고 검사한 뒤 측정을 시작한다."""
        if self.busy:
            return
        try:
            self._require_ready()
            need = "".join(steps)
            p = {"settle": float(self.tl_settle.get()), "ramp": self._led_ramp_s()}
            if not 0 <= p["settle"] <= 600:
                raise ValueError("대기 시간은 0~600초로 입력하세요.")
            if "A" in need:
                if self.led is None:
                    raise ValueError("먼저 BioLED를 연결하세요.")
                wl, od = self._wl_key(), self.od_var.get().strip() or DEFAULT_OD
                presets = self.led_presets.get(wl, {}).get(od, [])
                i = self.pct_combo.current()
                if not 0 <= i < len(presets):
                    raise ValueError(f"{PRETTY_LABEL[wl]} · {od}의 세기 프리셋을 고르세요.")
                p["A"] = {"wl": wl, "od": od, "label": presets[i]["label"],
                          "pct": presets[i]["percent"],
                          "ch": self.led_settings["channels"][wl]["channel"]}
            if "B" in need:
                if self.tl is None:
                    raise ValueError("먼저 오른쪽 위 '2400 연결'을 누르세요.")
                i = self.tl_combo.current()
                p["B"] = {"led": self.tl_led.get(), "amps": self._tl_amps(),
                          "label": self._tl_presets()[i]["label"] if i >= 0 else ""}
            chans, ms = self._collect_smu_channels(), self._collect_measure_settings()
            p.update(chans=chans, sweep=self._sweep_channel(chans), ms=ms)
        except Exception as e:  # noqa: BLE001
            messagebox.showwarning("듀얼광 측정", str(e))
            return
        self.tl_store.data["settle_s"] = p["settle"]
        self.tl_store.save()
        self._run_worker(self._measure_steps, steps, p, what="광원 " + " → ".join(
            "A+B" if s == "AB" else s for s in steps))

    def _measure_steps(self, steps, p):
        for s in steps:
            if self._abort_evt.is_set():    # 중단했거나 광원을 못 끈 경우 다시 켜지 않는다
                raise MeasurementAborted()
            try:
                self._measure_lit(p, "A" in s, "B" in s)
            except VoltageLimit as e:       # 허용하면 이 단계를 처음부터 다시 잰다
                if not self._tl_ask_over_wait(p["B"]["led"], e):
                    raise
                self._measure_lit(p, "A" in s, "B" in s)

    def _wait(self, seconds):
        end = time.time() + seconds
        while True:
            if self._abort_evt.is_set():
                raise MeasurementAborted()
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(0.05, left))

    def _measure_lit(self, p, use_a, use_b):
        a, b = p.get("A") if use_a else None, p.get("B") if use_b else None
        stop = self._abort_evt.is_set
        if a and b:
            label = f"{a['wl'][:-2]}+{b['led']} nm"
        else:
            label = PRETTY_LABEL[a["wl"]] if a else f"{b['led']} nm"
        d, range_A, vi = p["ms"]["photo"], p["ms"]["range_A"], None
        try:
            if self.led is not None:
                self._it_all_leds_off()     # 실시간 조절로 켜 둔 BioLED 정리
            if a:
                self._a_ctx = (a["wl"], a["od"])
                self.led.turn_on(a["ch"], a["pct"], p["ramp"], stop)
                self.log(f"[광원 A] {a['wl']} · {a['od']} · {a['label']} ({a['pct']}%) 켬")
            if b:
                vi = self.tl.on(b["led"], b["amps"], p["ramp"], stop)
                if vi:
                    self.log(f"[광원 B] {b['led']} nm {abs(vi[1]) * 1e3:.3f} mA, {abs(vi[0]):.3f} V 켬")
            self._wait(p["settle"])
            self.log(f"[측정] {label} {d['start']}V→{d['stop']}V ...")
            data = self._do_sweep(p["sweep"], p["chans"], p["ms"], d["start"], d["stop"],
                                  d["step"], d["compliance"], range_A)
            if b:                           # 스윕 동안 광원 B가 유지됐는지 확인
                v, i, trip = self.tl.read()
                if trip or not self.tl.matches(i, b["amps"]):
                    raise RuntimeError(f"측정 중 광원 B 전류가 달라졌습니다 ({i * 1e3:.3f} mA). "
                                       "이 측정은 저장하지 않았습니다.")
        finally:
            self._lights_off(a, b)
        rec = self.session.add_trace(label, range_A, data)
        self._log_light(rec, label, a, b, vi)
        self.log(f"[측정] {label} 완료: {len(data)}점 -> {rec['csv_path']}")
        self.after(0, self._refresh_trace_list)

    def _lights_off(self, a, b):
        """한쪽이 실패해도 다른 쪽은 반드시 끈다."""
        failed = []
        if b and not self._tl_force_off():
            failed.append("광원 B (2400 앞면 OUTPUT 버튼)")
        if a:
            try:
                self.led.off(a["ch"])
            except Exception as e:  # noqa: BLE001
                self.log(f"⚠ BioLED 끄기 실패: {e}")
                failed.append("BioLED (본체 전원)")
        self.after(0, self._tl_show)
        if failed:
            self._abort_evt.set()           # 남은 단계는 진행하지 않는다
            self.after(0, lambda: messagebox.showerror(
                "광원을 끄지 못했습니다", "직접 꺼 주세요:\n\n" + "\n".join(failed)))

    def _log_light(self, rec, label, a, b, vi):
        path = os.path.join(self.session.dir, "light_log.csv")
        new = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "csv", "label", "A_wavelength", "A_OD", "A_preset", "A_percent",
                            "B_LED_nm", "B_preset", "B_set_mA", "B_measured_mA", "B_measured_V"])
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), os.path.basename(rec["csv_path"]), label]
                       + ([a["wl"], a["od"], a["label"], a["pct"]] if a else [""] * 4)
                       + ([b["led"], b["label"], f"{b['amps'] * 1e3:g}", f"{vi[1] * 1e3:.4f}",
                           f"{vi[0]:.4f}"] if b else [""] * 5))

    # ======================================================
    # I-T 탭 · I-T 측정 (pd_it.py 타임라인 로직을 DLL 방식으로 이관)
    # ======================================================
    def _build_tab_it(self):
        frame = ttk.Frame(self.nb, padding=10)
        self.nb.add(frame, text="I-T 측정")
        self._it_tab = frame
        reg = self._register_busy_widget
        lu = self.presets_cfg.get("last_used_it")
        lu = lu if isinstance(lu, dict) else {}
        itc = (self.it_cfg or {}).get("it", {})
        left, upper, bottom = self._left_column(frame)
        wrap = int(355 * self.theme.get("scale", 1.0))

        # ---- 세션 ----
        row = self._row(upper)
        ttk.Label(row, text="샘플명", style="Muted.TLabel").pack(side="left", padx=(0, 5))
        reg(ttk.Button(row, text="새 I-T 세션 시작", style="Accent.TButton",
                       command=self.start_it_session)).pack(side="right")
        ttk.Entry(row, textvariable=self.sample_name_var, width=8).pack(
            side="left", fill="x", expand=True, padx=(0, 6))
        self.it_session_lbl = ttk.Label(upper, text="I-T 세션: (없음, 측정하면 자동으로 만들어짐)",
                                        style="Muted.TLabel")
        self.it_session_lbl.pack(anchor="w", pady=(0, 3))

        # ---- 측정 방식 ----
        box, _ = self._section(upper, "측정 방식")
        self.it_mode_sel = tk.StringVar(
            value=lu.get("mode") if lu.get("mode") in ("dark", "light", "dual", "auto") else "dark")
        row = self._row(box)
        for text, val in (("다크만", "dark"), ("광원 켜고 끄기", "light"), ("듀얼광", "dual"),
                          ("자동", "auto")):
            ttk.Radiobutton(row, text=text, value=val,
                            variable=self.it_mode_sel).pack(side="left", padx=(0, 12))
        self.it_dark_only_var = tk.StringVar(value=str(lu.get("dark_only_s", 60) if lu.get("v") == 2 else 60))
        self.it_dark_s_var = tk.StringVar(value=str(lu.get("dark_s", itc.get("dark_s", 5.0))))
        self.it_light_s_var = tk.StringVar(value=str(lu.get("light_s", itc.get("light_s", 5.0))))

        # 다크 모드: 측정 시간만. 파장·OD·세기 항목은 아예 보이지 않는다.
        dark_box = ttk.Frame(box)
        self._entry(self._row(dark_box), "측정 시간", self.it_dark_only_var, 8, "초")
        ttk.Label(dark_box, style="Muted.TLabel", wraplength=wrap, justify="left",
                  text="측정 전에 모든 광원을 끄고, 끝날 때까지 켜지 않습니다.").pack(anchor="w")

        light_box = ttk.Frame(box)
        row = self._row(light_box)
        ttk.Label(row, text="A", style="Accent.TLabel").pack(side="left", padx=(0, 6))
        ttk.Label(row, text="BioLED").pack(side="left", padx=(0, 8))
        self.it_wl_var = tk.StringVar(value=WL_DISPLAY[WAVELENGTHS[0]])
        ttk.Combobox(row, textvariable=self.it_wl_var, values=[WL_DISPLAY[wl] for wl in WAVELENGTHS],
                     width=10, state="readonly").pack(side="left", padx=(0, 6))
        self.it_od_var = tk.StringVar(value=DEFAULT_OD)
        od_cb = ttk.Combobox(row, textvariable=self.it_od_var, width=7, state="readonly",
                             values=self._od_list())
        od_cb.pack(side="left")
        # I-V 탭에서 새 OD를 등록한 뒤에도 목록이 최신이도록, 펼칠 때마다 다시 읽는다
        od_cb.config(postcommand=lambda: od_cb.config(values=self._od_list()))
        row = self._row(light_box)
        self._entry(row, "꺼짐", self.it_dark_s_var, 5, "초")
        self._entry(row, "켜짐", self.it_light_s_var, 5, "초")
        self._entry(row, "서서히 켜기", self.led_ramp_var, 4, "초")
        self.it_presets_lbl = ttk.Label(light_box, text="", foreground="#555",
                                        wraplength=wrap, justify="left")
        self.it_presets_lbl.pack(anchor="w")

        dual_box = self._build_dual_box(box, lu.get("dual") if isinstance(lu.get("dual"), dict) else {}, wrap)
        auto_box = self._build_auto_box(box, wrap)

        # ---- 조건 ----
        cond_box, _ = self._section(upper, "조건")
        box = cond_box
        self.it_bias_var = tk.StringVar(value=str(lu.get("bias", itc.get("bias_V", -1.0))))
        self.it_interval_var = tk.StringVar(value=str(lu.get("interval", 0.1)))
        row = self._row(box)
        bias_ent = self._entry(row, "Bias", self.it_bias_var, 7, "V")
        self._entry(row, "측정 간격", self.it_interval_var, 7, "초")
        row = self._row(box)
        ttk.Label(row, text="Range I", style="Muted.TLabel").pack(side="left")
        ranges = [IT_RANGE_AUTO] + [RANGE_LABELS[r] for r in FIXED_RANGES_A]
        self.it_range_var = tk.StringVar(
            value=lu.get("range") if lu.get("range") in ranges else IT_RANGE_AUTO)
        range_cb = ttk.Combobox(row, textvariable=self.it_range_var, values=ranges, width=18,
                                state="readonly")
        range_cb.pack(side="left", padx=(5, 6))
        od_btn = reg(ttk.Button(row, text="OD별 설정...", style="Small.TButton", width=10,
                                command=self.edit_od_ranges))
        od_btn.pack(side="left")

        # ---- 시작 ----
        box, _ = self._section(bottom)
        self.it_start_btn = ttk.Button(box, text="", style="Accent.TButton", command=self._start_it)
        reg(self.it_start_btn).pack(fill="x", pady=(0, 3))
        self.auto_stop_btn = ttk.Button(box, text="이 단계 끝나고 멈춤", command=self._auto_stop_after)
        self.auto_stop_btn.state(["disabled"])
        self._it_left = left
        self.it_busy_lbl, self.it_abort_btn = self._status_row(box)
        self._pack_left(left, upper, bottom)

        def refresh_presets(*_):
            wl = WL_DISPLAY_TO_KEY.get(self.it_wl_var.get(), WAVELENGTHS[0])
            od = self.it_od_var.get().strip() or DEFAULT_OD
            ps = sorted(self.led_presets.get(wl, {}).get(od, []), key=lambda p: p["percent"])
            if ps:
                txt = (f"사용할 세기(낮은 순): {', '.join(p['label'] + ' (' + str(p['percent']) + '%)' for p in ps)}"
                       f"  →  꺼짐 {len(ps) + 1}번, 켜짐 {len(ps)}번")
            else:
                txt = (f"⚠ {PRETTY_LABEL[wl]} · {od}에 등록된 세기 프리셋이 없습니다. "
                       "I-V 탭에서 먼저 등록하세요.")
            self.it_presets_lbl.config(text=txt)

        def on_mode(*_):
            mode = self.it_mode_sel.get()
            boxes = {"dark": dark_box, "light": light_box, "dual": dual_box, "auto": auto_box}
            for b in boxes.values():
                b.pack_forget()
            boxes[mode].pack(fill="x", pady=(2, 0))
            cond_box.pack_forget()
            self.auto_stop_btn.pack_forget()
            if mode == "auto":
                self.auto_stop_btn.pack(fill="x", pady=(0, 3), after=self.it_start_btn)
                self._auto_rebuild()
                return
            self._it_manual_mode = mode
            cond_box.pack(fill="x", pady=(0, 5))
            # 듀얼광은 Bias를 여러 개 받고 Range를 고정값으로만 받으므로 변수를 따로 쓴다.
            # 자동 Range는 A만 켜고 재서 B의 전류가 빠진다.
            dual = mode == "dual"
            bias_ent.config(textvariable=self.it_dual_bias_var if dual else self.it_bias_var)
            range_cb.config(textvariable=self.it_dual_range_var if dual else self.it_range_var,
                            values=ranges[1:] if dual else ranges)
            od_btn.pack_forget()
            if not dual:
                od_btn.pack(side="left")
            self.it_start_btn.config(text="다크 I-T 측정 시작" if mode == "dark" else "광원 I-T 측정 시작")
            self._refresh_it_plan()

        self.it_mode_sel.trace_add("write", on_mode)
        self.it_wl_var.trace_add("write", refresh_presets)
        self.it_od_var.trace_add("write", refresh_presets)
        self.nb.bind("<<NotebookTabChanged>>", refresh_presets, add="+")
        refresh_presets()
        self._apply_it_od_range()
        self.it_mode_sel.trace_add("write", self._apply_it_od_range)
        self.it_od_var.trace_add("write", self._apply_it_od_range)

        # ---- 그래프 | 목록·내보내기 ----
        mid = ttk.PanedWindow(frame, orient="horizontal")
        mid.pack(side="left", fill="both", expand=True)
        pf = ttk.Frame(mid)
        opts = ttk.Frame(pf)
        opts.pack(fill="x", pady=(0, 4))
        self.it_live_var = tk.BooleanVar(value=bool(lu.get("live", True)))
        ttk.Checkbutton(opts, text="측정 중 실시간 표시", variable=self.it_live_var).pack(side="right")
        self.it_log_scale = tk.BooleanVar(value=bool(lu.get("log_scale", False)))
        ttk.Checkbutton(opts, text="|I| 로그 스케일", variable=self.it_log_scale,
                        command=self._redraw_it_plot).pack(side="right", padx=14)
        sc = self.theme.get("scale", 1.0)
        self._log_hosts[frame] = pf
        self.it_canvas = tk.Canvas(pf, width=int(560 * sc), height=int(400 * sc),
                                   background="white", highlightthickness=1,
                                   highlightbackground="#ccc")
        # 측정 순서 미리보기 (측정 중에는 지금 시각 선이 함께 움직인다)
        self.it_plan_cv = tk.Canvas(pf, height=1, background="white", highlightthickness=1,
                                    highlightbackground="#ccc")
        self.it_plan_cv.bind("<Configure>", lambda e: self._draw_it_plan())
        self.it_canvas.pack(fill="both", expand=True)
        self.it_canvas.bind("<Configure>", lambda e: self._redraw_it_plot())
        side = ttk.Frame(mid, padding=(10, 0, 0, 0))
        mid.add(pf, weight=1)
        mid.add(side, weight=0)

        # I-V 탭과 별개로 station_config.json에 남는다. CSV와 엑셀 모두 여기에 저장한다.
        self.it_dir_var = tk.StringVar(
            value=self.station_cfg.get("it_export_dir") or os.path.abspath(
                (self.it_cfg or {}).get("output_dir", IT_OUTPUT_DIR)))
        self._export_box(side, "I-T 저장 폴더 (CSV·엑셀)", self.it_dir_var, self.choose_it_dir,
                         self.open_it_dir, self.export_it_excel, readonly=True)
        ttk.Label(side, text="측정 목록", style="Head.TLabel").pack(anchor="w", pady=(0, 3))
        btns = ttk.Frame(side)
        btns.pack(side="bottom", fill="x", pady=(4, 0))
        ttk.Button(btns, text="보기/숨기기", style="Small.TButton",
                   command=self._it_toggle_selected).pack(side="left", fill="x", expand=True, padx=(0, 4))
        reg(ttk.Button(btns, text="삭제", style="Small.TButton",
                       command=self._it_delete_selected)).pack(side="left", fill="x", expand=True)
        self.it_tree = self._make_check_list(
            side, 6, lambda: self.it_session.traces if self.it_session else [],
            self._refresh_it_list, label_w=222)     # '940 nm OD2 + 625 nm 27 mA 1V'가 보이는 폭
        self.it_tree.pack(fill="both", expand=True)

        on_mode()
        for v in (self.it_wl_var, self.it_od_var, self.it_dark_s_var, self.it_light_s_var,
                  self.led_ramp_var, self.it_role_var, self.it_b_led_var, self.it_dual_bias_var,
                  self.it_repeat_var, *self.it_times.values()):
            v.trace_add("write", self._refresh_it_plan)
        self.nb.bind("<<NotebookTabChanged>>", self._refresh_it_plan, add="+")

    def _build_dual_box(self, parent, d, wrap):
        """I-T 듀얼광: 고정광을 켜 둔 채 점멸광을 약한 세기부터 켜고 끈다."""
        reg = self._register_busy_widget
        f = ttk.Frame(parent)
        self.it_role_var = tk.StringVar(value=d.get("role") if d.get("role") in ("A", "B") else "B")
        row = self._row(f)
        for text, val in (("B 고정 · A 점멸", "B"), ("A 고정 · B 점멸", "A")):
            reg(ttk.Radiobutton(row, text=text, value=val, variable=self.it_role_var)).pack(
                side="left", padx=(0, 14))
        # 고른 세기. {"steady|A|940nm|OD2": [이름, ...]}, 고른 적이 없으면 모두 쓴다
        self.it_sel = dict(d.get("sel") or {})
        self.it_level_lbls = {}

        def source(mark):
            row = self._row(f, pady=(6, 1))
            ttk.Label(row, text=mark, style="Accent.TLabel").pack(side="left", padx=(0, 6))
            reg(ttk.Button(row, text="세기 고르기...", style="Small.TButton", width=-1,
                           command=lambda: self._pick_levels(mark))).pack(side="right")
            lbl = ttk.Label(f, foreground="#555", wraplength=wrap, justify="left")
            lbl.pack(anchor="w")
            self.it_level_lbls[mark] = lbl
            return row
        row = source("A")
        reg(ttk.Combobox(row, textvariable=self.it_wl_var, state="readonly", width=9,
                         values=[WL_DISPLAY[wl] for wl in WAVELENGTHS])).pack(side="left", padx=(0, 5))
        od = reg(ttk.Combobox(row, textvariable=self.it_od_var, width=6, state="readonly"))
        od.config(postcommand=lambda: od.config(values=self._od_list()))
        od.pack(side="left")
        row = source("B")
        names = list(self.tl_store.data["leds"])
        self.it_b_led_var = tk.StringVar(value=d.get("b_led") if d.get("b_led") in names else names[0])
        for n in names:
            reg(ttk.Radiobutton(row, text=f"{n} nm", value=n, variable=self.it_b_led_var)).pack(
                side="left", padx=(0, 8))
        t = d.get("times") or {}
        self.it_times = {k: tk.StringVar(value=str(t.get(k, v))) for k, v in (
            ("pre_s", 10), ("steady_s", 10), ("on_s", 5), ("off_s", 5), ("post_s", 10))}
        row = self._row(f, pady=(9, 4))
        self._entry(row, "처음 끔", self.it_times["pre_s"], 4, "초")
        self._entry(row, "고정광만", self.it_times["steady_s"], 4, "초")
        self._entry(row, "끝에 끔", self.it_times["post_s"], 4, "초")
        row = self._row(f)
        self._entry(row, "점멸 켬", self.it_times["on_s"], 4, "초")
        self._entry(row, "끔", self.it_times["off_s"], 4, "초")
        self._entry(row, "서서히 켜기", self.led_ramp_var, 4, "초")
        self.it_repeat_var = tk.BooleanVar(value=bool(d.get("repeat", False)))
        reg(ttk.Checkbutton(f, text="첫 조건을 마지막에 한 번 더 (소자 변화 확인)",
                            variable=self.it_repeat_var)).pack(anchor="w")
        self.it_dual_bias_var = tk.StringVar(value=str(d.get("bias", "-1, 1")))
        fixed = [RANGE_LABELS[x] for x in FIXED_RANGES_A]
        self.it_dual_range_var = tk.StringVar(
            value=d.get("range") if d.get("range") in fixed else IT_DUAL_RANGE)
        return f

    # ---------- 듀얼광 I-T: 고른 세기와 순서 ----------
    def _it_levels(self, mark):
        """이 광원에서 고를 수 있는 세기를 약한 것부터: [(이름, 값 dict), ...]. 고정광에는 '끔'이 있다."""
        if mark == "A":
            wl = WL_DISPLAY_TO_KEY.get(self.it_wl_var.get(), WAVELENGTHS[0])
            ps = sorted(self.led_presets.get(wl, {}).get(self.it_od_var.get(), []),
                        key=lambda q: q["percent"])
            out = [(f"{q['label']} ({q['percent']:g} %)",
                    {"a": q["percent"], "a_label": q["label"],
                     "name": f"{q['label']} ({q['percent']}%)"}) for q in ps]
        else:
            ps = sorted(self.tl_store.data.setdefault("station_presets", {}).get(
                self.it_b_led_var.get(), []), key=lambda q: q["mA"])
            out = [(f"{q['label']} ({q['mA']:g} mA)",
                    {"b": q["mA"] / 1e3, "b_label": q["label"], "name": f"B {q['label']} ({q['mA']:g} mA)"}) for q in ps]
        return ([("끔", {})] if mark == self.it_role_var.get() else []) + out

    def _it_sel_key(self, mark):
        role = "steady" if mark == self.it_role_var.get() else "blink"
        return "|".join([role, mark] + ([self.it_wl_var.get(), self.it_od_var.get()] if mark == "A"
                                        else [self.it_b_led_var.get()]))

    def _it_chosen(self, mark):
        levels = self._it_levels(mark)
        names = self.it_sel.get(self._it_sel_key(mark))
        return [x for x in levels if names is None or x[0] in names]

    def _pick_levels(self, mark):
        levels = self._it_levels(mark)
        steady = mark == self.it_role_var.get()
        if len(levels) <= steady:
            messagebox.showinfo("세기 고르기", "등록된 세기 프리셋이 없습니다. I-V 탭의 광원 "
                                f"{mark} 칸에서 '프리셋 추가'로 먼저 등록하세요.")
            if not levels:
                return
        now = {x[0] for x in self._it_chosen(mark)}
        top = tk.Toplevel(self)
        top.title(f"광원 {mark} 세기 고르기")
        top.transient(self)
        top.resizable(False, False)
        ttk.Label(top, text=f"광원 {mark} · " + ("고정광" if steady else "점멸광"),
                  style="H2.TLabel").pack(padx=14, pady=(14, 2), anchor="w")
        ttk.Label(top, style="Muted.TLabel", text=(
            "고른 세기마다 한 번씩 측정합니다." if steady
            else "한 번의 측정 안에서 약한 것부터 차례로 켭니다.")).pack(padx=14, pady=(0, 8), anchor="w")
        picks = []
        for name, _v in levels:
            var = tk.BooleanVar(value=name in now)
            ttk.Checkbutton(top, text=name, variable=var).pack(padx=18, pady=1, anchor="w")
            picks.append((name, var))
        row = ttk.Frame(top)
        row.pack(padx=14, pady=(8, 0), anchor="w")
        for text, val in (("모두 선택", True), ("모두 해제", False)):
            ttk.Button(row, text=text, style="Small.TButton", width=-1,
                       command=lambda val=val: [v.set(val) for _, v in picks]).pack(side="left", padx=(0, 4))

        def ok():
            self.it_sel[self._it_sel_key(mark)] = [n for n, v in picks if v.get()]
            top.destroy()
            self._refresh_it_plan()
        btns = ttk.Frame(top)
        btns.pack(padx=14, pady=12)
        ttk.Button(btns, text="확인", style="Accent.TButton", command=ok).pack(side="left", padx=4)
        ttk.Button(btns, text="취소", command=top.destroy).pack(side="left", padx=4)
        self._center_dialog(top)
        top.grab_set()
        top.wait_window()

    def _it_dual_plan(self):
        """화면의 듀얼광 설정을 검사해 측정 목록으로 바꾼다. 잘못되면 ValueError."""
        steady = self.it_role_var.get()
        blink = "A" if steady == "B" else "B"
        names = {"pre_s": "처음 끔", "steady_s": "고정광만", "on_s": "점멸 켬", "off_s": "점멸 끔",
                 "post_s": "끝에 끔"}
        t = {}
        for k, var in self.it_times.items():
            try:
                t[k] = float(var.get())
            except ValueError:
                raise ValueError(f"'{names[k]}' 칸에 숫자를 입력하세요.") from None
            if not math.isfinite(t[k]) or t[k] <= 0:
                raise ValueError(f"'{names[k]}' 시간은 0보다 커야 합니다.")
        ramp = self._led_ramp_s()
        if ramp >= min(t["on_s"], t["steady_s"]):
            raise ValueError("서서히 켜는 시간은 점멸 켬 시간과 고정광만 켜는 시간보다 짧아야 합니다.")
        try:
            biases = list(dict.fromkeys(float(x) for x in re.split(
                r"[,;\s]+", self.it_dual_bias_var.get().replace("−", "-").strip()) if x))
        except ValueError:
            biases = []
        if not biases or not all(map(math.isfinite, biases)):
            raise ValueError("Bias는 숫자로 입력하세요. 여러 개면 쉼표로 나눕니다 (예: -1, 1).")
        fixed, lit = self._it_chosen(steady), [v for _, v in self._it_chosen(blink)]
        if not lit:
            raise ValueError(f"점멸광(광원 {blink})의 세기를 하나 이상 고르세요.")
        if not fixed:
            raise ValueError(f"고정광(광원 {steady})의 세기를 하나 이상 고르세요 ('끔'도 됩니다).")
        wl = WL_DISPLAY_TO_KEY.get(self.it_wl_var.get(), WAVELENGTHS[0])
        od, led = self.it_od_var.get().strip() or DEFAULT_OD, self.it_b_led_var.get()
        b_names = {v["b"]: v["b_label"] for _, v in self._it_levels("B") if v}
        return self._dual_plan(steady, wl, od, led, [v for _, v in fixed], lit, biases, t, ramp,
                               self.it_repeat_var.get(), b_names)

    @staticmethod
    def _dual_plan(steady, wl, od, led, fixed, lit, biases, t, ramp, repeat, b_names):
        """고정광 fixed와 점멸광 lit(값 dict 목록)로 듀얼광 측정 목록을 만든다."""
        blink = "A" if steady == "B" else "B"
        runs = []
        for bias in biases:
            for v in fixed:
                v = {k: x for k, x in v.items() if k not in ("name", "b_label")}
                if steady == "B":
                    right = f"{led} nm {v['b'] * 1e3:g} mA" if v else "B off"
                    label = f"{PRETTY_LABEL[wl]} {od} + {right} {bias:g}V"
                else:
                    left = f"{PRETTY_LABEL[wl]} {od} {v['a_label']}" if v else "A off"
                    label = f"{left} + {led} nm blink {bias:g}V"
                runs.append({
                    "bias": bias, "label": label, "steady_off": not v, "repeat": False,
                    "timeline": dual_timeline(v, "steady" if v else "steady (off)", lit, t),
                    "presets": [{"label": x["a_label"], "percent": x["a"]}
                                for x in (lit if blink == "A" else [v] if v else [])],
                    "b_amps": [x["b"] for x in (lit if blink == "B" else [v] if v else [])]})
        if repeat:
            runs.append({**runs[0], "label": runs[0]["label"] + " repeat", "repeat": True})
        sec = sum(x.dur for x in runs[0]["timeline"])
        return {"dual": True, "steady_light": steady, "wl": wl, "od": od, "b_led": led, "b_names": b_names, "runs": runs,
                "times": t, "ramp_s": ramp, "run_s": sec, "total_s": len(runs) * (sec + IT_RUN_EXTRA_S),
                "a_used": any(x["presets"] for x in runs), "b_used": any(x["b_amps"] for x in runs)}

    def _refresh_it_plan(self, *_):
        """고른 세기, 측정 횟수와 예상 시간, 순서 막대를 다시 그린다."""
        if not hasattr(self, "it_plan_cv") or self.busy:
            return
        mode, self._it_plan = self.it_mode_sel.get(), None
        if mode == "dual":
            for mark, lbl in self.it_level_lbls.items():
                chosen = [n.rsplit(" (", 1)[0]
                          for n, _ in self._it_chosen(mark)]
                lbl.config(text=("고정: " if mark == self.it_role_var.get() else "점멸: ")
                           + (", ".join(chosen) or "⚠ 고른 세기가 없습니다"))
            try:
                plan = self._it_dual_plan()
                m = plan["total_s"] / 60
                span = f"약 {m:.0f}분" if m >= 1.5 else f"약 {plan['total_s']:.0f}초"
                self.it_start_btn.config(text=f"듀얼광 I-T {len(plan['runs'])}회 시작 ({span})")
                show = next((x for x in plan["runs"] if not x["steady_off"]), plan["runs"][0])
                self._it_plan = (show["timeline"], plan, (
                    f"총 {len(plan['runs'])}회 · 1회 {plan['run_s']:g}초 · 전체 {span}   "
                    f"아래 순서: {show['label']}"))
            except ValueError as e:
                self.it_start_btn.config(text="듀얼광 I-T 시작")
                self._it_plan = (None, None, f"⚠ {e}")
        elif mode == "light":
            try:
                on, off = float(self.it_light_s_var.get()), float(self.it_dark_s_var.get())
                wl = WL_DISPLAY_TO_KEY.get(self.it_wl_var.get(), WAVELENGTHS[0])
                lit = [v for n, v in self._it_levels("A") if v]
                line = dual_timeline({}, "dark", lit, {
                    "pre_s": 0, "steady_s": off, "on_s": on, "off_s": off, "post_s": 0})[1:-1]
                if lit and on > 0 and off > 0:
                    self._it_plan = (line, {"wl": wl, "steady_light": "B", "b_led": ""},
                                     f"1회 {sum(x.dur for x in line):g}초")
            except ValueError:
                pass
        elif mode == "auto":
            self._it_plan = self._auto_preview()
        if self._it_plan is None:
            self.it_plan_cv.pack_forget()
        else:
            if not self.it_plan_cv.winfo_ismapped():
                self.it_plan_cv.pack(fill="x", pady=(0, 4), before=self.it_canvas)
            self._draw_it_plan()

    # ---------- 조사 구간 막대 ----------
    @staticmethod
    def _plan_states(segs):
        """타임라인을 event_states와 같은 꼴로 바꾼다."""
        out, t = [], 0.0
        for x in segs:
            out.append((t, None if x.a is None else (x.a_label or f"{x.a:g} %"),
                        None if x.b is None else f"{x.b * 1e3:g} mA", None))
            t += x.dur
        return out, t

    def _draw_lanes(self, c, states, end, names, xf, y, em, font):
        """광원마다 한 줄씩, 켜진 구간을 파장 색 막대로 그린다. 그 아래 y좌표를 준다."""
        for col, mark in ((1, "A"), (2, "B")):
            name = names.get(mark)
            if not name:
                continue
            color, h = LIGHT_COLORS.get(name, "#666"), em * 1.35
            c.create_text(xf(0) - em * 0.4, y + h / 2, anchor="e", font=font, fill=color,
                          text=f"{mark} {name}")
            c.create_line(xf(0), y + h, xf(end), y + h, fill="#ddd")
            k = 0
            while k < len(states):
                text, j = states[k][col], k + 1
                while j < len(states) and states[j][col] == text:
                    j += 1              # 이어서 켜진 구간은 막대 하나로 합친다
                if text is not None:
                    x0, x1 = xf(states[k][0]), xf(states[j][0] if j < len(states) else end)
                    if x1 > x0:
                        c.create_rectangle(x0, y, x1, y + h, fill=color, outline="")
                        for t in (text, text.split()[0]):       # 좁으면 숫자만 적는다
                            item = c.create_text((x0 + x1) / 2, y + h / 2, text=t, fill="white", font=font)
                            b = c.bbox(item)
                            if b[2] - b[0] <= x1 - x0:
                                break
                            c.delete(item)
                k = j
            y += h + em * 0.45
        return y

    @staticmethod
    def _lane_names(wl, led, states):
        return {"A": wl if any(x[1] is not None for x in states) else "",
                "B": f"{led} nm" if led and any(x[2] is not None for x in states) else ""}

    def _draw_it_plan(self):
        c, now = self.it_plan_cv, self._it_now
        c.delete("all")
        if now is None and not getattr(self, "_it_plan", None):
            return
        segs, meta, note = (now["segs"], now["p"], "") if now else self._it_plan
        font = (self.theme.get("plot", ""), 8)
        em = 8 * self.winfo_fpixels("1p")
        w = c.winfo_width()
        y = em * 0.5
        if note:
            c.create_text(em * 0.7, y + em * 0.6, text=note, anchor="w", font=font,
                          fill="#c0392b" if note.startswith("⚠") else "#333")
            y += em * 1.7
        if segs and w > 50:
            states, end = self._plan_states(segs)
            x0, x1 = em * 7, w - em * 1.4
            xf = lambda t: x0 + (x1 - x0) * min(t / end, 1.0)  # noqa: E731
            names = self._lane_names(PRETTY_LABEL.get(meta.get("wl"), ""), meta.get("b_led", ""), states)
            top = y
            y = self._draw_lanes(c, states, end, names, xf, y, em, font)
            for k in range(6):
                c.create_text(xf(end * k / 5), y + em * 0.5, text=f"{end * k / 5:.4g}", font=font, fill="#666")
            c.create_text(x0 - em * 0.4, y + em * 0.5, text="시간 (초)", anchor="e", font=font, fill="#666")
            if now:
                x = xf(time.time() - now["t0"])
                c.create_line(x, top - 2, x, y, fill="#000", width=2)
            y += em * 1.3
        c.config(height=max(int(y), 1))

    # ---------- I-T 세션·목록 ----------
    def choose_it_dir(self):
        cur = self.it_dir_var.get()
        d = filedialog.askdirectory(
            parent=self, title="I-T 측정 결과를 저장할 폴더 선택",
            initialdir=cur if os.path.isdir(cur) else os.path.abspath("."))
        if not d:
            return
        d = os.path.normpath(d)
        self.it_dir_var.set(d)
        self.station_cfg["it_export_dir"] = d
        save_json(STATION_CONFIG_FILE, self.station_cfg)
        self.log(f"[I-T] 저장 폴더 지정: {d}")
        if self.it_session is not None:
            if self.it_session.traces:
                self.log("    지금 세션의 CSV는 기존 폴더에 계속 저장됩니다. "
                         "'새 I-T 세션 시작'을 누르면 새 폴더를 씁니다")
            else:
                self.it_session = None      # 빈 세션이면 다음 측정 때 새 폴더에 다시 만든다
                self.it_session_lbl.config(
                    text="I-T 세션: (없음, 측정하면 자동으로 만들어짐)")

    def open_it_dir(self):
        d = self.it_dir_var.get()
        if not os.path.isdir(d):
            messagebox.showinfo("폴더 없음", f"아직 만들어지지 않은 폴더입니다:\n{d}")
            return
        os.startfile(d)

    def start_it_session(self):
        """새 세션을 만든다. 저장 폴더를 쓸 수 없으면 알리고 False를 돌려준다."""
        name = self.sample_name_var.get().strip() or "Sample"
        try:
            self.it_session = ITSession(name, self.it_dir_var.get())
        except OSError as e:
            messagebox.showerror("저장 폴더 오류",
                                 f"I-T 저장 폴더를 쓸 수 없습니다:\n{self.it_dir_var.get()}\n\n{e}\n\n"
                                 "'폴더 선택...'으로 다시 지정하세요.")
            return False
        self.it_session_lbl.config(text=f"I-T 세션: {os.path.basename(self.it_session.dir)}")
        self.log(f"[I-T 세션] 시작: {self.it_session.dir}")
        self._refresh_it_list()
        return True

    def _refresh_it_list(self):
        self._fill_check_list(
            self.it_tree, self.it_session.traces if self.it_session else [],
            lambda n, _t: IT_COLORS[n % len(IT_COLORS)])
        self._redraw_it_plot()

    def _it_toggle_selected(self):
        self._toggle_checked(self.it_session, self._refresh_it_list)

    def _it_delete_selected(self):
        self._delete_checked(self.it_session, self._refresh_it_list)

    def export_it_excel(self):
        if not self.it_session or not self.it_session.traces:
            messagebox.showinfo("내보낼 데이터 없음", "이 세션에 저장된 I-T 측정이 없습니다.")
            return
        try:
            out = self.it_dir_var.get()
            os.makedirs(out, exist_ok=True)
            path = self.it_session.export_excel(
                out, None if getattr(self.it_session, "auto", False) else self.sample_name_var.get().strip())
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("내보내기 실패", str(e))
            return
        self.log(f"[I-T] 엑셀 저장: {path}")
        messagebox.showinfo("내보내기 완료", path)

    # ---------- I-T 그래프 ----------
    def _redraw_it_plot(self):
        c = self.it_canvas
        c.delete("all")
        if self._it_now is not None:
            self._draw_it_plan()
        w, h = c.winfo_width(), c.winfo_height()
        if w <= 1 or h <= 1:
            w, h = int(c.cget("width")), int(c.cget("height"))
        curves, lanes = [], None        # lanes = (제목, 상태 목록, 끝 시각, 줄 이름)
        for k, t in enumerate(self.it_session.traces if self.it_session else []):
            if not t.get("hidden") and t["data"]:
                states = event_states(t)
                if any(x[1] is not None or x[2] is not None for x in states):
                    lanes = (t["label"], states, t["data"][-1][0], self._lane_names(
                        t["info"].get("wavelength", ""), t["info"].get("b_led_nm", ""), states))
                curves.append((t["label"], IT_COLORS[k % len(IT_COLORS)], t["data"]))
        live = list(self._it_live or [])
        if live:
            curves.append(("측정 중", "#FF8000", live))
        now = self._it_now
        if live and now:        # 측정 중에는 지금까지의 구간과 현재 시각을 보인다
            states, t_now = list(now["states"]), min(time.time() - now["t0"], now["total"])
            lanes = ("측정 중", states, t_now, self._lane_names(
                PRETTY_LABEL.get(now["p"].get("wl"), ""), now["p"].get("b_led", ""), states))
        if not curves:
            c.create_text(w // 2, h // 2, fill="gray", justify="center",
                          text="측정 중입니다. 데이터를 기다리고 있습니다." if self.busy
                          else "표시할 I-T 측정이 없습니다")
            return
        log = self.it_log_scale.get()
        ts = [p[0] for _, _, d in curves for p in d]
        ys = [p[1] for _, _, d in curves for p in d if math.isfinite(p[1])]
        if not ys:
            c.create_text(w // 2, h // 2, text="전류 값을 읽을 수 없습니다", fill="gray")
            return
        t0, t1 = min(0.0, min(ts)), max(ts)
        if live:
            t1 = max(t1, self._it_live_total)
        if t1 <= t0:
            t1 = t0 + 1.0
        if log:
            nz = [abs(y) for y in ys if y != 0] or [1e-12, 1e-6]
            lo = math.floor(math.log10(min(nz)))
            hi = max(math.ceil(math.log10(max(nz))), lo + 1)
            ticks = [(d, f"1e{d}") for d in range(lo, hi + 1)]
        else:
            lo, hi = min(ys), max(ys)
            pad = (hi - lo) * 0.08 or abs(hi) * 0.1 or 1e-12
            lo, hi = lo - pad, hi + pad
            ticks = [(lo + (hi - lo) * k / 5, f"{lo + (hi - lo) * k / 5:.3g}") for k in range(6)]

        font = self.theme.get("plot", "")
        fs = max(8, min(11, int(w / self.theme.get("scale", 1.0) / 62)))
        em = fs * self.winfo_fpixels("1p")
        ml, mr, mb = int(em * 7), int(em * 1.4), int(em * 3.8)
        mt = self._draw_legend(c, [(label, color) for label, color, _ in curves],
                               ml, w - mr, em, (font, fs), max_rows=IT_LEGEND_ROWS)
        pw = max(w - ml - mr, 10)
        if lanes and any(lanes[3].values()):
            if len(curves) > 1:
                c.create_text(ml, mt + em * 0.4, anchor="w", font=(font, fs - 1), fill="#666",
                              text=f"조사 구간: {lanes[0]}")
                mt += int(em * 1.3)
            lane_top = mt
            mt = int(self._draw_lanes(c, lanes[1], lanes[2], lanes[3],
                                      lambda t: ml + (min(max(t, t0), t1) - t0) / (t1 - t0) * pw,
                                      mt, em, (font, fs - 1)) + em * 0.2)
        ph = max(h - mt - mb, 10)

        def xy(t, y):
            if log:
                y = math.log10(abs(y)) if y else lo
            y = min(max(y, lo), hi)
            return ml + (t - t0) / (t1 - t0) * pw, mt + (1 - (y - lo) / (hi - lo)) * ph

        if lanes and any(lanes[3].values()):    # 점멸광이 켜진 구간만 옅게 칠한다
            for k, (ts0, a, b, blink) in enumerate(lanes[1]):
                if blink:
                    ts1 = lanes[1][k + 1][0] if k + 1 < len(lanes[1]) else lanes[2]
                    name = lanes[3][blink]
                    c.create_rectangle(xy(max(ts0, t0), hi)[0], mt, xy(min(ts1, t1), hi)[0], mt + ph,
                                       outline="", fill=_tint(LIGHT_COLORS.get(name, "#666")))
            if live and now:
                x = ml + (min(max(lanes[2], t0), t1) - t0) / (t1 - t0) * pw
                c.create_line(x, lane_top, x, mt + ph, fill="#000", dash=(4, 3))

        for v, text in ticks:
            y = mt + (1 - (v - lo) / (hi - lo)) * ph
            c.create_line(ml, y, ml + pw, y, fill="#eee")
            c.create_text(ml - 5, y, text=text, anchor="e", font=(font, fs))
        for k in range(7):
            x = ml + pw * k / 6
            c.create_line(x, mt, x, mt + ph, fill="#eee")
            c.create_text(x, mt + ph + em, text=f"{t0 + (t1 - t0) * k / 6:.4g}", font=(font, fs))
        c.create_rectangle(ml, mt, ml + pw, mt + ph, outline="#999")
        c.create_text(ml + pw / 2, h - em * 0.9, text="Time (s)", font=(font, fs + 1))
        c.create_text(em * 0.9, mt + ph / 2, text="|I| (A)" if log else "Current (A)",
                      angle=90, font=(font, fs + 1))
        for _label, color, data in curves:
            pts = []
            # 화면 표시만 솎는다. 저장 데이터는 전체 점을 그대로 유지한다.
            for t, y, *_ in data[::max(1, len(data) // 2000)]:
                if math.isfinite(y):
                    pts.extend(xy(t, y))
            if len(pts) >= 4:
                c.create_line(*pts, fill=color, width=1.6)
            elif pts:
                c.create_oval(pts[0] - 2, pts[1] - 2, pts[0] + 2, pts[1] + 2,
                              fill=color, outline=color)

    # ---------- I-T 측정 ----------
    def _start_it(self):
        """입력값을 메인 스레드에서 읽고 검사한 뒤 측정 스레드를 시작한다."""
        if self.busy:
            return
        if self.it_mode_sel.get() == "auto":
            self._start_auto()
            return
        if self.it_mode_sel.get() == "dual":
            self._start_it_dual()
            return
        dark_only = self.it_mode_sel.get() == "dark"
        try:
            p = {"dark_only": dark_only}
            fields = [("bias", self.it_bias_var, "Bias"),
                      ("interval", self.it_interval_var, "측정 간격")]
            if dark_only:
                fields.append(("dark_s", self.it_dark_only_var, "다크 측정 시간"))
            else:
                fields += [("dark_s", self.it_dark_s_var, "꺼짐 시간"),
                           ("light_s", self.it_light_s_var, "켜짐 시간")]
            for key, var, name in fields:
                try:
                    p[key] = float(var.get())
                except ValueError:
                    raise ValueError(f"{name} 칸에 숫자를 입력하세요.") from None
                if not math.isfinite(p[key]) or (key != "bias" and p[key] <= 0):
                    raise ValueError(f"{name}은(는) 0보다 커야 합니다.")
            if not 0.01 <= p["interval"] <= 10:
                raise ValueError("측정 간격은 0.01~10초여야 합니다.")
            if self.smu is None:
                raise ValueError("먼저 Keithley를 연결하세요.")
            rng = self.it_range_var.get()
            p["range_A"] = next((r for r in FIXED_RANGES_A if RANGE_LABELS[r] == rng), None)
            p["live"] = self.it_live_var.get()
            p["chans"] = self._collect_smu_channels()
            p["ms"] = self._collect_measure_settings()
            sweep = self._sweep_channel(p["chans"])
            if sweep["mode"] != 1:
                raise ValueError("I-T 측정은 스윕 채널이 전압원이어야 합니다 (설정 탭 SMU 구성 확인).")
            p["ch"] = sweep
            if not dark_only:
                if self.led is None:
                    raise ValueError("먼저 BioLED를 연결하세요.")
                p["ramp_s"] = self._led_ramp_s()
                if p["ramp_s"] >= p["light_s"]:
                    raise ValueError("서서히 켜는 시간은 켜짐 시간보다 짧아야 합니다.")
                wl = WL_DISPLAY_TO_KEY.get(self.it_wl_var.get(), WAVELENGTHS[0])
                od = self.it_od_var.get().strip() or DEFAULT_OD
                p["wl"], p["od"] = wl, od
                p["presets"] = sorted((dict(q) for q in self.led_presets.get(wl, {}).get(od, [])),
                                      key=lambda q: q["percent"])
                if not p["presets"]:
                    raise ValueError(f"{PRETTY_LABEL[wl]} · {od}에 등록된 세기 프리셋이 없습니다. "
                                     "I-V 탭에서 먼저 등록하세요.")
        except Exception as e:  # noqa: BLE001
            messagebox.showwarning("I-T 측정", str(e))
            return
        self._save_last_used_it()
        if not self._it_manual_session():
            return
        p["session"] = self.it_session
        self._run_worker(self._measure_it, p, what="다크 I-T" if dark_only else "광원 I-T")
        self._redraw_it_plot()

    def _start_it_dual(self):
        try:
            p = self._it_dual_plan()
            try:
                p["interval"] = float(self.it_interval_var.get())
            except ValueError:
                raise ValueError("측정 간격 칸에 숫자를 입력하세요.") from None
            if not 0.01 <= p["interval"] <= 10:
                raise ValueError("측정 간격은 0.01~10초여야 합니다.")
            if self.smu is None:
                raise ValueError("먼저 Keithley를 연결하세요.")
            if self.led is None:
                raise ValueError("먼저 BioLED를 연결하세요. 연결하지 않으면 꺼져 있는지 확인할 수 없습니다.")
            if p["b_used"] and self.tl is None:
                raise ValueError("먼저 오른쪽 위 '2400 연결'을 누르세요.")
            amps = [x for run in p["runs"] for x in run["b_amps"]]
            lim = min(self.tl_store.led(p["b_led"])["max_a"], ABS_MAX_A)
            if amps and max(amps) > lim * (1 + 1e-9):
                raise ValueError(f"{p['b_led']} nm 프리셋 {max(amps) * 1e3:g} mA가 상한 {lim * 1e3:g} mA를 넘습니다.")
            p["range_A"] = next(x for x in FIXED_RANGES_A
                                if RANGE_LABELS[x] == self.it_dual_range_var.get())
            p["live"] = self.it_live_var.get()
            p["chans"] = self._collect_smu_channels()
            p["ms"] = self._collect_measure_settings()
            p["ch"] = self._sweep_channel(p["chans"])
            if p["ch"]["mode"] != 1:
                raise ValueError("I-T 측정은 스윕 채널이 전압원이어야 합니다 (설정 탭 SMU 구성 확인).")
        except Exception as e:  # noqa: BLE001
            messagebox.showwarning("듀얼광 I-T", str(e))
            return
        self._save_last_used_it()
        if not self._it_manual_session():
            return
        p["session"] = self.it_session
        self._run_worker(self._measure_it_dual, p, what="듀얼광 I-T")
        self._redraw_it_plot()

    # ======================================================
    # I-T 자동 측정: 측정 프리셋을 순서대로 실행한다
    # ======================================================
    def _build_auto_box(self, parent, wrap):
        reg = self._register_busy_widget
        f = ttk.Frame(parent)
        row = self._row(f)
        ttk.Label(row, text="실행 목록 (위에서부터 잽니다)", style="Muted.TLabel").pack(side="left")
        reg(ttk.Button(row, text="프리셋 관리...", style="Small.TButton", width=-1,
                       command=self._auto_manage)).pack(side="right")
        self.auto_list = ttk.Frame(f)
        self.auto_list.pack(fill="x")
        self.auto_checks = {}
        row = self._row(f, pady=(5, 2))
        self.auto_demo_lbl = ttk.Label(row, foreground="#555", justify="left",
                                       wraplength=int(wrap * 0.72))
        self.auto_demo_lbl.pack(side="left", fill="x", expand=True)
        reg(ttk.Button(row, text="데모 세기...", style="Small.TButton", width=-1,
                       command=self._auto_demo_dialog)).pack(side="right")
        self.auto_warn_lbl = ttk.Label(f, foreground="#c0392b", wraplength=wrap, justify="left")
        box = ttk.Frame(f)
        box.pack(fill="x", pady=(3, 0))
        sc = self.theme.get("scale", 1.0)
        cols = (("on", "", 26), ("name", "단계", 170), ("n", "횟수", 40), ("t", "시간", 48),
                ("state", "상태", 60))
        self.auto_tree = tv = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings",
                                           height=9, selectmode="browse")
        for key, text, w in cols:
            tv.heading(key, text=text)
            tv.column(key, width=int(w * sc), minwidth=20, stretch=key == "name",
                      anchor="w" if key == "name" else "center")
        sb = ttk.Scrollbar(box, orient="vertical", command=tv.yview)
        tv.config(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tv.pack(side="left", fill="x", expand=True)
        tv.tag_configure("head", background="#f1eeeb")
        tv.tag_configure("off", foreground="#aaa")
        tv.tag_configure("run", background="#fff3cd")
        tv.tag_configure("bad", foreground="#c0392b")
        tv.tag_configure("done", foreground=UI_OK)
        tv.bind("<Button-1>", self._auto_tree_click)
        row = self._row(f, pady=(4, 0))
        reg(ttk.Button(row, text="고른 줄부터 시작", style="Small.TButton", width=-1,
                       command=self._auto_from_selected)).pack(side="left")
        reg(ttk.Button(row, text="처음부터", style="Small.TButton", width=-1,
                       command=lambda: self._auto_set_from(0))).pack(side="left", padx=4)
        ttk.Label(row, text="맨 앞 칸을 누르면 뺍니다", style="Muted.TLabel").pack(side="right")
        return f

    def _auto_save(self):
        try:
            save_json(IT_SEQ_FILE, self.seq_cfg)
        except OSError as e:
            self.log(f"⚠ 자동 측정 프리셋을 저장하지 못했습니다: {e}")

    def _auto_rebuild(self, keep_state=True):
        """프리셋이나 체크가 바뀌었을 때 실행 목록과 단계 표를 다시 만든다."""
        cfg, demo = self.seq_cfg, self.seq_cfg["demo"]
        for w in self.auto_list.winfo_children():
            self._busy_widgets = [x for x in self._busy_widgets if x is not w]
            w.destroy()
        self.auto_checks = {}
        for p in cfg["presets"]:
            n = sum(auto.step_runs(x, demo) for x in p["steps"])
            sec = sum(auto.step_seconds(x, demo, IT_RUN_EXTRA_S) for x in p["steps"])
            var = tk.BooleanVar(value=p["id"] in cfg["checked"])
            cb = ttk.Checkbutton(self.auto_list, variable=var, command=self._auto_checked,
                                 text=f"{p['name']}   {n}회 · {self._span(sec)}")
            self._register_busy_widget(cb).pack(anchor="w")
            self.auto_checks[p["id"]] = var
        old = {(x["pid"], x["k"]): x for x in self._auto_rows} if keep_state else {}
        rows = []
        for p in cfg["presets"]:
            if p["id"] in cfg["checked"]:
                for k, step in enumerate(p["steps"], 1):
                    was = old.get((p["id"], k))
                    same = was is not None and was["step"] == step
                    rows.append({"pid": p["id"], "preset": p, "k": k, "step": step,
                                 "on": was["on"] if same else True,
                                 "state": was["state"] if same else "대기"})
        if [(x["pid"], x["k"]) for x in rows] != [(x["pid"], x["k"]) for x in self._auto_rows]:
            self._auto_from = 0
        self._auto_rows = rows
        chosen = [f"{k}: {', '.join(x or '?' for x in demo[k])}" for k in auto.DEMO_KEYS]
        self.auto_demo_lbl.config(text="데모 세기\n" + "\n".join(chosen))
        self._auto_refresh()

    @staticmethod
    def _span(sec):
        return f"약 {sec / 60:.0f}분" if sec >= 90 else f"약 {sec:.0f}초"

    def _auto_checked(self):
        self.seq_cfg["checked"] = [k for k, v in self.auto_checks.items() if v.get()]
        self._auto_save()
        self._auto_rebuild()

    def _auto_todo(self):
        """이번에 잴 줄 [(번호, 줄), ...]."""
        return [(i, x) for i, x in enumerate(self._auto_rows) if x["on"] and i >= self._auto_from]

    def _auto_warning(self):
        groups = {}
        for _i, x in self._auto_todo():
            groups.setdefault(x["pid"], {**x["preset"], "steps": []})["steps"].append(x["step"])
        return auto.order_warning(list(groups.values()))

    def _auto_refresh(self):
        """단계 표, 경고, 시작 단추를 지금 상태로 다시 그린다."""
        demo, tv = self.seq_cfg["demo"], self.auto_tree
        sel = tv.selection()
        tv.delete(*tv.get_children())
        last = None
        for i, x in enumerate(self._auto_rows):
            if x["pid"] != last:
                last = x["pid"]
                tv.insert("", "end", iid=f"h{i}", values=("", x["preset"]["name"], "", "", ""), tags=("head",))
            skip = not x["on"] or (i < self._auto_from and x["state"] == "대기")
            state = "건너뜀" if skip and x["state"] == "대기" else x["state"]
            tag = {"측정 중": "run", "실패": "bad", "중단": "bad", "완료": "done"}.get(x["state"], "off" if skip else "")
            bias = "/".join(f"{b:+g}" for b in x["step"]["bias"])
            tv.insert("", "end", iid=str(i), tags=(tag,) if tag else (), values=(
                "☑" if x["on"] else "☐", f"{'▶ ' if i == self._auto_from and i else ''}{x['k']}. {x['step']['title']} ({bias} V)",
                auto.step_runs(x["step"], demo),
                self._span(auto.step_seconds(x["step"], demo, IT_RUN_EXTRA_S))[2:], state))
        now = next((str(i) for i, x in enumerate(self._auto_rows) if x["state"] == "측정 중"), None)
        if now:
            tv.see(now)
        elif sel and tv.exists(sel[0]):
            tv.selection_set(sel[0])
        warn = self._auto_warning()
        self.auto_warn_lbl.config(text="⚠ " + warn if warn else "")
        if warn:
            self.auto_warn_lbl.pack(anchor="w", before=self.auto_tree.master, pady=(2, 0))
        else:
            self.auto_warn_lbl.pack_forget()
        todo = [x["step"] for _i, x in self._auto_todo()]
        n = sum(auto.step_runs(x, demo) for x in todo)
        sec = sum(auto.step_seconds(x, demo, IT_RUN_EXTRA_S) for x in todo)
        if self.it_mode_sel.get() == "auto":
            self.it_start_btn.config(text=f"시작 ({n}회, {self._span(sec)})" if n else "시작 (고른 단계 없음)")
        self._refresh_it_plan()

    def _auto_tree_click(self, e):
        tv = self.auto_tree
        iid = tv.identify_row(e.y)
        if self.busy or not iid.isdigit() or tv.identify_column(e.x) != "#1":
            return None
        self._auto_rows[int(iid)]["on"] ^= True
        self._auto_refresh()
        return "break"

    def _auto_from_selected(self):
        sel = self.auto_tree.selection()
        if not sel or not sel[0].isdigit():
            messagebox.showinfo("시작 단계", "표에서 시작할 단계를 먼저 고르세요.")
            return
        self._auto_set_from(int(sel[0]))

    def _auto_set_from(self, i):
        self._auto_from = i
        for k, x in enumerate(self._auto_rows):     # 다시 잴 줄만 '대기'로 되돌린다
            if k >= i:
                x["state"] = "대기"
        self._auto_refresh()

    def _auto_stop_after(self):
        self._auto_stop_evt.set()
        self.auto_stop_btn.state(["disabled"])
        self.log("[자동] 지금 단계가 끝나면 멈춥니다")

    # ---------- 단계 → 측정 조건 ----------
    def _auto_levels(self, step, mark, demo):
        """단계에 적힌 세기 이름을 지금 프리셋의 값으로 바꾼다. (값 목록, 문제 목록). 약한 것부터."""
        if mark == "A":
            where, names = step["wl"][:-2], step["a"]
            ps = self.led_presets.get(step["wl"], {}).get(step["od"], [])
            title = f"{PRETTY_LABEL[step['wl']]} · {step['od']}"
        else:
            where, names = step["b_led"], step["b"]
            ps = self.tl_store.data.get("station_presets", {}).get(step["b_led"], [])
            title = f"{step['b_led']} nm (광원 B)"
        names, bad = auto.expand(names, demo, where)
        out = []
        for n in names:
            if n == auto.OFF:
                out.append({})
                continue
            q, err = auto.find_level(n, ps, title)
            if err:
                bad.append(err)
            elif mark == "A":
                out.append({"a": q["percent"], "a_label": q["label"], "name": f"{q['label']} ({q['percent']}%)"})
            else:
                out.append({"b": q["mA"] / 1e3, "b_label": q["label"], "name": f"B {q['label']} ({q['mA']:g} mA)"})
        return sorted(out, key=lambda v: v.get("a", v.get("b", -1.0))), bad

    def _auto_step_params(self, step, demo):
        """단계 하나를 _measure_it / _measure_it_dual이 받는 조건으로 바꾼다. (조건, 문제 목록)"""
        bad = []
        p = {"interval": float(step["interval"]), "auto": True}
        p["range_A"] = next((x for x in FIXED_RANGES_A if RANGE_LABELS[x] == step["range"]), None)
        if p["range_A"] is None:
            bad.append(f"Range '{step['range']}'를 쓸 수 없습니다")
        if step["mode"] == "dark":
            p.update(dark_only=True, dark_s=float(step["dark_s"]))
            return p, bad
        fixed, lit = step["role"], "A" if step["role"] == "B" else "B"
        got = {}
        for mark in "AB":
            got[mark], err = self._auto_levels(step, mark, demo)
            bad += err
        blink = [v for v in got[lit] if v]
        if not bad and (not blink or not got[fixed]):
            bad.append(f"'{step['title']}' 단계에 켤 세기가 없습니다")
        t, ramp = step["times"], float(step["ramp"])
        if ramp >= min(t["on_s"], t["steady_s"]):
            bad.append(f"'{step['title']}' 단계의 서서히 켜기 시간이 너무 깁니다")
        lim = min(self.tl_store.led(step["b_led"])["max_a"], ABS_MAX_A)
        for v in got["B"]:
            if v and v["b"] > lim * (1 + 1e-9):
                bad.append(f"{step['b_led']} nm '{v['b_label']}' {v['b'] * 1e3:g} mA가 상한 {lim * 1e3:g} mA를 넘습니다")
        if bad:
            return p, bad
        names = {v["b"]: v["b_label"] for v in got["B"] if v}
        p.update(self._dual_plan(fixed, step["wl"], step["od"], step["b_led"], got[fixed], blink,
                                 step["bias"], t, ramp, bool(step.get("repeat")), names))
        return p, bad

    def _auto_preview(self):
        """순서 막대에 보일 다음 단계."""
        todo = self._auto_todo()
        if not todo:
            return None
        x = todo[0][1]
        p, bad = self._auto_step_params(x["step"], self.seq_cfg["demo"])
        if bad:
            return None, None, f"⚠ {bad[0]}" + (f" 외 {len(bad) - 1}건" if len(bad) > 1 else "")
        if p.get("dark_only"):
            return None, None, f"다음: {x['preset']['name']} {x['k']}. {x['step']['title']}"
        show = next((q for q in p["runs"] if not q["steady_off"]), p["runs"][0])
        return show["timeline"], p, f"다음: {x['preset']['name']} {x['k']}단계   아래 순서: {show['label']}"

    # ---------- 시작 ----------
    def _start_auto(self):
        todo = self._auto_todo()
        if not todo:
            messagebox.showinfo("자동 측정", "실행할 측정 프리셋이나 단계를 고르세요.")
            return
        cfg, bad, jobs, common = self.seq_cfg, [], [], {}
        if self.smu is None:
            bad.append("4200이 연결되지 않았습니다")
        if self.led is None:
            bad.append("BioLED가 연결되지 않았습니다")
        amps = {}
        for i, x in todo:
            p, err = self._auto_step_params(x["step"], cfg["demo"])
            bad += [f"{x['preset']['name']} {x['k']}단계: {m}" for m in err]
            for run in p.get("runs", []):
                for a in run["b_amps"]:
                    amps[p["b_led"]] = max(a, amps.get(p["b_led"], 0))
            jobs.append((i, x, p))
        if self.tl is None:
            bad.append("2400이 연결되지 않았습니다")
        else:
            try:
                self.tl.inst.query("*IDN?")
            except Exception as e:  # noqa: BLE001
                bad.append(f"2400이 응답하지 않습니다 ({e})")
        try:
            common = {"chans": self._collect_smu_channels(), "ms": self._collect_measure_settings(),
                      "live": self.it_live_var.get()}
            common["ch"] = self._sweep_channel(common["chans"])
            if common["ch"]["mode"] != 1:
                bad.append("스윕 채널이 전압원이 아닙니다 (설정 탭 SMU 구성 확인)")
        except Exception as e:  # noqa: BLE001
            bad.append(str(e))
        base = self.it_dir_var.get()
        try:
            os.makedirs(base, exist_ok=True)
        except OSError as e:
            bad.append(f"저장 폴더를 쓸 수 없습니다: {e}")
        if bad:
            bad = list(dict.fromkeys(bad))
            more = f"\n· ... 외 {len(bad) - 20}건" if len(bad) > 20 else ""
            messagebox.showwarning("시작할 수 없습니다", "\n".join(f"· {m}" for m in bad[:20]) + more)
            return
        warn = self._auto_warning()
        if warn and not messagebox.askyesno("측정 순서", warn + "\n\n이 순서로 시작할까요?",
                                            icon="warning", default="no"):
            return
        n = sum(len(p["runs"]) if "runs" in p else len(x["step"]["bias"]) for _i, x, p in jobs)
        sec = sum(auto.step_seconds(x["step"], cfg["demo"], IT_RUN_EXTRA_S) for _i, x, _p in jobs)
        name = self.sample_name_var.get().strip() or "Sample"
        if not messagebox.askokcancel("시작 전 확인", (
                f"샘플명: {name}\n측정: {n}회, {self._span(sec)}\n\n아래를 직접 확인한 뒤 '확인'을 누르세요.\n\n"
                "□ 소자 접촉\n□ OD1 필터\n□ 현미경 I–T 높이\n□ 서브 LED 위치"), default="cancel"):
            return
        self._auto_ask_volts(amps)
        first = todo[0][1]
        keep = self._auto_open.get(first["pid"])
        if not (keep and first["k"] > 1 and keep.sample_name == name + first["preset"].get("suffix", "")
                and os.path.dirname(keep.dir) == base):
            keep = None
        self._save_last_used_it()
        for _i, x in todo:
            x["state"] = "대기"
        self._auto_stop_evt.clear()
        self._auto_running = True
        self._run_worker(self._run_auto, jobs, common, name, base, keep, what="자동 측정")
        self._auto_refresh()
        self._it_left._cv.yview_moveto(1.0)     # 낮은 화면에서도 단계 표가 보이게 한다

    def _auto_ask_volts(self, amps):
        """전압 제한에 걸릴 수 있는 LED는 측정 도중이 아니라 시작 전에 묻는다."""
        store = self.tl_store.data
        known = store.get("v_ok_mA", {}).get(store.get("wiring", "shared"), {})
        for led, a in amps.items():
            if led in self._tl_over or a * 1e3 <= known.get(led, 0) * 1.0001:
                continue
            lim = self.tl_store.led(led)["compliance_v"]
            if messagebox.askyesno("광원 B 전압", (
                    f"{led} nm를 최대 {a * 1e3:g} mA로 켭니다.\n이 프로그램이 {lim:g} V 안에서 켜 본 최대는 "
                    f"{known.get(led, 0):g} mA입니다.\n\n전압이 {lim:g} V를 넘어야 하면 {ABS_MAX_V:g} V까지 "
                    "허용할까요?\n\n'아니요'를 누르면 실제로 걸렸을 때 측정을 멈추고 다시 묻습니다."),
                    icon="warning", default="no"):
                self._tl_over.add(led)
                self.log(f"[2400] {led} nm {lim:g} V 초과: 자동 측정 전에 사용자가 허용함")

    # ---------- 실행 (측정 스레드) ----------
    def _ui_wait(self, fn, default):
        """화면 스레드에서 fn을 부르고 답을 기다린다. 중단하면 default."""
        box, done = {"v": default}, threading.Event()

        def go():
            try:
                box["v"] = fn()
            finally:
                done.set()
        self.after(0, go)
        while not done.wait(0.1):
            if self._abort_evt.is_set():
                return default
        return box["v"]

    def _run_auto(self, jobs, common, name, base, keep):
        groups = []
        for i, x, p in jobs:
            if not groups or groups[-1][0]["id"] != x["pid"]:
                groups.append((x["preset"], []))
            groups[-1][1].append((i, x, p))
        files, flags, row, sess, preset, ran = [], [], None, None, None, 0
        try:
            for g, (preset, items) in enumerate(groups):
                sess = keep if g == 0 and keep else ITSession(name + preset.get("suffix", ""), base)
                sess.auto = True
                self.it_session = sess
                self._auto_open[preset["id"]] = sess
                self.after(0, lambda s=sess: self.it_session_lbl.config(
                    text=f"I-T 세션: {os.path.basename(s.dir)}"))
                self.log(f"[자동] {preset['name']} 시작: {sess.dir}")
                for n, (i, row, p) in enumerate(items):
                    if ran and self._auto_stop_evt.is_set():
                        self._auto_pause(i, sess, preset, files)
                        return
                    if self._abort_evt.is_set():
                        raise MeasurementAborted()
                    row["state"] = "측정 중"
                    self._auto_from = i
                    self.after(0, self._auto_refresh)
                    self._auto_step(row, {**p, **common}, preset, sess)
                    row["state"] = "완료"
                    ran += 1
                    self.after(0, self._auto_refresh)
                flags += [f"{t['label']}: {t['info']['check']}" for t in sess.traces if t["info"].get("check")]
                made = self._auto_export(sess, preset)
                files += made
                self._auto_open.pop(preset["id"], None)
                row, more = None, g + 1 < len(groups)
                if preset.get("review") and made and more:
                    if not self._ui_wait(lambda m=made: self._auto_review(m), False):
                        self._auto_from = groups[g + 1][1][0][0]
                        self.log("[자동] 점검 뒤에 멈췄습니다. '시작'을 누르면 다음 프리셋부터 측정합니다")
                        return
                if more and self._auto_stop_evt.is_set():
                    self._auto_from = groups[g + 1][1][0][0]
                    self.log("[자동] 단계가 끝나 멈췄습니다")
                    return
            self._auto_from = 0
            text = "모든 단계가 끝났습니다.\n\n" + ("\n".join(files) if files else "저장한 데이터가 없습니다 (Dry-run).")
            if flags:
                text += "\n\n확인이 필요한 측정:\n" + "\n".join(f"· {x}" for x in flags[:15]) + (
                    f"\n· ... 외 {len(flags) - 15}건" if len(flags) > 15 else "")
            self.after(0, lambda: messagebox.showinfo("자동 측정 완료", text))
        except Exception as e:
            aborted = isinstance(e, MeasurementAborted)
            if row is not None:
                row["state"] = "중단" if aborted else "실패"
            if sess is not None and sess.traces:
                try:
                    self._auto_export(sess, preset, "_중단")
                except Exception as x:  # noqa: BLE001
                    self.log(f"⚠ 멈춘 뒤 엑셀을 만들지 못했습니다 (CSV는 있음): {x}")
            if not aborted:
                self.after(0, lambda m=str(e): messagebox.showerror("자동 측정을 멈췄습니다", (
                    f"{m}\n\n끝난 측정은 저장되어 있습니다. 원인을 확인한 뒤 '시작'을 누르면 "
                    "멈춘 단계부터 이어서 잽니다.")))
            raise
        finally:
            self._auto_running = False
            self.after(0, self._auto_refresh)

    def _auto_pause(self, i, sess, preset, files):
        """'이 단계 끝나고 멈춤'. 다음 단계부터 이어서 잴 수 있게 둔다."""
        self._auto_from = i
        if sess.traces:
            files += self._auto_export(sess, preset, "_중단")
        self.log("[자동] 단계가 끝나 멈췄습니다. '시작'을 누르면 다음 단계부터 이어서 잽니다")

    def _auto_step(self, row, p, preset, sess):
        step = row["step"]
        p["session"] = sess
        p["extra"] = {"auto_preset": preset["name"], "auto_step": row["k"], "blind": auto.is_blind(step)}
        p["prefix"] = self._busy_what = f"{preset['name']} {row['k']}/{len(preset['steps'])}단계"
        if step["mode"] != "dark":
            self._measure_it_dual(p)
            return
        for bias in step["bias"]:
            if self.tl is not None:
                self.tl.off()
            self._measure_it({**p, "bias": float(bias)})

    def _auto_export(self, sess, preset, tag=""):
        if not sess.traces:
            return []
        base = os.path.dirname(sess.dir)
        name = preset["name"].replace("−", "-") + tag
        out = [sess.export_excel(base, tag=name)]
        if any(t["info"].get("blind") for t in sess.traces):
            out.append(sess.export_excel(base, tag=name, blind=True))
        for x in out:
            self.log(f"[자동] 엑셀 저장: {x}")
        return out

    def _auto_review(self, files):
        """점검이 끝나면 파일 위치를 알리고 계속할지 묻는다. 결과는 사람이 파일로 따로 확인한다."""
        return messagebox.askyesno("점검 측정이 끝났습니다", (
            "\n".join(files) + "\n\n바로 다음 프리셋을 측정할까요?\n\n"
            "파일을 먼저 확인하려면 '아니요'를 누르세요. 확인한 뒤 '시작'을 누르면 다음 프리셋부터 측정합니다."),
            default="no")

    # ---------- 데모 세기 ----------
    def _auto_presets_of(self, key):
        """데모 세기를 고를 세기 프리셋 목록 (원본 목록 그대로)."""
        if key == "940":
            return self.led_presets.setdefault(auto.A_WL, {}).setdefault(auto.A_OD, [])
        return self.tl_store.data.setdefault("station_presets", {}).setdefault(key, [])

    def _auto_demo_dialog(self):
        top = tk.Toplevel(self)
        top.title("데모 세기")
        top.transient(self)
        top.resizable(False, False)
        ttk.Label(top, text="데모에 쓸 세기를 3개씩 고르세요", style="H2.TLabel").pack(
            padx=14, pady=(14, 2), anchor="w")
        ttk.Label(top, style="Muted.TLabel", justify="left", text=(
            "· 데모 −1 V와 +1 V에 같은 값이 들어가고, 소자를 바꿔도 유지됩니다.\n"
            "· 새 세기는 아래 칸에 이름과 값을 적고 '등록'을 누르면 세기 프리셋에 추가됩니다."
        )).pack(padx=14, pady=(0, 8), anchor="w")
        grid = ttk.Frame(top)
        grid.pack(padx=14, anchor="w")
        picks, combos = {}, {}

        def fill():
            for key, cbs in combos.items():
                ps = sorted(self._auto_presets_of(key), key=lambda q: q.get("percent", q.get("mA")))
                for cb in cbs:
                    cb.config(values=[""] + [q["label"] for q in ps])

        def add(key, name, val):
            unit, hi = ("%", 100.0) if key == "940" else (
                "mA", min(self.tl_store.led(key)["max_a"], ABS_MAX_A) * 1e3)
            label = name.get().strip()
            try:
                x = float(val.get())
                if not label or not 0 < x <= hi:
                    raise ValueError
            except ValueError:
                messagebox.showwarning("세기 등록", f"이름과 0 초과 {hi:g} {unit} 이하의 값을 입력하세요.", parent=top)
                return
            ps = self._auto_presets_of(key)
            if any(auto.level_key(q["label"]) == auto.level_key(label) for q in ps):
                messagebox.showwarning("세기 등록", f"'{label}'은 이미 있는 이름입니다.", parent=top)
                return
            if key == "940":
                ps.append({"label": label, "percent": round(x, 1)})
                save_json(BIOLED_PRESETS_FILE, self.led_presets)
                self._refresh_led_presets()
            else:
                ps.append({"label": label, "mA": round(x, 4)})
                self.tl_store.save()
                i = self.tl_combo.current()
                self._tl_fill()
                if i >= 0 and key == self.tl_led.get():
                    self.tl_combo.current(i)
            self.log(f"[자동] 세기 등록: {key} nm · {label} ({x:g} {unit})")
            name.set("")
            fill()
        for r, key in enumerate(auto.DEMO_KEYS):
            ttk.Label(grid, text=f"{key} nm" + (f" · {auto.A_OD}" if key == "940" else "")).grid(
                row=r, column=0, sticky="w", padx=(0, 8), pady=3)
            picks[key], combos[key] = [], []
            for k in range(3):
                var = tk.StringVar(value=self.seq_cfg["demo"][key][k])
                cb = ttk.Combobox(grid, textvariable=var, width=10, state="readonly")
                cb.grid(row=r, column=1 + k, padx=2)
                picks[key].append(var)
                combos[key].append(cb)
            name, val = tk.StringVar(), tk.StringVar()
            ttk.Label(grid, text="새 세기", style="Muted.TLabel").grid(row=r, column=4, padx=(16, 4))
            ttk.Entry(grid, textvariable=name, width=9).grid(row=r, column=5)
            ttk.Entry(grid, textvariable=val, width=7).grid(row=r, column=6, padx=(4, 2))
            ttk.Label(grid, text="%" if key == "940" else "mA", style="Muted.TLabel").grid(row=r, column=7, sticky="w")
            ttk.Button(grid, text="등록", style="Small.TButton", width=-1,
                       command=lambda key=key, a=name, b=val: add(key, a, b)).grid(row=r, column=8, padx=(4, 0))
        fill()

        def ok():
            demo = {k: [v.get() for v in vs] for k, vs in picks.items()}
            for key, vals in demo.items():
                got = [auto.level_key(x) for x in vals if x]
                if len(set(got)) < len(got):
                    messagebox.showwarning("데모 세기", f"{key} nm에 같은 세기를 두 번 골랐습니다.", parent=top)
                    return
            same = [f"{key} nm {x}" for key, vals in demo.items() for x in vals if x and auto.level_key(x) in
                    {auto.level_key(y) for y in (auto.BASE_A if key == "940" else auto.SINGLE_B)}]
            self.seq_cfg["demo"] = demo
            self._auto_save()
            top.destroy()
            self._auto_rebuild()
            if same:
                messagebox.showinfo("데모 세기", "기준 측정과 같은 세기를 골랐습니다. 그대로 쓸 수는 있습니다.\n\n"
                                    + "\n".join(f"· {x}" for x in same))
        btns = ttk.Frame(top)
        btns.pack(padx=14, pady=12)
        ttk.Button(btns, text="저장", style="Accent.TButton", command=ok).pack(side="left", padx=4)
        ttk.Button(btns, text="취소", command=top.destroy).pack(side="left", padx=4)
        self._center_dialog(top)
        top.grab_set()
        top.wait_window()

    # ---------- 프리셋 관리 ----------
    def _auto_step_from_screen(self):
        """I-T 탭에서 손으로 맞춘 설정(다크 또는 듀얼광)을 단계 하나로 바꾼다. 안 되면 ValueError."""
        mode = getattr(self, "_it_manual_mode", "dual")
        if mode == "light":
            raise ValueError("'광원 켜고 끄기'는 단계로 넣을 수 없습니다. '다크만'이나 '듀얼광'에서 맞춘 뒤 다시 누르세요.")
        interval = float(self.it_interval_var.get())
        if mode == "dark":
            rng = self.it_range_var.get()
            if rng not in RANGE_LABELS.values():
                raise ValueError("다크 측정의 Range I를 고정값으로 고르세요.")
            sec = float(self.it_dark_only_var.get())
            return {"mode": "dark", "title": f"다크만 {sec:g}초", "bias": [float(self.it_bias_var.get())],
                    "dark_s": sec, "interval": interval, "range": rng}
        plan = self._it_dual_plan()
        names = {}
        for mark, field in (("A", "a_label"), ("B", "b_label")):
            names[mark] = [v[field] if v else auto.OFF for _n, v in self._it_chosen(mark)]
            twice = [n for n in names[mark] if names[mark].count(n) > 1]
            if twice:
                raise ValueError(f"광원 {mark}에 같은 이름의 세기 '{twice[0]}'가 여러 개입니다. 이름을 다르게 바꾸세요.")
        a = "·".join(x.replace(" uW", "") for x in names["A"])
        b = "·".join(x.replace(" uW", "") for x in names["B"])
        return {"mode": "dual", "title": f"{plan['wl'][:-2]}({a}) + {plan['b_led']}({b})",
                "bias": list(dict.fromkeys(x["bias"] for x in plan["runs"])), "role": plan["steady_light"],
                "wl": plan["wl"], "od": plan["od"], "a": names["A"], "b_led": plan["b_led"], "b": names["B"],
                "times": plan["times"], "interval": interval, "range": self.it_dual_range_var.get(),
                "ramp": plan["ramp_s"], "repeat": self.it_repeat_var.get()}

    def _auto_step_to_screen(self, step):
        """단계의 설정을 I-T 탭의 손 측정 화면으로 불러온다."""
        self.it_interval_var.set(f"{step['interval']:g}")
        if step["mode"] == "dark":
            self.it_bias_var.set(f"{step['bias'][0]:g}")
            self.it_dark_only_var.set(f"{step['dark_s']:g}")
            self.it_mode_sel.set("dark")
            self.it_range_var.set(step["range"])
            return
        self.it_role_var.set(step["role"])
        self.it_wl_var.set(WL_DISPLAY[step["wl"]])
        self.it_od_var.set(step["od"])
        self.it_b_led_var.set(step["b_led"])
        for mark, field, where in (("A", "a", step["wl"][:-2]), ("B", "b", step["b_led"])):
            want = {auto.level_key(n) for n in auto.expand(step[field], self.seq_cfg["demo"], where)[0]}
            self.it_sel[self._it_sel_key(mark)] = [
                n for n, v in self._it_levels(mark)
                if auto.level_key(v.get("a_label", v.get("b_label", auto.OFF))) in want]
        for k, v in step["times"].items():
            self.it_times[k].set(f"{v:g}")
        self.led_ramp_var.set(f"{step['ramp']:g}")
        self.it_repeat_var.set(bool(step.get("repeat")))
        self.it_dual_bias_var.set(", ".join(f"{b:g}" for b in step["bias"]))
        self.it_dual_range_var.set(step["range"])
        self.it_mode_sel.set("dual")
        self._refresh_it_plan()

    def _auto_manage(self):
        cfg = self.seq_cfg
        top = tk.Toplevel(self)
        top.title("측정 프리셋 관리")
        top.transient(self)
        body = ttk.Frame(top)
        body.pack(padx=14, pady=(14, 6), fill="both", expand=True)
        left, right = ttk.Frame(body), ttk.Frame(body)
        left.pack(side="left", fill="y", padx=(0, 14))
        right.pack(side="left", fill="both", expand=True)
        sc = self.theme.get("scale", 1.0)
        ttk.Label(left, text="측정 프리셋", style="Head.TLabel").pack(anchor="w", pady=(0, 3))
        pl = ttk.Treeview(left, columns=("n",), show="", height=11, selectmode="browse")
        pl.column("n", width=int(210 * sc))
        pl.pack(fill="x")
        ttk.Label(right, text="단계", style="Head.TLabel").pack(anchor="w", pady=(0, 3))
        cols = (("k", "#", 30), ("title", "측정", 210), ("bias", "Bias", 54), ("fix", "고정", 44),
                ("a", "A 세기", 150), ("b", "B 세기", 170), ("rep", "한 번 더", 60), ("n", "횟수", 44))
        sl = ttk.Treeview(right, columns=[c[0] for c in cols], show="headings", height=11, selectmode="browse")
        for key, text, w in cols:
            sl.heading(key, text=text)
            sl.column(key, width=int(w * sc), stretch=key in ("title", "a", "b"),
                      anchor="w" if key in ("title", "a", "b") else "center")
        sl.pack(fill="both", expand=True)

        def cur():
            sel = pl.selection()
            return next((p for p in cfg["presets"] if sel and p["id"] == sel[0]), None)

        def show(names):
            return ", ".join({auto.OFF: "끔", auto.DEMO: "데모 3개"}.get(n, n) for n in names)

        def draw(pid=None, row=None):
            pid = pid or (pl.selection() or [None])[0]
            pl.delete(*pl.get_children())
            for p in cfg["presets"]:
                pl.insert("", "end", iid=p["id"], values=(p["name"],))
            if pid not in [p["id"] for p in cfg["presets"]]:
                pid = cfg["presets"][0]["id"] if cfg["presets"] else None
            if pid:
                pl.selection_set(pid)
            draw_steps(row)

        def draw_steps(row=None):
            sl.delete(*sl.get_children())
            p = cur()
            for i, x in enumerate(p["steps"] if p else []):
                dual = x["mode"] == "dual"
                sl.insert("", "end", iid=str(i), values=(
                    i + 1, x["title"], "/".join(f"{b:+g}" for b in x["bias"]), x["role"] if dual else "–",
                    show(x["a"]) if dual else "–", f"{x['b_led']}: {show(x['b'])}" if dual else "–",
                    "예" if x.get("repeat") else "", auto.step_runs(x, cfg["demo"])))
            if p and row is not None and 0 <= row < len(p["steps"]):
                sl.selection_set(str(row))

        def done(pid=None, row=None):
            cfg["checked"] = [c for c in cfg["checked"] if any(p["id"] == c for p in cfg["presets"])]
            self._auto_save()
            draw(pid, row)

        def ask(title, initial=""):
            top.grab_release()
            name = self._ask_focused(title, "측정 프리셋 이름:", initial=initial)
            top.grab_set()
            if name and any(p["name"] == name for p in cfg["presets"]):
                messagebox.showwarning(title, f"'{name}'은 이미 있는 이름입니다.", parent=top)
                return None
            return name

        def new():
            name = ask("새 프리셋")
            if name:
                p = {"id": auto.new_id(cfg["presets"]), "name": name, "suffix": "", "review": False, "steps": []}
                cfg["presets"].append(p)
                done(p["id"])

        def copy_():
            p = cur()
            name = p and ask("복제", p["name"] + " 사본")
            if name:
                q = auto.duplicate(p, cfg["presets"], name)
                cfg["presets"].insert(cfg["presets"].index(p) + 1, q)
                done(q["id"])

        def rename():
            p = cur()
            name = p and ask("이름 바꾸기", p["name"])
            if name:
                p["name"] = name
                done(p["id"])

        def delete():
            p = cur()
            if p and messagebox.askyesno("삭제", f"'{p['name']}' 프리셋을 삭제할까요?", parent=top):
                cfg["presets"].remove(p)
                done()

        def reset():
            base = {p["id"]: p for p in auto.default_presets()}
            p = cur()
            if p and p["id"] in base:
                if messagebox.askyesno("처음 값으로", f"'{p['name']}'을 처음 값으로 되돌릴까요?", parent=top):
                    cfg["presets"][cfg["presets"].index(p)] = base[p["id"]]
                    done(p["id"])
                return
            have = {q["id"] for q in cfg["presets"]}
            lost = [q for k, q in base.items() if k not in have]
            if lost and messagebox.askyesno("처음 값으로", "지웠던 기본 프리셋을 다시 넣을까요?\n\n"
                                            + "\n".join(q["name"] for q in lost), parent=top):
                cfg["presets"] += lost
                done()
            elif not lost:
                messagebox.showinfo("처음 값으로", "기본 프리셋을 고른 뒤 누르세요.", parent=top)

        def move_p(d):
            p, ps = cur(), cfg["presets"]
            i = ps.index(p) if p else -1
            if p and 0 <= i + d < len(ps):
                ps[i], ps[i + d] = ps[i + d], ps[i]
                done(p["id"])

        def row_():
            sel = sl.selection()
            return int(sel[0]) if sel else None

        def add_step():
            p = cur()
            if not p:
                return
            try:
                step = self._auto_step_from_screen()
            except ValueError as e:
                messagebox.showwarning("단계로 추가", str(e), parent=top)
                return
            i = row_()
            i = len(p["steps"]) if i is None else i + 1
            p["steps"].insert(i, step)
            done(p["id"], i)

        def del_step():
            p, i = cur(), row_()
            if p and i is not None:
                p["steps"].pop(i)
                done(p["id"], min(i, len(p["steps"]) - 1))

        def move_s(d):
            p, i = cur(), row_()
            if p and i is not None and 0 <= i + d < len(p["steps"]):
                p["steps"][i], p["steps"][i + d] = p["steps"][i + d], p["steps"][i]
                done(p["id"], i + d)

        def load_step():
            p, i = cur(), row_()
            if p and i is not None:
                close()
                self._auto_step_to_screen(p["steps"][i])

        def close():
            top.destroy()
            self._auto_rebuild()
        pl.bind("<<TreeviewSelect>>", lambda e: draw_steps())
        for parent, rows in ((left, ((("새로", new), ("복제", copy_), ("이름", rename), ("삭제", delete)),
                                     (("▲", lambda: move_p(-1)), ("▼", lambda: move_p(1)), ("처음 값으로", reset)))),
                             (right, ((("지금 화면 설정을 단계로 추가", add_step), ("화면으로 불러오기", load_step),
                                       ("▲", lambda: move_s(-1)), ("▼", lambda: move_s(1)), ("단계 삭제", del_step)),))):
            for items in rows:
                row = ttk.Frame(parent)
                row.pack(fill="x", pady=(5, 0))
                for k, (text, cmd) in enumerate(items):
                    ttk.Button(row, text=text, style="Small.TButton", width=-1, command=cmd).pack(
                        side="left", padx=(0 if k == 0 else 4, 0))
        ttk.Label(top, style="Muted.TLabel", justify="left", text=(
            "· 단계를 고치려면 '화면으로 불러오기' → I-T 탭에서 조정 → 다시 여기서 '지금 화면 설정을 단계로 추가'를 누른 뒤 옛 단계를 지우세요.\n"
            "· 세기는 이름으로 저장됩니다. '값만 수정'으로 다시 맞추면 자동으로 따라갑니다."
        )).pack(padx=14, anchor="w")
        ttk.Button(top, text="닫기", style="Accent.TButton", command=close).pack(pady=12)
        top.protocol("WM_DELETE_WINDOW", close)
        top.bind("<Escape>", lambda e: close())
        draw((cfg["checked"] or [None])[0])
        self._center_dialog(top)
        top.grab_set()
        top.wait_window()

    def _it_manual_session(self):
        """손으로 잴 때 쓸 세션. 자동 측정이 만든 세션에는 이어 쓰지 않는다."""
        if self.it_session is not None and not getattr(self.it_session, "auto", False):
            return True
        return self.start_it_session()

    def _save_last_used_it(self):
        self.presets_cfg["last_used_it"] = {
            "v": 2,
            "mode": self.it_mode_sel.get(), "bias": self.it_bias_var.get(),
            "interval": self.it_interval_var.get(), "range": self.it_range_var.get(),
            "dark_only_s": self.it_dark_only_var.get(), "dark_s": self.it_dark_s_var.get(),
            "light_s": self.it_light_s_var.get(), "log_scale": self.it_log_scale.get(),
            "live": self.it_live_var.get(),
            "dual": {"role": self.it_role_var.get(), "sel": self.it_sel, "b_led": self.it_b_led_var.get(),
                     "times": {k: v.get() for k, v in self.it_times.items()},
                     "repeat": self.it_repeat_var.get(), "bias": self.it_dual_bias_var.get(),
                     "range": self.it_dual_range_var.get()},
        }
        try:
            save_json(STATION_PRESETS_FILE, self.presets_cfg)
        except OSError:
            pass

    def _it_all_leds_off(self):
        """등록된 모든 채널을 끈다. 하나라도 실패하면 예외를 올려 측정을 막는다."""
        if self.led is None:
            self.log("[LED] BioLED 미연결: 광원이 꺼져 있는지 직접 확인하세요")
            return
        for n in sorted({c["channel"] for c in self.led_settings["channels"].values()}):
            self.led.off(n)
        self._live_is_on = False
        self._live_wl = None
        self.after(0, self._refresh_live_state)
        self.log("[LED] 모든 광원 끔")

    def _measure_it(self, p):
        led_ch = None if p["dark_only"] else self.led_settings["channels"][p["wl"]]["channel"]
        itc = (self.it_cfg or {}).get("it", {})
        self._it_live = None
        try:
            self._it_all_leds_off()
            if led_ch is not None:
                self._a_ctx = (p["wl"], p["od"])
            range_A = p["range_A"]
            if range_A is None:
                range_A = self._it_auto_range(p, led_ch, itc)
            if p["dark_only"]:
                timeline = [(None, "dark", p["dark_s"])]
                label = f"Dark {p['bias']:g}V {p['dark_s']:g}s"
            else:
                timeline = [(None, "dark", p["dark_s"])]
                for q in p["presets"]:
                    timeline.append((q["percent"], f"{q['label']} ({q['percent']}%)", p["light_s"],
                                     None, q["label"]))
                    timeline.append((None, "dark", p["dark_s"]))
                label = f"{PRETTY_LABEL[p['wl']]} {p['od']} {p['bias']:g}V"
            total_s = sum(x[2] for x in timeline)
            self.log(f"[I-T] {label}: 총 {total_s:g}s, Range {format_range_i(range_A)}")
            dt = self._it_real_interval(p, range_A)
            # 구간별 광원 세기: 등록한 프리셋 이름과 %를 함께 남긴다
            marks = [("", 0)] if p["dark_only"] else [("", 0)] + [
                m for q in p["presets"] for m in ((q["label"], q["percent"]), ("", 0))]
            data, events, source = self._it_acquire(p, total_s, p["interval"], range_A,
                                                    timeline, led_ch, p["live"], real_dt=dt)
            if len(data) > 1:
                self._it_dt[self._it_dt_key(p, range_A)] = (
                    (data[-1][0] - data[0][0]) / (len(data) - 1))
                # 여유분으로 잰 점은 버리고 설정한 시간까지만 남긴다
                start = data[0][0]
                data = [d for d in data if d[0] - start <= total_s + dt / 2]
        finally:
            self._it_live = None
            if led_ch is not None:
                try:
                    self.led.off(led_ch)
                except Exception as e:  # noqa: BLE001
                    self.log(f"⚠ 광원 끄기 실패. 광원을 직접 확인하세요: {e}")
            self.after(0, self._redraw_it_plot)
        if not data:
            if self.smu.dry:
                self.log("[I-T] Dry-run: 순서만 확인했으며 저장할 데이터는 없습니다")
                return
            raise RuntimeError("장비에서 받은 전류 데이터가 없습니다. 저장하지 않았습니다.")
        events = [(t, seg, pct, name) for (t, seg), (name, pct) in zip(events, marks)]
        check = self._it_check(data)
        light = {} if p["dark_only"] else {
            "wavelength": PRETTY_LABEL[p["wl"]], "od": p["od"], "presets": p["presets"],
            "ramp_s": p["ramp_s"]}
        rec = p["session"].add_trace(label, range_A, data, events, {
            "bias_V": p["bias"], "requested_s": total_s, "interval_s": p["interval"],
            "time_source": source, "mode": "dark" if p["dark_only"] else "light", **light,
            "started_at": self._it_started, "check": check, **p.get("extra", {})})
        self.log(f"[I-T] 완료: {len(data)}점, {data[-1][0]:.1f}s -> {rec['csv_path']}")
        self.after(0, self._refresh_it_list)

    def _it_check(self, data):
        """Range를 넘었으면 표시할 글자를 준다. 측정은 멈추지 않는다."""
        check = auto.check_trace(data)
        if check:
            self.log(f"    ⚠ 확인 필요: {check}")
        return check

    @staticmethod
    def _it_dt_key(p, range_A):
        return (p["interval"], range_A, p["ms"]["resolution_digits"],
                tuple(sorted(p["ms"]["integration"].items())))

    def _it_real_interval(self, p, range_A):
        """장비가 실제로 한 점을 재는 데 걸리는 시간. 설정 간격보다 느릴 수 있어서
        이 값으로 점 수를 정해야 설정한 시간에 끝난다. 같은 조건은 한 번만 잰다."""
        want = p["interval"]
        dt = self._it_dt.get(self._it_dt_key(p, range_A))
        if dt is None:
            if self.smu.dry or want >= 1.0:
                return want
            self.log("[I-T] 측정 속도 확인 (0 V, 광원 끔)")
            k = min(30, max(5, int(round(2.0 / want))))
            data, _, _ = self._it_acquire({**p, "bias": 0.0}, (k - 1) * want, want, range_A,
                                          [(None, "speed", 0.0)], None, False)
            if len(data) < 2:
                return want
            dt = (data[-1][0] - data[0][0]) / (len(data) - 1)
            self._it_dt[self._it_dt_key(p, range_A)] = dt
        if dt > want * 1.2:
            self.log(f"    ⚠ 설정 간격 {want:g}s는 장비 속도보다 빨라 실제로는 약 {dt:.2f}s 간격으로 "
                     "잽니다. 총 시간은 설정대로 맞춥니다 (더 촘촘히: 설정 탭 적분 시간을 짧게)")
        return max(dt, want)

    def _it_auto_range(self, p, led_ch, itc):
        """본 측정과 같은 조건으로 2초 재서 고정 Range를 정한다. 다크 모드에서는
        광원을 켜지 않고, 광원 모드에서만 가장 강한 세기를 켠다."""
        self.log("[I-T] Range 확인용 2초 측정 (" +
                 ("광원 끔)" if led_ch is None else f"광원 {p['presets'][-1]['percent']}%)"))
        try:
            if led_ch is not None:
                self.led.turn_on(led_ch, p["presets"][-1]["percent"], p["ramp_s"],
                                 self._abort_evt.is_set)
                time.sleep(1.0)
            data, _, _ = self._it_acquire(p, 2.0, 0.2, None, [(None, "range", 2.0)],
                                          None, False, itc.get("compliance_A", 1e-3))
        finally:
            if led_ch is not None:
                self.led.off(led_ch)
        if not data:
            if self.smu.dry:
                return p["ms"]["range_A"]
            raise RuntimeError("Range 확인용 측정에서 데이터를 받지 못했습니다. "
                               "Range I를 직접 골라 다시 시도하세요.")
        peak = max(abs(d[1]) for d in data)
        rng = max(pick_fixed_range(peak, itc.get("range_margin", 3.0)), IT_AUTO_RANGE_MIN_A)
        self.log(f"    최대 |I| = {peak:.3e} A → Range {format_range_i(rng)}")
        return rng

    def _it_acquire(self, p, *args, **kw):
        """측정 한 번. 중단하거나 오류가 나면 소자에 0 V를 건 뒤 예외를 올린다."""
        try:
            return self._it_acquire_raw(p, *args, **kw)
        except Exception:
            self._it_zero_bias(p)
            raise

    def _it_zero_bias(self, p):
        """0 V로 짧게(3점) 재서 4200에 남은 전압 설정을 0 V로 바꾼다. 광원은 이미 꺼져 있다.
        직접 출력 명령(US/DV)은 이 장비에서 써 본 적이 없어, 확인된 측정 명령만 쓴다."""
        smu = self.smu
        if smu is None:
            return
        try:
            smu.wait_idle()
            rng = p.get("range_A") or 1e-5
            ch = {**p["ch"], "func": 3, "const_value": 0.0, "const_compliance": rng}
            chans = [ch if c["ch"] == ch["ch"] else c for c in p["chans"]]
            self._prep_and_apply(chans, p["ms"])
            smu.setup_sources(chans, strict=True)
            smu.setup_measure_it(0.0, 0.1, 3, [ch["iname"]])
            smu.set_range_fixed(ch["ch"], rng, rng)
            smu.trigger()
            if not smu.wait_done(max_wait_s=15, warn_first=False):
                raise RuntimeError("0 V 측정이 끝나지 않음")
            smu._w("BC")
            self.log("[I-T] 멈춘 뒤 바이어스를 0 V로 바꿨습니다")
        except Exception as e:  # noqa: BLE001
            self.log(f"⚠ 바이어스를 0 V로 바꾸지 못했습니다. 4200 화면을 확인하세요: {e}")

    def _it_acquire_raw(self, p, total_s, interval_s, range_A, timeline, led_ch, live,
                    compliance=None, real_dt=None):
        """정전압을 걸고 일정 간격으로 전류를 잰다. (data, events, 시간축 출처)를 돌려준다."""
        smu = self.smu
        # 장비의 측정 횟수 상한은 4096점이다. 넘으면 간격을 넓혀 시간을 지킨다.
        if total_s / interval_s + 1 > IT_MAX_READS:
            interval_s = math.ceil(total_s / (IT_MAX_READS - 1) * 100) / 100
            self.log(f"    측정 점이 {IT_MAX_READS}개를 넘어 간격을 {interval_s:g}s로 넓힙니다")
        n = int(round(total_s / interval_s)) + 1
        if real_dt and real_dt > interval_s * 1.02:
            n = math.ceil(total_s / real_dt * 1.03) + 1    # 3% 여유, 초과분은 저장 전에 버림
        n = min(n, IT_MAX_READS)
        # 컴플라이언스가 고정 Range를 넘으면 RI가 거부되므로 Range 값으로 맞춘다.
        comp = compliance if range_A is None else range_A
        # 스윕(VAR1)으로 정의된 채널을 이 측정에서만 정전압(Constant)으로 바꾼다.
        # 실제 배선에서 CH1은 Common이므로 반드시 스윕 채널을 써야 한다.
        ch = {**p["ch"], "func": 3, "const_value": p["bias"], "const_compliance": comp}
        chans = [ch if c["ch"] == ch["ch"] else c for c in p["chans"]]
        if smu.wait_idle() is False:
            if p.get("auto"):
                raise RuntimeError("4200이 앞 측정을 끝내지 않아 시작하지 않았습니다. 4200 화면을 확인하세요.")
            self.log("⚠ 4200이 아직 앞 측정을 끝내지 않은 것으로 나옵니다. 결과의 Bias를 확인하세요")
        self._prep_and_apply(chans, p["ms"])
        smu.setup_sources(chans, strict=True)
        smu.setup_measure_it(0.0, interval_s, n, [ch["iname"]])
        if range_A is None:
            smu._w_checked(f"RG{ch['ch']},{IT_AUTO_RANGE_MIN_A:g}")
        else:
            smu.set_range_fixed(ch["ch"], range_A, comp)
        if self._abort_evt.is_set():
            raise MeasurementAborted()
        smu.trigger()

        t0 = time.time()
        self._it_started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        segs, dual = [Seg(*x) for x in timeline], bool(p.get("dual"))
        events, states, points, target = [], [], [], 0.0
        shown_dt = max(interval_s, real_dt or 0.0)
        step, nxt, last_poll = max(1, int(round(0.25 / shown_dt))), 1, 0.0
        cur = {"A": None, "B": None}        # 듀얼광: 시작 전에 둘 다 끈 상태다
        row, last_b = None, 0.0
        if live:
            self._it_live, self._it_live_total = points, total_s
        if len(segs) > 1:
            self._it_now = {"t0": t0, "total": total_s, "segs": segs, "states": states, "p": p}
        self._bias_now = p["bias"]

        def check_b():
            """광원 B 전류를 되읽어 기록한다. 설정값과 다르면 이 측정을 버린다."""
            _v, i, trip = self.tl.read()
            if trip or not self.tl.matches(i, cur["B"]):
                raise RuntimeError(f"측정 중 광원 B 전류가 달라졌습니다 (설정 {cur['B'] * 1e3:g} mA, "
                                   f"실제 {abs(i) * 1e3:.3f} mA). 이 측정은 저장하지 않았습니다.")
            row[6] = round(abs(i) * 1e3, 4)

        try:
            for k, seg in enumerate(segs, 1):
                read_b = False
                if not dual:
                    now = round(time.time() - t0, 3)
                    events.append((now, seg.name))      # 켜기 시작한 시각
                    on = None if seg.a is None else (seg.a_label or seg.name)
                    states.append((now, on, None, on and "A"))
                    if led_ch is not None:
                        if seg.a is None:
                            self.led.off(led_ch)
                        else:
                            self.led.turn_on(led_ch, seg.a, p["ramp_s"], self._abort_evt.is_set)
                else:
                    # 달라진 광원만 바꾼다. 점멸광을 끌 때 고정광은 건드리지 않는다.
                    # 둘 다 바뀌면 끄는 쪽부터 하고, 시각을 한 줄씩 따로 남긴다.
                    want = {"A": seg.a, "B": seg.b}
                    changed = sorted((c for c in want if want[c] != cur[c]),
                                     key=lambda c: want[c] is not None)
                    for c in changed or [None]:
                        if c:
                            cur[c] = want[c]
                        now, a, b = round(time.time() - t0, 3), cur["A"], cur["B"]
                        meas = row[6] if row and row[9] and b is not None and c != "B" else ""
                        row = [now, seg.name, 0 if a is None else a, seg.a_label if a is not None else "",
                               p["b_led"] if b is not None else "", round(b * 1e3, 4) if b is not None else "",
                               meas, "", int(a is not None), int(b is not None),
                               p["b_names"].get(b, "")]
                        events.append(row)
                        states.append(event_states({"events": [row], "info": {
                            "steady_light": p["steady_light"]}})[0])
                        if c == "A" and a is None:
                            self.led.off(led_ch)
                        elif c == "A":
                            self.led.turn_on(led_ch, a, p["ramp_s"], self._abort_evt.is_set)
                        elif c == "B" and b is None:
                            self.tl.off()
                        elif c == "B":
                            vi = self.tl.on(p["b_led"], b, p["ramp_s"], self._abort_evt.is_set)
                            if vi:
                                row[6] = round(abs(vi[1]) * 1e3, 4)
                                read_b, last_b = True, time.time()
                        if self._abort_evt.is_set():
                            raise MeasurementAborted()
                target += min(seg.dur, 0.3) if smu.dry else seg.dur
                edge = t0 + target
                while time.time() < edge:
                    if self._abort_evt.is_set():
                        raise MeasurementAborted()
                    now = time.time()
                    if now - last_poll >= 0.5:
                        last_poll = now
                        self.after(0, self._set_busy_ui, True,
                                   f"{self._busy_what}  {now - t0:.0f}/{total_s:.0f}s"
                                   + (f"  [{k}/{len(segs)} {seg.name}]" if len(segs) > 1 else ""))
                        # 광원 전환 시각이 밀리지 않도록 전환 1초 전부터는 조회하지 않는다
                        if cur["B"] is not None and edge - now > 1.0 and now - last_b >= IT_B_READ_S:
                            check_b()
                            read_b, last_b = True, time.time()
                        if live and not smu.dry and edge - time.time() > 1.0:
                            for _ in range(3):
                                if nxt > n:
                                    break
                                q0 = time.time()
                                val = smu.read_point(ch["iname"], nxt)
                                if val is None or time.time() - q0 > 1.0:
                                    self.log("    실시간 표시를 중단합니다 (장비 응답 없음 또는 지연). "
                                             "측정은 계속되며, 끝나면 그래프에 표시됩니다")
                                    live = False
                                    break
                                if val == 0.0:      # 매뉴얼: 0 = 아직 재지 않은 점
                                    break
                                points.append(((nxt - 1) * shown_dt, val))   # 표시용 어림 시각
                                nxt += step
                        self.after(0, self._redraw_it_plot)
                    time.sleep(max(0.0, min(0.05, edge - time.time())))
                # 곧 끌 광원 B를 이 구간에서 한 번도 확인하지 못했으면 끄기 직전에 확인한다
                if cur["B"] is not None and not read_b and (k == len(segs) or segs[k].b is None):
                    check_b()
        except Exception:
            # 중단이든 오류든 광원을 먼저 끄고 장비를 세운다. 실패 안내는 호출한 쪽이 한다.
            for off in ([lambda: self.led.off(led_ch)] if led_ch is not None else []) + (
                    [self.tl.off] if dual and self.tl is not None else []):
                try:
                    off()
                except Exception as e:  # noqa: BLE001
                    self.log(f"⚠ 광원 끄기 실패: {e}")
            try:
                smu.abort()
            except Exception as e:  # noqa: BLE001 — 처음 오류를 가리지 않는다
                self.log(f"⚠ 4200 측정 중단 명령 실패: {e}")
            raise
        finally:
            self._it_now = self._bias_now = None
        if led_ch is not None and not dual:
            self.led.off(led_ch)

        ok = smu.wait_done(
            max_wait_s=max(120, total_s * 4), should_abort=self._abort_evt.is_set, warn_first=False,
            on_tick=lambda el: self.after(
                0, self._set_busy_ui, True,
                f"{self._busy_what}  장비가 남은 점을 재는 중 (+{el:.0f}s)"))
        if not ok:
            if self._abort_evt.is_set():
                raise MeasurementAborted()
            smu.abort()
            raise RuntimeError("장비가 측정 완료 신호를 보내지 않아 중단했습니다.")
        elapsed = time.time() - t0
        cur = smu.fetch_with_status(ch["iname"])
        if not cur:
            return [], events, "none"
        t, source = self._it_time_axis(ch, len(cur), elapsed)
        if len(cur) > n:    # 이전 측정의 점이 앞에 남아 있으면 마지막 n점만 쓴다
            self.log(f"    ⚠ 수신 {len(cur)}점이 설정 {n}점보다 많아 마지막 {n}점만 사용합니다")
            cur = cur[-n:]
            t = [x - t[-n] for x in t[-n:]] if source == "instrument" else \
                [elapsed * k / max(n - 1, 1) for k in range(n)]
        elif len(cur) < n:
            self.log(f"    ⚠ 수신 {len(cur)}점이 설정 {n}점보다 적습니다")
        if len(t) > 1 and range_A is not None:
            real = (t[-1] - t[0]) / (len(t) - 1)
            self.log(f"    실제 측정 간격 평균 {real:.3f}s (설정 {interval_s:g}s)")
        bad = sum(1 for _, s in cur if s and s != "N")
        if bad:
            self.log(f"    ⚠ {bad}/{len(cur)}점의 상태가 정상(N)이 아닙니다. "
                     "전류가 Range 상한에 걸렸을 수 있습니다")
        if all(v == 0.0 for v, _ in cur):
            self.log("    ⚠ 전류가 전부 정확히 0입니다. 배선과 설정 탭 SMU 구성의 채널 배정을 확인하세요")
        return [(t[k], cur[k][0], cur[k][1]) for k in range(len(cur))], events, source

    def _b_name(self, led, amps):
        """이 전류로 등록한 광원 B 프리셋의 이름 (파워미터로 확인해 붙인 세기). 없으면 빈칸."""
        ma = abs(amps) * 1e3
        ps = self.tl_store.data.get("station_presets", {}).get(led, [])
        q = min(ps, key=lambda q: abs(q["mA"] - ma), default=None)
        return q["label"] if q and abs(q["mA"] - ma) <= max(0.02 * ma, 0.05) else ""

    def _measure_it_dual(self, p):
        """고른 조건을 차례로 잰다. 하나가 끝날 때마다 바로 저장한다."""
        led_ch = self.led_settings["channels"][p["wl"]]["channel"] if p["a_used"] else None
        off = ({"ch": led_ch} if p["a_used"] else None, {"led": p["b_led"]} if p["b_used"] else None)
        runs, saved = p["runs"], 0
        self._a_ctx = (p["wl"], p["od"])
        try:
            for k, run in enumerate(runs, 1):
                if self._abort_evt.is_set():    # 중단했거나 광원을 못 끈 경우 다시 켜지 않는다
                    raise MeasurementAborted()
                self._busy_what = p.get("prefix", "듀얼광 I-T") + f" {k}/{len(runs)}회"
                q, line = {**p, "bias": run["bias"]}, run["timeline"]
                total_s = sum(x.dur for x in line)
                self.log(f"[I-T {k}/{len(runs)}] {run['label']}: 총 {total_s:g}s, "
                         f"Range {format_range_i(p['range_A'])}")
                self._it_live = None
                while True:
                    try:
                        self._it_all_leds_off()
                        if self.tl is not None:
                            self.tl.off()
                        dt = self._it_real_interval(q, p["range_A"])
                        data, events, source = self._it_acquire(
                            q, total_s, p["interval"], p["range_A"], line, led_ch, p["live"], real_dt=dt)
                        break
                    except VoltageLimit as e:   # 허용하면 이 조건을 처음부터 다시 잰다
                        volt_err = e
                    finally:
                        self._it_live = None
                        self._lights_off(*off)
                        self.after(0, self._redraw_it_plot)
                    if not self._tl_ask_over_wait(p["b_led"], volt_err):
                        if p["b_led"] in self._tl_over:
                            raise volt_err
                        raise MeasurementAborted()      # 사용자가 켜지 않기로 했다
                    self.log(f"[I-T {k}/{len(runs)}] 이 조건을 처음부터 다시 잽니다")
                if not data:
                    if self.smu.dry:
                        self.log("[I-T] Dry-run: 순서만 확인했으며 저장할 데이터는 없습니다")
                        continue
                    raise RuntimeError("장비에서 받은 전류 데이터가 없습니다. 저장하지 않았습니다.")
                if len(data) > 1:
                    self._it_dt[self._it_dt_key(q, p["range_A"])] = (
                        (data[-1][0] - data[0][0]) / (len(data) - 1))
                    data = [d for d in data if d[0] - data[0][0] <= total_s + dt / 2]
                levels = [x * 1e3 for x in run["b_amps"]]
                check = self._it_check(data)
                rec = p["session"].add_trace(run["label"], p["range_A"], data, events, {
                    "bias_V": run["bias"], "requested_s": total_s, "interval_s": p["interval"],
                    "time_source": source, "mode": "dual", "wavelength": PRETTY_LABEL[p["wl"]],
                    "od": p["od"], "presets": run["presets"], "ramp_s": p["ramp_s"],
                    "steady_light": p["steady_light"], "steady_off": run["steady_off"],
                    "b_led_nm": p["b_led"], "b_set_mA": [round(x, 4) for x in levels] or [0],
                    "b_presets": [p["b_names"].get(x, "") for x in run["b_amps"]], "timing_s": p["times"],
                    "repeat_of_first": run["repeat"], "started_at": self._it_started,
                    "check": check, **p.get("extra", {})})
                saved += 1
                self.log(f"[I-T {k}/{len(runs)}] 완료: {len(data)}점, {data[-1][0]:.1f}s -> {rec['csv_path']}")
                self.after(0, self._refresh_it_list)
        except Exception as e:
            if len(runs) > 1:
                self.log(f"[I-T] 이어서 재기를 멈췄습니다. 끝난 {saved}회는 저장되어 있습니다")
            if not isinstance(e, MeasurementAborted) and not p.get("auto"):
                self.after(0, lambda m=str(e): messagebox.showerror("듀얼광 I-T", m))
            raise

    def _it_time_axis(self, ch, n, elapsed):
        """장비 시간 기록을 읽는다. 이름 형식이 실기 미확인이라 두 형식을 차례로
        시도하고, 둘 다 안 되면 실제 소요 시간을 점 수로 나눈 추정값을 쓴다."""
        for name in (f"{ch['iname']}T", f"CH{ch['ch']}T"):
            t = self.smu.fetch(name)
            if (len(t) == n and n > 1 and all(b >= a for a, b in zip(t, t[1:]))
                    and 0.3 * elapsed - 1 <= t[-1] - t[0] <= 1.2 * elapsed + 1
                    and t[-1] > t[0]):
                return t, "instrument"
        self.log("    ⚠ 장비의 시간 기록을 읽지 못해, 시간축은 총 소요 시간을 "
                 "균등하게 나눈 추정값입니다")
        return [elapsed * k / max(n - 1, 1) for k in range(n)], "estimated"

    def on_close(self):
        """창 X 버튼을 눌렀을 때. 장비가 물려 있으면 바로 닫지 않고 확인한다.

        측정 중이거나 광원이 켜진 채로 창만 닫으면 LED가 계속 켜져 있거나
        장비가 어중간한 상태로 남을 수 있어서, 한 번 물어보고 정리 후 닫는다."""
        self._save_last_used()
        pending = []
        if self.busy:
            pending.append("• 측정이 아직 진행 중입니다")
        if self._live_is_on:
            pending.append("• BioLED 광원이 켜져 있습니다")
        if self.tl is not None and self.tl.active:
            pending.append("• 광원 B가 켜져 있습니다 (Keithley 2400)")
        if self.smu is not None:
            pending.append("• Keithley 4200이 연결돼 있습니다")
        if self.led is not None:
            pending.append("• BioLED가 연결돼 있습니다")

        if pending:
            msg = ("아래 항목이 정리되지 않았습니다.\n\n"
                   + "\n".join(pending)
                   + "\n\n그래도 종료할까요?\n"
                     "(종료하면 광원을 끄고 장비 연결을 자동으로 해제합니다)")
            if self.busy:
                msg += "\n\n⚠ 측정 중 종료하면 진행 중인 측정 결과를 잃을 수 있습니다."
            if not messagebox.askyesno("종료 확인", msg, icon="warning", default="no"):
                return
        self.destroy()

    def destroy(self):
        self._abort_evt.set()       # 측정 스레드가 광원을 다시 켜지 않게 한다
        try:
            if getattr(self, "_drain_after_id", None):
                self.after_cancel(self._drain_after_id)
            # 광원부터 끄고(소자 보호) 그다음 연결 해제
            try:
                if self._live_is_on:
                    self.live_off()
            except Exception:  # noqa: BLE001
                pass
            self.disconnect_all()
        finally:
            super().destroy()


def main():
    # ⚠ 반드시 Tk() 생성 전에. DPI 인식을 안 하면 Windows가 창을 비트맵으로
    # 확대해 글자가 뭉개진다(해상도가 낮아 보이는 원인).
    try:
        import ui_theme
        ui_theme.enable_hidpi()
    except Exception:  # noqa: BLE001
        pass
    if "--check-bitness" in sys.argv:
        bits = 8 * ctypes.sizeof(ctypes.c_void_p)
        print(f"{bits}-bit")
        return
    App().mainloop()


if __name__ == "__main__":
    main()
