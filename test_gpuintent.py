# -*- coding: utf-8 -*-
"""GPU 显式意图 + G-Helper 共存仲裁测试（2026-11-28）。"""
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
time.sleep = lambda s: None                 # 回读校验不打真瞌睡

from lp.gpueco import GpuEco
from lp.gpuintent import GpuIntent, ghelper_running
from lp.manager import Manager

PASS = 0


def ok(cond, msg):
    global PASS
    assert cond, msg
    PASS += 1
    print("  ok -", msg)


class FakeAtk:
    def __init__(self):
        self.ok = True
        self.eco = 0
        self.writes = 0

    def _call(self, method, args, out_size=16):
        import struct
        dev, val = struct.unpack("<II", args)
        if method == 0x53545344:
            return struct.pack("<I", 0x00010000 | (self.eco & 0xFFFF)) + b"\x00" * 12
        if method == 0x53564544:
            self.writes += 1
            if self.eco != val:
                self.eco = val
                return struct.pack("<i", 1)
            return struct.pack("<i", 0)
        return None


class FakePick:
    def __init__(self):
        self.enabled = True
        self.data = {"orig": {}, "apps": {}}
        self.calls = []

    def set_user(self, name, mode):
        self.calls.append(("user", name, mode))

    def reg_set(self, path, val):
        self.calls.append(("reg", path, val))

    def reg_restore(self, path):
        self.calls.append(("restore", path))


def new_intent(tmp, content=None):
    p = os.path.join(tmp, "gpu_intent.json")
    if content is not None:
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
    return GpuIntent(p)


def test_intent_store():
    print("== 意图落盘 ==")
    with tempfile.TemporaryDirectory() as tmp:
        a = new_intent(tmp)
        ok(a.get() == "", "新存档 = 交回系统")
        a.set("dgpu", note="用独显")
        ok(new_intent(tmp).get() == "dgpu", "意图跨实例保留（重启不丢）")
        a.clear()
        ok(new_intent(tmp).get() == "", "交回系统清空意图")
        b = new_intent(tmp, "{bad json")
        ok(b.get() == "", "坏存档退化为交回系统，不挡启动")
        c = new_intent(tmp, json.dumps({"want": "gaming"}))
        ok(c.get() == "", "越界值不生效")


def test_ghelper_detect():
    print("== 共存探测 ==")
    ok(ghelper_running({"ghelper.exe": 1}), "识别 ghelper.exe")
    ok(ghelper_running({"GHelper.EXE": 1}), "大小写不敏感")
    ok(ghelper_running({"ghelperdcs.exe": 1}), "识别本机派生的 GHelperDCS")
    ok(ghelper_running({"GHELPERDCS.EXE": 1}), "GHelperDCS 大小写不敏感")
    ok(not ghelper_running({"explorer.exe": 1}), "普通进程不误报")
    ok(not ghelper_running(None), "探测失败不误报")


def test_suspended_no_write():
    print("== G-Helper 在跑：本软件一个字节都不写 ==")
    f = FakeAtk()
    g = GpuEco(atk=f)
    g.enabled = True
    g.eco_value = 1
    f.eco = 1
    g.suspended = True
    n = f.writes
    g.tick(True, "office", force_off=True)
    ok(f.writes == n and f.eco == 1, "tick 被挂起：不写、不还原")
    g.ensure_on_nowait()
    ok(f.writes == n, "睡眠兜底也被挂起")
    g._applied = 1
    ok(g.restore() is False and f.writes == n, "退出还原也被挂起（不抢 G-Helper）")
    ok(g.report()["suspended"] is True, "报告如实标出已让出写权限")


def fake_manager(tmp, eco=1):
    f = FakeAtk()
    f.eco = eco
    m = object.__new__(Manager)
    m.gpu_eco = GpuEco(atk=f)
    m.gpu_eco.enabled = True
    m.gpu_intent = new_intent(tmp)
    m.gpupick = FakePick()
    m.cfg = {}
    m.current = "office"
    m._ghelper = False
    m._err = lambda label, e: None
    m._ghelper_check = lambda: m._ghelper
    m._igpu_available = lambda: True
    m._dgpu_busy = lambda: False
    m.pd_tier_policy = lambda: {"force_igpu": True}
    m._last_fg = {"process": "game.exe", "path": "C:\\game.exe", "pid": 1, "stale": False}
    m._gp_target = lambda: dict(m._last_fg)
    m.gpupick_report = lambda: {"enabled": True}
    m.last_summary = {}
    return m


def test_weak_intent_override():
    print("== weak 档被显式意图压过 ==")
    with tempfile.TemporaryDirectory() as tmp:
        m = fake_manager(tmp, eco=1)
        m._gpu_eco_tick({"ac": True})
        ok(m.gpu_eco.atk.eco == 1, "默认：weak 档断电")

        m = fake_manager(tmp, eco=1)
        m.gpu_intent.set("dgpu")
        m._gpu_eco_tick({"ac": True})
        ok(m.gpu_eco.atk.eco == 0, "指定独显：weak 档不再断电，硬件点亮")

        m = fake_manager(tmp, eco=0)
        m.gpu_intent.set("igpu")
        m._gpu_eco_tick({"ac": True})
        ok(m.gpu_eco.atk.eco == 1, "指定核显：插电也断电")

        m = fake_manager(tmp, eco=0)
        m._dgpu_busy = lambda: True
        m.gpu_intent.set("igpu")
        m._gpu_eco_tick({"ac": True})
        ok(m.gpu_eco.atk.eco == 0, "独显在渲染时不掐（忙闸仍生效）")

        m = fake_manager(tmp, eco=1)
        m._ghelper = True
        m.gpu_intent.set("dgpu")
        n = m.gpu_eco.atk.writes
        m._gpu_eco_tick({"ac": True})
        ok(m.gpu_eco.atk.writes == n, "G-Helper 在跑：weak override 也不写硬件")


def test_button_restores_now():
    print("== 「用独显」按钮立即恢复硬件 ==")
    with tempfile.TemporaryDirectory() as tmp:
        m = fake_manager(tmp, eco=1)
        r = m.gpupick_set("", "dgpu")
        ok(m.gpu_eco.atk.eco == 0, "点按钮后独显立刻恢复（不是等下次启动）")
        ok(m.gpu_intent.get() == "dgpu", "意图已落盘，下一拍不会再断电")
        ok("回读确认" in m.gpu_intent.report()["restore"], "回执说真话：回读确认")
        ok(("reg", "C:\\game.exe", 2) in m.gpupick.calls, "注册表偏好仍然写")

        m = fake_manager(tmp, eco=1)
        m._ghelper = True
        m.gpupick_set("", "dgpu")
        ok(m.gpu_eco.atk.eco == 1, "G-Helper 在跑时本软件不碰硬件")
        ok("G-Helper" in m.gpu_intent.report()["note"], "回执说明谁在管 GPU")

        m = fake_manager(tmp, eco=1)
        m.gpupick_set("", "")
        ok(m.gpu_intent.get() == "", "交回系统清空意图")


if __name__ == "__main__":
    test_intent_store()
    test_ghelper_detect()
    test_suspended_no_write()
    test_weak_intent_override()
    test_button_restores_now()
    print("\n全部通过：%d 项" % PASS)
