# -*- coding: utf-8 -*-
"""上下文在线学习模型回归测试。

重点不是「算得对」，而是三条安全性质：
  1. 冷启动 / 样本不足时绝不干预（None = 完全沿用旧判定）
  2. 绝不主动升到耗电档（模型层 + 判定层各挡一道）
  3. 预测本身不改权重（模型建议被采纳不算用户满意，杜绝自证循环）
外加：可泛化、可解释、坏存档不挡启动、陈旧习惯会衰减、清空学习数据时连模型一起清。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lp import onlinemodel as om          # noqa: E402
from lp import manager as _mgr             # noqa: E402

N = 0
F = 0


def ok(cond, name, extra=""):
    global N, F
    N += 1
    if not cond:
        F += 1
        print("  FAIL %s %s" % (name, extra))
    else:
        print("  ok   %s" % name)


TMP = tempfile.mkdtemp(prefix="lp_model_test_")


def newpath(tag):
    return os.path.join(TMP, "model_%s.json" % tag)


def ctx(tag="base", **kw):
    v = dict(ac=True, summary={"busy": 10, "gpu": None}, battery_percent=80,
             fg_class="unknown", gpu_active=False,
             now=time.mktime((2026, 11, 25, 21, 30, 0, 0, 0, -1)))
    v.update(kw)
    return om.make_context(**v)


print("== 1. 上下文：6 个离散特征，前台按类别而不是 exe 名 ==")
c = ctx()
ok(len(c.keys) == 6, "固定 6 个特征", str(c.keys))
ok("ac=ac" in c.keys and "tod=晚上" in c.keys, "供电 / 时段分桶正确", str(c.keys))
ok("load=idle" in c.keys and "bat=high" in c.keys, "负载 / 电量分桶正确")
ok("fg=unknown" in c.keys and "gfx=off" in c.keys, "前台类别 / 独显活跃分桶正确")
c2 = om.make_context(True, {"busy": 82}, 12, None, True,
                     now=time.mktime((2026, 11, 25, 3, 10, 0, 0, 0, -1)))
ok("load=heavy" in c2.keys and "bat=low" in c2.keys and "tod=凌晨" in c2.keys,
   "极端值分桶正确（重负载 / 低电量 / 凌晨）", str(c2.keys))
ok("gfx=on" in c2.keys and "fg=unknown" in c2.keys, "独显活跃 / 非法类别退成 unknown")
c3 = om.make_context(False, {"busy": None}, None, "office", False, now=0)
ok("load=unknown" in c3.keys and "bat=unknown" in c3.keys,
   "读数缺失时给 unknown 而不是抛异常/瞎猜", str(c3.keys))

print("\n== 2. 冷启动零干预 ==")
m = om.OnlineModel(newpath("a"))
ok(m.predict(c) is None, "全新模型不干预（0 样本）")
ok(m.report()["samples"] == 0 and not m.report()["active"], "报告如实说「还没学会」")
ok(om.OnlineModel(newpath("never_exist")).predict(c) is None, "文件不存在 = 全新模型")

print("\n== 3. 门槛：样本数与分差都要够 ==")
m = om.OnlineModel(newpath("b"))
m.teach(c, "battery", "office")
ok(m.predict(c) is None, "只教 1 次不干预")
m.teach(c, "battery", "office")
ok(m.predict(c) is None, "教 2 次仍不干预（MIN_TOTAL=3）")
m.teach(c, "battery", "office")
ok(m.predict(c) == "battery", "教 3 次后才敢建议")
# 平票：两个档位分数一样时必须闭嘴
m.data["w"]["office"] = dict(m.data["w"]["battery"])
ok(m.predict(c) is None, "分差不足（平票）时不敢建议")

print("\n== 4. 泛化：同类上下文、没见过的程序也生效 ==")
m = om.OnlineModel(newpath("c"))
for _ in range(3):
    m.teach(c, "battery", "office")
c_other = ctx(fg_class="office")       # 换一类前台程序，其余 5 个特征相同
ok(m.predict(c_other) == "battery", "换程序类别仍沿用学到的规律（learner 做不到）")
c_far = ctx(ac=False, fg_class="game", summary={"busy": 95},
            battery_percent=9, gpu_active=True,
            now=time.mktime((2026, 11, 25, 3, 10, 0, 0, 0, -1)))
ok(sum(1 for k in c_far.keys if k not in c.keys) == 6,
   "完全另一个场景：6 个特征全不同", str(c_far.keys))
ok(m.predict(c_far) is None, "不相关的场景不外推（分数回落到 0）")
# 只共享 1 个偶然特征（同为「晚上」）也不许改档 —— 泛化不能宽到这种程度
c_loose = om.make_context(False, {"busy": 95}, 9, "game", True,
                          now=time.mktime((2026, 11, 25, 21, 30, 0, 0, 0, -1)))
shared = [k for k in c_loose.keys if k in c.keys]
ok(len(shared) == 1, "构造：只共享「晚上」这一个特征", str(shared))
ok(m.predict(c_loose) is None, "只共享一个偶然特征时不敢改档（泛化护栏）")

print("\n== 5. 绝不输出耗电档（两层防御）==")
m = om.OnlineModel(newpath("d"))
for _ in range(3):
    m.teach(c, "battery", "office")
ok(m.predict(c) in ("office", "battery"), "模型层只吐省电方向")
# 坏存档：把 gaming 权重塞成天文数字
bad = newpath("badmode")
with open(bad, "w", encoding="utf-8") as f:
    json.dump({"version": 1,
               "w": {"gaming": {"ac=ac": 999.0}, "office": {"ac=ac": 0.0},
                     "battery": {"ac=ac": 0.1}},
               "n": {"gaming": 99, "office": 0, "battery": 9},
               "total": 99, "updated": "", "history": []}, f)
mb = om.OnlineModel(bad)
ok(mb.predict(c) != "gaming" and mb.predict(c) in ("office", "battery", None),
   "存档被改坏也不会吐出 gaming")

# 判定层：模型被换成什么都行，闸门只认两个档位
fake = _mgr.Manager.__new__(_mgr.Manager)
fake.cfg = {"learn_enabled": True}
fake._err = lambda *a: None
fake._model_context = lambda *a, **k: c
fake._model_suggest = ""


class FakeModel:
    def __init__(self, out):
        self.out = out

    def predict(self, c_):
        return self.out


def gate(out, **kw):
    fake.model = FakeModel(out)
    args = dict(on_ac=True, summary={}, st={}, fg={}, is_game=False,
                heavy=False, rule_hit=False, target="office")
    args.update(kw)
    return fake._model_suggest_locked(**args)


ok(gate("battery") == "battery", "正常情况采纳省电建议")
ok(gate("gaming") == "office", "模型想升游戏档 → 判定层拒绝")
ok(gate("balanced") == "office", "模型吐内部档 → 判定层拒绝")
ok(gate(None) == "office", "模型没把握 → 原判定不动")
ok(gate("battery", on_ac=False) == "office", "离电铁律：模型不介入")
ok(gate("battery", is_game=True) == "office", "游戏优先级最高：模型不介入")
ok(gate("battery", heavy=True) == "office", "重负载保护：模型不介入")
ok(gate("battery", rule_hit=True) == "office", "用户显式规则优先于模型")
fake.cfg = {"learn_enabled": False}
ok(gate("battery") == "office", "关掉自学习总开关 → 模型完全静默")

print("\n== 6. 预测不改权重（杜绝自证循环）==")
m = om.OnlineModel(newpath("e"))
for _ in range(3):
    m.teach(c, "battery", "office")
before = json.dumps(m.data, sort_keys=True, ensure_ascii=False)
for _ in range(50):
    m.predict(c)
ok(json.dumps(m.data, sort_keys=True, ensure_ascii=False) == before,
   "预测 50 次权重一字不变")

print("\n== 7. 权重裁剪 / 特征上限 / 非法输入 ==")
m = om.OnlineModel(newpath("f"))
for _ in range(120):
    m.teach(c, "battery", "office")
ok(all(abs(v) <= om.WMAX + 1e-9 for w in m.data["w"].values() for v in w.values()),
   "权重被钳在 ±WMAX（长期教导不漂移）")
ok(m.teach(None, "battery") is False, "空上下文拒绝")
ok(m.teach(c, "gaming") is False, "游戏档不喂模型（交给 learner 投票）")
ok(m.teach(c, "nonsense") is False, "未知档位拒绝")
ok(len(m.data["history"]) <= om.HISTORY_MAX, "历史条数有上限")

print("\n== 8. 坏存档一律退化，绝不挡启动 ==")
for tag, raw in (("g1", "not-json-at-all"),
                 ("g2", '{"w": [1,2,3]}'),
                 ("g3", '{"w": {"office": {"a": "oops"}, "battery": 5}, "total": "x"}')):
    p = newpath(tag)
    with open(p, "w", encoding="utf-8") as f:
        f.write(raw)
    try:
        mm = om.OnlineModel(p)
        got = mm.predict(c)
        ok(got is None, "坏存档 %s 退化为全新模型、不干预" % tag)
    except Exception as e:
        ok(False, "坏存档 %s 不该抛异常" % tag, repr(e))

print("\n== 9. 30 天半衰：旧习惯压不住新习惯 ==")
p = newpath("h")
old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 30 * 86400))
with open(p, "w", encoding="utf-8") as f:
    json.dump({"version": 1,
               "w": {"office": {"ac=ac": 2.0}, "battery": {}},
               "n": {"office": 9, "battery": 0}, "total": 9,
               "updated": old, "history": []}, f)
mh = om.OnlineModel(p)
w = mh.data["w"]["office"].get("ac=ac", 0)
ok(0.8 < w < 1.2, "30 天前的 2.0 衰减到约 1.0", "w=%s" % w)

print("\n== 10. 原子写 / 报告 / reset ==")
m = om.OnlineModel(newpath("i"))
for _ in range(3):
    m.teach(c, "battery", "office")
ok(os.path.exists(m.path), "权重落盘到 model.json")
with open(m.path, encoding="utf-8") as f:
    d = json.load(f)
ok(d.get("total") == 3 and "w" in d, "落盘是合法 JSON 且结构完整")
r = m.report()
ok(r["samples"] == 3 and bool(r["active"]), "报告：样本数 / 已激活")
ok(bool(r["top_features"]) and "feature" in r["top_features"][0],
   "报告：可解释（列出权重最高的特征）")
ok("MIT" in r["algo"] or "public-domain" in r["algo"], "报告写明算法开源、无第三方权重")
ok("history" in d and len(d["history"]) == 3, "历史可追溯")
m.reset()
ok(m.report()["samples"] == 0 and m.predict(c) is None, "reset 后回到全新模型")
ok(os.path.exists(m.path + ".old"), "reset 留了 .old 备份可找回")
with open(m.path, encoding="utf-8") as f:
    ok(json.load(f).get("total") == 0, "reset 后落盘的是空模型（不是残留旧权重）")

print("\n== 11. 接线：手动改档确实是唯一训练信号 ==")
p = newpath("j")
fm = _mgr.Manager.__new__(_mgr.Manager)
fm.cfg = {"learn_enabled": True, "game_list": [], "office_list": [],
          "system_whitelist": [], "manual_override": None, "manual_since": 0}
fm._last_fg = {"process": "some_new_app.exe"}
fm.last_summary = {"busy": 10, "gpu": None}
fm.model = om.OnlineModel(p)
fm.learner = type("L", (), {"vote": staticmethod(lambda *a: None)})()
fm._err = lambda *a: None
fm._ac_confirmed = lambda v: bool(v)
fm.detect = lambda summary=None, fg=None: "office"
fm.apply = lambda *a, **k: None
fm._model_suggest = ""
_orig = (_mgr.hw.foreground, _mgr.hw.power_status, _mgr.config.save)
_mgr.hw.foreground = lambda: {"process": "some_new_app.exe"}
_mgr.hw.power_status = lambda: {"ac": True, "battery_percent": 80}
_mgr.config.save = lambda cfg: None
try:
    fm.set_manual("battery")
    r = fm.model.report()
    ok(r["samples"] == 1, "手动改档 → 模型学到 1 次")
    last = r.get("last") or {}
    ok(last.get("rejected") == "office", "记下被纠正的自动判定档位", str(last))
    ok(last.get("chosen") == "battery", "记下用户实际选的档位")
    fm.set_manual("gaming")
    ok(fm.model.report()["samples"] == 1, "选游戏档不喂模型（不制造伪样本）")
finally:
    (_mgr.hw.foreground, _mgr.hw.power_status, _mgr.config.save) = _orig

print("\n== 12. 接线：清空学习数据必须连模型一起清 ==")
fr = _mgr.Manager.__new__(_mgr.Manager)
fr.learner = type("L", (), {"reset": staticmethod(lambda: None)})()
fr._err = lambda *a: None
fr._learn_cache_at = 0.0
fr.current = "office"
fr.apply = lambda *a, **k: None
fr.detect = lambda: "office"
fr.model = om.OnlineModel(newpath("k"))
for _ in range(3):
    fr.model.teach(c, "battery", "office")
fr.learn_reset()
ok(fr.model.report()["samples"] == 0, "learn_reset 同时清空模型，回执不撒谎")

print("\n%d 项通过，%d 项失败" % (N - F, F))
sys.exit(1 if F else 0)
