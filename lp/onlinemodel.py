# -*- coding: utf-8 -*-
"""
在线学习模型（上下文线性评分 + 感知机式增量更新）—— 纯 Python，零依赖，KB 级。

为什么不是 GGUF 小语言模型
--------------------------
本程序是 9MB 的静默常驻托盘工具，每 2~5 秒判定一次档位，自身还是个省电软件。
一个 1GB 级 LLM 要额外分发权重 + 引入推理运行时，每次推理都要耗电、常驻内存；
而且它擅长文本语义，并不擅长从「电量 / 负载 / 时段 / 供电」这类数值时序里
学用电习惯。这里用的是公有领域的经典算法，代码随本仓库开源、无第三方权重、
无 license 约束：权重文件几十 KB，启动零开销，一次预测只是几个字典查表。

算法
----
· 上下文 x：6 个离散特征（供电 / 时段 / 负载 / 电量 / 前台类别 / 独显活跃），
  每个 one-hot 成一个字符串 key。**前台用类别而不是 exe 名**：学到的规律能
  泛化到没见过的程序；learner.py 的投票只能记住同一个 exe，这是本模型的增量。
· 每个候选档位 a 维护权重 w_a[f]，score_a = Σ_f w_a[f]。
· 唯一可信的训练信号 = **用户手动改档**。自动判定的档位被长时间接受不算正
  样本：模型建议被采纳 → 又当成"用户满意" → 自证循环，会越学越偏、再也无法
  被纠正。只学"用户在哪里纠正了自动判定"，稀疏但真实。
    teach(): w_chosen[f] += +LR/|x| ; w_rejected[f] += -LR*0.8/|x|
· 预测只在「样本够 + 分差够」时返回建议，否则 None = 完全不干预（冷启动零风险）。
· 安全边界写死在模型里：只输出 office / battery（省电方向），绝不主动升到
  gaming；离电 / 游戏 / 重负载的硬闸门在 manager.detect() 里再挡一道。
· 30 天半衰：加载时按存档年龄衰减权重，陈旧习惯不会永久压着新习惯。
· 权重裁剪 ±WMAX，特征数与历史条数有上限，model.json 永远只有几十 KB。

坏存档一律退化为全新模型，绝不挡启动。异常由调用方写 error.log，绝不弹窗。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from typing import Any, Dict, Optional, Tuple

# 模型只能往省电方向调；升到游戏档交给 learner 的显式投票 + 现有的游戏识别
MODES: Tuple[str, ...] = ("office", "battery")

LR = 1.5                # 一次教导给目标档位加的总分
REJECT_RATIO = 0.8      # 被纠正掉的档位扣多少
WMAX = 4.0              # 单特征权重上限（防漂移）
MIN_TEACH = 2           # 目标档位至少被教导过几次
MIN_TOTAL = 3           # 全局至少几次教导（避免一两次偶然改档就成型）
MIN_MARGIN = 1.0        # 第一名至少领先第二名多少才敢建议
HALF_LIFE_DAYS = 30.0   # 权重半衰期
HISTORY_MAX = 20
FEATURE_MAX = 256       # 特征字典上限，防止异常输入把存档撑大

APP_ROOT = (os.path.dirname(os.path.abspath(sys.executable))
            if getattr(sys, "frozen", False)
            else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MODEL_PATH = os.path.join(APP_ROOT, "model.json")


class Context:
    """一次判定的上下文快照。keys 用于查权重，meta 只用于报告/日志。"""

    __slots__ = ("keys", "meta")

    def __init__(self, keys: Tuple[str, ...], meta: Dict[str, str]):
        self.keys = keys
        self.meta = meta


def _span(hour: int) -> str:
    if hour < 6:
        return "凌晨"
    if hour < 12:
        return "上午"
    if hour < 18:
        return "下午"
    return "晚上"


def _load_bucket(busy) -> str:
    try:
        v = float(busy)
    except (TypeError, ValueError):
        return "unknown"
    if v >= 70:
        return "heavy"
    if v >= 35:
        return "mid"
    if v >= 12:
        return "light"
    return "idle"


def _bat_bucket(pct) -> str:
    try:
        v = float(pct)
    except (TypeError, ValueError):
        return "unknown"
    if v >= 70:
        return "high"
    if v >= 20:
        return "mid"
    return "low"


def make_context(ac: bool, summary: Optional[dict], battery_percent,
                 fg_class: str, gpu_active: bool, now=None) -> Context:
    """把一次判定的现场压成 6 个离散特征。

    fg_class 由调用方给出（game / office / system / unknown）——模型不认识
    进程名，这是它能泛化的关键，也让它不需要读名单配置。
    """
    t = time.localtime(now if now is not None else time.time())
    s = summary or {}
    meta = {
        "ac": "ac" if ac else "dc",
        "tod": _span(t.tm_hour),
        "load": _load_bucket(s.get("busy")),
        "bat": _bat_bucket(battery_percent),
        "fg": fg_class if fg_class in ("game", "office", "system") else "unknown",
        "gfx": "on" if gpu_active else "off",
    }
    keys = tuple(sorted("%s=%s" % (k, v) for k, v in meta.items()))
    return Context(keys, meta)


def _fresh() -> Dict[str, Any]:
    return {"version": 1, "w": {m: {} for m in MODES}, "n": {m: 0 for m in MODES},
            "total": 0, "updated": "", "history": []}


def _clip(v: float) -> float:
    return max(-WMAX, min(WMAX, float(v)))


class OnlineModel:
    """可增量更新、可解释、可随时清空的上下文偏好模型。"""

    def __init__(self, path: str = MODEL_PATH):
        self.path = path
        self._lock = threading.RLock()
        self.data: Dict[str, Any] = _fresh()
        self.load()

    # ------------------------------------------------------------ 读写
    def load(self) -> None:
        d = None
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            return                          # 不存在 / 坏文件 = 全新模型
        if not isinstance(d, dict) or not isinstance(d.get("w"), dict):
            return
        try:
            cleaned: Dict[str, Any] = _fresh()
            for m in MODES:
                raw = d["w"].get(m) or {}
                if not isinstance(raw, dict):
                    continue
                for k, v in list(raw.items())[:FEATURE_MAX]:
                    if isinstance(k, str):
                        try:
                            cleaned["w"][m][k] = _clip(v)
                        except (TypeError, ValueError):
                            pass
                try:
                    cleaned["n"][m] = max(0, int(d.get("n", {}).get(m, 0) or 0))
                except (TypeError, ValueError):
                    pass
            cleaned["total"] = max(0, int(d.get("total", 0) or 0))
            cleaned["updated"] = str(d.get("updated") or "")
            h = d.get("history")
            if isinstance(h, list):
                cleaned["history"] = [x for x in h[-HISTORY_MAX:] if isinstance(x, dict)]
            self._decay(cleaned)
            self.data = cleaned
        except Exception:
            self.data = _fresh()            # 任何字段不对就整体退回出厂

    def _decay(self, d: Dict[str, Any]) -> None:
        """按存档年龄做 30 天半衰。新习惯要能盖过一年前的旧习惯。"""
        try:
            ts = time.mktime(time.strptime(d["updated"], "%Y-%m-%d %H:%M:%S"))
            days = max(0.0, (time.time() - ts) / 86400.0)
        except Exception:
            return
        if days <= 0:
            return
        factor = 0.5 ** (days / HALF_LIFE_DAYS)
        if factor >= 0.999:
            return
        for m in MODES:
            for k in list(d["w"][m]):
                d["w"][m][k] = round(d["w"][m][k] * factor, 6)

    def save(self) -> None:
        d = os.path.dirname(self.path)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".mdl", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(self.data, ensure_ascii=False, indent=2))
            if os.path.exists(self.path):
                try:
                    import shutil
                    shutil.copy2(self.path, self.path + ".bak")
                except Exception:
                    pass
            os.replace(tmp, self.path)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    # ------------------------------------------------------------ 预测
    def scores(self, ctx: Context) -> Dict[str, float]:
        with self._lock:
            return {m: round(sum(self.data["w"][m].get(k, 0.0) for k in ctx.keys), 4)
                    for m in MODES}

    def predict(self, ctx: Context) -> Optional[str]:
        """有把握才说话；没把握返回 None，调用方维持原有判定。"""
        if not isinstance(ctx, Context) or not ctx.keys:
            return None
        with self._lock:
            sc = self.scores(ctx)
            ranked = sorted(sc.items(), key=lambda kv: (-kv[1], kv[0]))
            top, top_v = ranked[0]
            second_v = ranked[1][1] if len(ranked) > 1 else 0.0
            margin = top_v - second_v
            # 泛化护栏：只共享 1 个特征（比如恰好都是「晚上」）就敢改档 = 泛化
            # 过宽。按「这个上下文里有几个特征是真正学过的」缩放分差，
            # 学过的场景照样生效，八竿子打不着的场景自然回落到 0。
            matched = sum(1 for k in ctx.keys
                          if any(abs(self.data["w"][m].get(k, 0.0)) > 0.01
                                 for m in MODES))
            if matched == 0:
                return None
            effective = margin * matched / len(ctx.keys)
            if self.data["total"] < MIN_TOTAL:
                return None
            if int(self.data["n"].get(top, 0)) < MIN_TEACH:
                return None
            if effective < MIN_MARGIN:
                return None
            # 安全兜底：即便存档被改坏，也绝不吐出省电方向以外的档位
            return top if top in MODES else None

    # ------------------------------------------------------------ 训练
    def teach(self, ctx: Context, chosen: str,
              rejected: str = "", note: str = "") -> bool:
        """用户手动改档 —— 模型唯一的学习信号。

        chosen   实际选的档位（只接受 office / battery）
        rejected 被纠正掉的自动判定档位（可不传）
        """
        if not isinstance(ctx, Context) or not ctx.keys:
            return False
        if chosen not in MODES:
            return False                     # 游戏档交给 learner，模型不学
        with self._lock:
            w = self.data["w"]
            delta = LR / len(ctx.keys)
            for k in ctx.keys:
                if len(w[chosen]) >= FEATURE_MAX and k not in w[chosen]:
                    continue
                w[chosen][k] = _clip(w[chosen].get(k, 0.0) + delta)
                if rejected and rejected != chosen and rejected in MODES:
                    w[rejected][k] = _clip(w[rejected].get(k, 0.0)
                                          - delta * REJECT_RATIO)
            self.data["n"][chosen] = int(self.data["n"].get(chosen, 0)) + 1
            self.data["total"] = int(self.data["total"]) + 1
            h = self.data["history"]
            h.append({"t": time.strftime("%m-%d %H:%M:%S"), "ctx": ctx.meta,
                      "chosen": chosen, "rejected": rejected or "", "note": note})
            if len(h) > HISTORY_MAX:
                del h[:len(h) - HISTORY_MAX]
            self.data["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.save()
            return True

    # ------------------------------------------------------------ 报告 / 重置
    def report(self) -> Dict[str, Any]:
        with self._lock:
            feats = []
            for m in MODES:
                for k, v in self.data["w"][m].items():
                    if abs(v) > 0.01:
                        feats.append({"mode": m, "feature": k, "w": round(v, 3)})
            feats.sort(key=lambda x: -abs(x["w"]))
            return {
                "algo": "contextual-linear-online (MIT/public-domain, no weights)",
                "samples": int(self.data["total"]),
                "per_mode": {m: int(self.data["n"].get(m, 0)) for m in MODES},
                "top_features": feats[:6],
                "active": int(self.data["total"]) >= MIN_TOTAL,
                "last": (self.data["history"][-1] if self.data["history"] else None),
                "path": os.path.basename(self.path),
            }

    def reset(self) -> None:
        with self._lock:
            try:
                if os.path.exists(self.path):
                    os.replace(self.path, self.path + ".old")
            except Exception:
                pass
            self.data = _fresh()
            self.save()
