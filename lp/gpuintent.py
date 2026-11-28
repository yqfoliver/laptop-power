# -*- coding: utf-8 -*-
"""GPU 用户意图 + G-Helper 共存仲裁（2026-11-28）

为什么需要这一层
----------------
本软件的「用独显」按钮原本只写 Windows 图形首选项注册表（下次启动才生效），
而 weak 供电档会通过 ATKACPI 把独显在 ACPI 层断电。结果就是：注册表写对了，
硬件却没电，用户看到的就是「点了独显，GPU 没起来」。

这里补两件事：

1. **显式意图**：用户点了「用独显」/「用核显」/「交回系统」，落盘记住。
   判定层据此压过 weak 档的 force_igpu（只想用独显时不再断电），
   直到用户主动交回系统。重启不丢，但「交回系统」会清空。
2. **共存仲裁**：G-Helper 和本软件写的是同一个 ATKACPI 通道
   （GPUEcoROG 0x00090020）。两边同时写必然互相覆盖。检测到 G-Helper
   在跑时，本软件**让出写权限**（只读状态用于显示），GPU 模式完全由
   G-Helper 管；本软件继续负责 PD 供电学习、档位和电池养护。

只在本机落一个小 JSON，不引入任何新配置旋钮，也不下载任何东西。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from typing import Dict, Optional

APP_ROOT = (os.path.dirname(os.path.abspath(sys.executable))
            if getattr(sys, "frozen", False)
            else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
INTENT_PATH = os.path.join(APP_ROOT, "gpu_intent.json")

# 本机派生的 GHelperDCS（离电省电版）用的是同一个 ATKACPI 寄存器，
# 进程名不同但同样必须让出 GPU Eco 写权限 —— 漏了它两个程序会抢同一条通道。
GH_PROCS = ("ghelper.exe", "g-helper.exe", "ghelperdcs.exe")
_VALID = ("", "igpu", "dgpu")


def ghelper_running(procs) -> bool:
    """进程名集合里是否有 G-Helper。传 hw.list_processes() 的结果。"""
    if not isinstance(procs, dict):
        return False
    return any(str(k).lower() in GH_PROCS for k in procs)


class GpuIntent:
    """持久化的 GPU 意图。坏文件一律退化成「交回系统」，绝不挡启动。"""

    def __init__(self, path: str = INTENT_PATH) -> None:
        self.path = path
        self._lock = threading.RLock()
        self.data: Dict[str, object] = self._fresh()
        self.load()

    @staticmethod
    def _fresh() -> Dict[str, object]:
        return {"want": "", "ts": 0.0, "note": "", "restore": ""}

    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                return
            want = d.get("want", "")
            fresh = self._fresh()
            fresh["want"] = want if want in _VALID else ""
            try:
                fresh["ts"] = float(d.get("ts") or 0)
            except (TypeError, ValueError):
                pass
            fresh["note"] = str(d.get("note") or "")
            fresh["restore"] = str(d.get("restore") or "")
            self.data = fresh
        except Exception:
            return

    def save(self) -> None:
        """原子写 + 备份；写失败只留在内存，绝不弹窗。"""
        d = os.path.dirname(self.path)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".gpi", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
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

    def get(self) -> str:
        with self._lock:
            v = self.data.get("want", "")
            return v if v in _VALID else ""

    def set(self, want: str, note: str = "", restore: str = "") -> None:
        with self._lock:
            self.data = {"want": want if want in _VALID else "",
                         "ts": __import__("time").time(),
                         "note": str(note or ""),
                         "restore": str(restore or "")}
            self.save()

    def set_restore(self, restore: str) -> None:
        """只回写最近一次硬件恢复的回执，不动意图本身。"""
        with self._lock:
            self.data["restore"] = str(restore or "")
            self.save()

    def clear(self) -> None:
        self.set("")

    def report(self) -> dict:
        with self._lock:
            return {"want": self.get(),
                    "note": str(self.data.get("note") or ""),
                    "restore": str(self.data.get("restore") or "")}
