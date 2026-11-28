# -*- coding: utf-8 -*-
"""打包 笔记本电源自适应.exe（PyInstaller onefile + noconsole）
产物：dist/笔记本电源自适应.exe（自带 web 面板资源与浣熊图标）
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)

PY = sys.executable
cmd = [
    PY, "-m", "PyInstaller",
    "--onefile", "--noconsole",
    "--name", "笔记本电源自适应",
    "--icon", "lp/raccoon.ico",
    "--add-data", "web;web",
    "--add-data", os.path.join("lp", "raccoon.ico") + ";lp",
    "--add-binary", os.path.join("lp", "WebView2Loader.dll") + ";lp",
    # 面板路由里的模块是函数内动态 import，静态分析不一定抓得到，显式声明
    "--hidden-import", "lp.autostart_task",   # 自启加固（main.py 里函数内 import）
    "--hidden-import", "lp.hwprofile",
    # pdtier 在 pdbudget/alloc 里是函数内动态 import，静态分析扫不到；
    # 漏了它不会报错，只会让档位策略静默退化成兜底值 —— 必须显式带上。
    "--hidden-import", "lp.pdtier",
    "--hidden-import", "lp.errlog",      # 错误日志（函数内动态 import，漏了=日志永远为空）        # 硬件自适应（manager 里函数内 import）
    "--hidden-import", "lp.gpupick",          # 核显优先调度（同上）
    "--hidden-import", "lp.logtrim",     # 日志概率自清理（main/native_panel 函数内动态 import）
    # 离电规律判定（batterycare 里静态 import；显式声明只为防静态分析漏掉，
    # 漏了的表现是「出门前充满」永远不触发，且不报错）
    "--hidden-import", "lp.departure",
    # 上下文在线学习模型（零依赖纯 Python；漏了不报错，只静默退化成不学习）
    "--hidden-import", "lp.onlinemodel",
    # GPU 显式意图 + G-Helper 共存仲裁（漏了不报错，只静默退化成抢硬件）
    "--hidden-import", "lp.gpuintent",
    "--clean", "-y",
    "main.py",
]
print(" ".join(cmd))
r = subprocess.call(cmd)
print("PyInstaller exit =", r)
sys.exit(r)
