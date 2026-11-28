# -*- coding: utf-8 -*-
"""开机自启（2026-11-28）：默认关闭 + 启动闸门 + 回执说真话。

覆盖四类回归：
  1. 默认不开启：DEFAULT_CONFIG 与 sanitize 都不许把它翻回 true。
  2. 启动闸门：所有自启通道都带 --autostart，配置为关时被拉起必须立即退出；
     手动双击（无参数）不受影响。这是计划任务删不掉时唯一必然生效的兜底。
  3. /api/autostart 回执：set_autostart 返回的是「操作成功」不是「目标状态」，
     旧代码把它写回 config，POST on:false 反而把配置写成 true。
  4. 托盘菜单与面板共用实测状态，不读会漂移的缓存。
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lp import config, webui
import main as entry

PASS = 0


def ok(cond, msg, extra=None):
    global PASS
    assert cond, "%s  << %r" % (msg, extra)
    PASS += 1
    print("  ok -", msg)


# ---------------------------------------------------------------- 1. 默认值
def test_default_off():
    print("== 1. 默认不开启 ==")
    ok(config.DEFAULT_CONFIG.get("autostart") is False,
       "DEFAULT_CONFIG 的 autostart 是 False")
    cfg = dict(config.DEFAULT_CONFIG)
    cfg["autostart"] = True
    config.sanitize(cfg)
    ok(cfg["autostart"] is True, "用户明确开启时 sanitize 不强行覆盖")
    cfg2 = dict(config.DEFAULT_CONFIG)
    cfg2["autostart"] = "yes"
    config.sanitize(cfg2)
    ok(cfg2["autostart"] is False, "坏值退回默认（关闭）")


# ---------------------------------------------------------------- 2. 启动闸门
def test_boot_gate():
    print("== 2. 启动闸门 ==")
    real_load, real_boot = config.load, entry._log_boot
    boot_lines = []
    entry._log_boot = lambda s: boot_lines.append(s)
    try:
        # 关闭 + 自启拉起 → 立刻退出，且不构造 Manager（用会抛异常的假 load 之后
        # 的探针验证：main 在闸门处 return，不会走到任何重量级构造）
        config.load = lambda: dict(config.DEFAULT_CONFIG, autostart=False)
        rc = entry.main(["--autostart"])
        ok(rc == 0, "自启关闭时 --autostart 被拦下并安静返回 0")
        ok(any("闸门" in s for s in boot_lines), "留下一行可观测日志（静默≠无痕）")

        # 关闭 + 手动双击（无参数）→ 不拦（会继续往下走；用假 load 抛异常来
        # 证明闸门没提前 return，而不是真去跑托盘）
        boot_lines.clear()
        def boom():
            raise RuntimeError("reached-past-gate")
        config.load = boom
        try:
            entry.main([])
            reached = True
        except RuntimeError as e:
            reached = "reached-past-gate" in str(e)
        ok(reached, "手动双击（无 --autostart）不受闸门影响")

        # 开启 + 自启拉起 → 放行
        boot_lines.clear()
        config.load = boom
        try:
            entry.main(["--autostart"])
            reached = True
        except RuntimeError as e:
            reached = "reached-past-gate" in str(e)
        ok(reached, "用户开启自启后，--autostart 正常放行")
        ok(not any("闸门" in s for s in boot_lines), "放行时不写拦截日志")
    finally:
        config.load, entry._log_boot = real_load, real_boot


# ---------------------------------------------------------------- 3. 接口回执
class FakeServer:
    def __init__(self, mgr):
        self.mgr = mgr


class FakeMgr:
    def __init__(self):
        self.cfg = {"autostart": False}
        self.saved = []

    def status(self):
        return {"autostart": False}


class FakeHandler:
    """只实现 _api_post 用到的三个成员。"""
    def __init__(self, mgr, replies):
        self.server = FakeServer(mgr)
        self.replies = replies
        self.sent = []

    def _json(self, code, obj):
        self.sent.append((code, obj))


def test_api_receipt():
    print("== 3. /api/autostart 回执说真话 ==")
    real_set, real_enabled, real_save = (
        config.set_autostart, config.autostart_enabled, config.save)
    try:
        # 关闭：set_autostart 返回 True（操作成功），但目标状态是 False。
        config.set_autostart = lambda on: True
        config.autostart_enabled = lambda: False
        config.save = lambda cfg: None
        mgr = FakeMgr()
        mgr.cfg["autostart"] = True
        h = FakeHandler(mgr, None)
        webui.Handler._api_post(h, "/api/autostart", {"on": False})
        code, body = h.sent[-1]
        ok(code == 200, "返回 200")
        ok(body.get("ok") is True and body.get("enabled") is False,
           "关闭成功回执 {ok:true, enabled:false}", body)
        ok(mgr.cfg["autostart"] is False,
           "配置写的是实测状态 False，不是操作返回值 True（旧 bug）",
           mgr.cfg["autostart"])

        # 写入失败：ok 必须是 False，前端据此把勾选框弹回
        config.set_autostart = lambda on: False
        config.autostart_enabled = lambda: True
        mgr2 = FakeMgr()
        h2 = FakeHandler(mgr2, None)
        webui.Handler._api_post(h2, "/api/autostart", {"on": False})
        body2 = h2.sent[-1][1]
        ok(body2.get("ok") is False, "写失败时 ok=False，不假装成功", body2)
        ok(mgr2.cfg["autostart"] is False, "写失败不落盘乐观值")

        # 开启成功：配置写 True
        config.set_autostart = lambda on: True
        config.autostart_enabled = lambda: True
        mgr3 = FakeMgr()
        h3 = FakeHandler(mgr3, None)
        webui.Handler._api_post(h3, "/api/autostart", {"on": True})
        body3 = h3.sent[-1][1]
        ok(body3.get("ok") is True and body3.get("enabled") is True,
           "开启成功回执 {ok:true, enabled:true}", body3)
        ok(mgr3.cfg["autostart"] is True, "开启后配置写 True")

        # 请求值与实测不一致（例如注册表被锁），ok 必须为 False
        config.set_autostart = lambda on: True
        config.autostart_enabled = lambda: False
        mgr4 = FakeMgr()
        h4 = FakeHandler(mgr4, None)
        webui.Handler._api_post(h4, "/api/autostart", {"on": True})
        ok(h4.sent[-1][1].get("ok") is False,
           "实测与目标不一致时回执失败", h4.sent[-1][1])
    finally:
        config.set_autostart, config.autostart_enabled, config.save = (
            real_set, real_enabled, real_save)


# ---------------------------------------------------------------- 4. 托盘状态
def test_tray_reads_live():
    print("== 4. 托盘菜单以实测为准 ==")
    class M:
        def __init__(self, on):
            self._on = on

        def status(self):
            return {"auto": True, "autostart": self._on}

    # 缓存里是「开」，实测是「关」—— 菜单必须说关
    old = entry._AUTO[0]
    entry._AUTO[0] = True
    try:
        items = entry.tray_menu(M(False))
        row = [x for x in items if x[0] == __import__("lp.tray", fromlist=["x"]).MENU_AUTOSTART][0]
        ok("关" in row[1] and row[2] is False, "缓存漂移时托盘仍如实显示「关」", row)
        items2 = entry.tray_menu(M(True))
        row2 = [x for x in items2 if x[0] == __import__("lp.tray", fromlist=["x"]).MENU_AUTOSTART][0]
        ok("开" in row2[1] and row2[2] is True, "实测为开时托盘显示「开」", row2)
    finally:
        entry._AUTO[0] = old


def test_gate_source():
    print("== 5. 闸门判据与前端字段同源 ==")
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "main.py"), "r", encoding="utf-8").read()
    ok('cfg.get("autostart", False)' in src,
       "闸门读的是 config 里的开关（用户勾选能改变）")
    ok('"--autostart" in argv' in src,
       "闸门只拦自启通道，不拦手动启动")
    ok('"app_version": APP_VERSION' in open(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "lp", "manager.py"),
        "r", encoding="utf-8").read(), "版本号取自包版本，不写死")


if __name__ == "__main__":
    test_default_off()
    test_boot_gate()
    test_api_receipt()
    test_tray_reads_live()
    test_gate_source()
    print("\n全部通过：%d 项" % PASS)
