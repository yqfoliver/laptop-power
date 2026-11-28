# -*- coding: utf-8 -*-
"""
核心调度：探测场景 -> 套用档位 -> 还原

档位依赖一个「自建电源计划」承载所有写入值，
系统自带的「平衡」计划一个字节都不动，随时可一键回到原厂状态。
"""
from __future__ import annotations

import math
import threading
import time
from typing import Callable, Dict, List, Optional

import os
import sys

from . import algo, config, hw, powercfgctl as pc
from . import powrprof as pp
from . import __version__ as APP_VERSION
from .algo import LoadTracker, SwitchGovernor, build_reason
from .alloc import ACTION_CN, VERDICT_CN, PowerAllocator
from .battery import BatteryMonitor
from .batterycare import BatteryCare
from .brightness import BrightnessCtl
from .clamshell import ClamshellCtl
from .display import DisplayCtl
from .gpuintent import GpuIntent, ghelper_running
from .learner import Learner
from .onlinemodel import OnlineModel, make_context
from .nvmlctl import Nvml, PM_MAXIMUM, PM_MINIMUM
from .pdbudget import PdBudget
from .pdsource import PdSource
from .power import PowerMonitor
from .profiles import KNOBS, PROFILES, norm_list
from .thermal import ThermalPolicy

APP_ROOT = (os.path.dirname(os.path.abspath(sys.executable))
            if getattr(sys, "frozen", False)
            else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def fmt_minutes(m) -> str:
    """把分钟数写成「3 小时 12 分」这种人话"""
    try:
        m = int(m)
    except Exception:
        return "—"
    if m <= 0:
        return "—"
    if m < 60:
        return "%d 分钟" % m
    return "%d 小时 %02d 分" % (m // 60, m % 60)


# 知名系统计划 GUID（Windows 固定值）。友好名读不到时的显示兜底 ——
# 办公（balanced）档的设计就是切回系统平衡计划，面板会经常处在这个
# GUID 上，绝不能把裸 GUID 直接抛给用户。
_WELLKNOWN_SCHEMES = {
    "381b4222-f694-41f0-9685-ff5bb260df2e": "平衡（系统默认）",
    "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c": "高性能（系统自带）",
    "a1841308-3541-4fab-bc81-f71556f20b4a": "节能（系统自带）",
}


def scheme_label(scheme: str, custom_scheme: str = "", custom_name: str = "",
                 friendly=None) -> str:
    """激活计划的显示名：自建计划 → 配置名；其它 → Windows 友好名 →
    知名 GUID 固定名 → 裸 GUID（最后手段）。"""
    if not scheme:
        return ""
    if custom_scheme and scheme == custom_scheme:
        return custom_name or "笔记本自适应电源"
    if friendly:
        try:
            n = friendly(scheme)
        except Exception:
            n = ""
        if n:
            return n
    return _WELLKNOWN_SCHEMES.get(scheme.lower(), scheme)


class Manager:
    def __init__(self, cfg: dict, on_change: Optional[Callable[[dict], None]] = None,
                 on_notify: Optional[Callable[[str, str], None]] = None):
        self.cfg = cfg
        self.on_change = on_change
        self.on_notify = on_notify
        self.current = None          # 首次 apply 前不假设任何档位，避免漏掉初始化
        self.manual = cfg.get("manual_override") or None
        # 手动锁定的起始时刻。**必须跨重启落盘**（manual_since）：否则程序重启
        # 一次就等于把 TTL 续了一次，"临时加速"又会变成永久开启。
        try:
            self._manual_at = float(cfg.get("manual_since") or 0)
        except (TypeError, ValueError):
            self._manual_at = 0.0
        self._manual_dropped = ""
        # 离电前自动充满的状态（面板读它，见 auto_full_tick）
        self._auto_full: dict = {}
        self._auto_full_day = ""
        self._chg_writable: Optional[bool] = None   # 只在首次使用时探测一次
        self._drop_manual_on_boot()
        # 静默底线下的可诊断性：吞咽的异常进 error.log（只写文件，不弹任何东西）
        try:
            from . import errlog
            errlog.set_path(os.path.join(APP_ROOT, "error.log"))
            errlog.set_enabled(bool(cfg.get("error_log", True)))
        except Exception:
            pass
        self._lock = threading.RLock()
        self._plan_cache: Dict[str, pc.PowerPlan] = {}
        self._nv_prev: Optional[int] = None
        self.nvml = Nvml()
        self.last_reason = ""
        self.last_changed: List[str] = []
        self.learner = Learner()
        # 上下文在线学习模型（KB 级、纯 Python、零外部依赖）：learner 只能记住
        # 同一个 exe 的投票，这一路学的是「什么场景下用户会纠正自动判定」，
        # 并泛化到没见过的程序。跟随 learn_enabled 总开关，不新增任何旋钮。
        self.model = OnlineModel(path=os.path.join(APP_ROOT, "model.json"))
        self._model_suggest = ""
        self._applied_at = 0.0
        self._learn_cache: dict = {}
        self._learn_cache_at = 0.0
        self._cand = None
        self._cand_n = 0

        # 算法层：负载追踪（EWMA）+ 切换闸门（滞回/冷却/抢占）
        self.tracker = LoadTracker()
        self.governor = SwitchGovernor()
        self.last_summary: dict = {}
        # 场景「粘性」：刚进过某档的短时间内，不因瞬时波动退回
        self._scene_until = 0.0

        # 功耗层：实时温度/功耗监测（PDH+NVML）+ CPU/GPU 功耗分配器
        self.pmon = PowerMonitor(self.nvml)
        self._wire_temp_backup()
        self.last_power: dict = {}
        self._power_at = 0.0           # last_power 的采样时刻（判断新鲜度用）
        self.alloc = PowerAllocator(cfg, log_path=os.path.join(APP_ROOT, "power_alloc.csv"))
        self._alloc_applied: Optional[int] = None
        # 弱电源（100W PD）零补电保护：插电却在放电 => 逐级压制，电池退出供电
        self.pd = PdBudget(cfg)
        self._pd_at = 0.0
        self._pd_hz = 0                # 本模块降到的刷新率（0=未降）
        self._pd_dim = False            # 本模块是否压着亮度
        # 独显断电只有**事前**一条路：档位 force_igpu（weak 档，见
        # _gpu_eco_tick）。2026-10-24 废除了 PD 阶梯里的 S4 事中断电 ——
        # 用户反馈「独显可用后又断了会影响程序运行」（掐的是正在运行程序
        # 的渲染上下文），运行中功率不足只降刷/压亮度/让 CPU。
        # Windows 节能模式让位（2026-10-17）：离电时若系统已把电源模式滑块
        # 压到「最佳能效」（Energy Saver 自动/手动触发），CPU 限频归 Windows
        # 统一管，工具不再叠加自己的 PROCTHROTTLEMAX —— 两层压制既无增益，
        # 又让「到底是谁在压」不可观测，看门狗还会误判「内核卡死」反复自愈。
        # _ov/_ov_at 是叠加层 GUID 的读取缓存（panel 秒级轮询与轮询共用）。
        self._esaver_on = False
        self._ov: Optional[str] = None
        self._ov_at = 0.0
        # 供电能力辨识（2026-10-10）：供电能力是**当前这个充电器**的属性，
        # 不是机器的属性。换充电器必然经历一次拔电 → 新会话 → 作废旧值重新现测。
        self.pdsrc = None
        try:
            self.pdsrc = PdSource()
        except Exception:
            self.pdsrc = None

        # 离电层：电池遥测（ACPI）+ 屏幕刷新率控制 + 亮度优化
        self.bat = BatteryMonitor()
        self.disp = DisplayCtl()
        self.bright = BrightnessCtl()
        # 硬件自适应档案（2026-10-10）：源码里不带任何一台机器的标定数字，
        # 第一次启动（或档案超过 7 天）在**本机**现测一次 —— 独显有无/功耗上限/
        # 温度线/屏幕刷新率档位/厂商通道，并把结果填进 config 的自动位（None）。
        # 游戏档还会按实测到的独显功耗峰值持续修正「让渡停止点」。
        self.hwprof = None
        try:
            from . import hwprofile
            self.hwprof = hwprofile.ensure(cfg, nvml=self.nvml, display=self.disp)
            if getattr(self.hwprof, "last_filled", None):
                try:
                    config.save(cfg)
                except Exception:
                    pass
            if self.hwprof is not None:
                self.alloc.set_hw_tgp(self.hwprof.gpu_tgp_max())
                # 高端机的功耗真值别被通用钳制当成坏值丢掉
                self.pmon.set_watt_limits(self.hwprof.watt_limits())
        except Exception:
            pass
        # 充放电管理：满充搁置/高温充电/深放统计 + 充电高热时临时降温
        self.care = BatteryCare(cfg, data_path=os.path.join(APP_ROOT, "battery_care.json"),
                                scheme_guid=cfg.get("custom_scheme") or None)
        # 散热/噪音策略：软件杠杆（CPU 上限/温度线）+ 硬件旋钮
        # （SYSCOOLPOL 散热方式 / PERFBOOSTMODE 睿频策略 / PERFEPP 能效偏好，
        #   经 powrprof 直写**自建计划**，系统「平衡」绝不碰）
        # 接管前原值落盘：进程被强杀时内存里的原值会丢，下次启动会把
        # 「我们自己写进去的静音档值」当成用户原值记下来（永久丢设置）
        self.thermal = ThermalPolicy(
            cfg, data_path=os.path.join(APP_ROOT, "thermal_saved.json"))
        self.thermal.scheme = cfg.get("custom_scheme") or None
        self._thermal_at = 0.0
        self._thermal_note = ""
        # 一次性收尾：上一版「软件风扇曲线」会把 cpu_fan 写进手动模式（EC tag=2）。
        # 功能已删，不再有人交回自动 ⇒ 老用户升级后风扇会锁在最后一档转速。
        # 启动时读一次，发现遗留就写 0 释放；只做一次，不进轮询（写完即散）。
        try:
            hw.fan_release_manual()
        except Exception:
            pass
        # 合盖不休眠（对标 GHelper ClamshellModeControl）：外接屏 + 插电时
        # 把自建计划的 LIDACTION 临时改成 0（不动作），条件不满足即还原。
        self.clamshell = ClamshellCtl(cfg, cfg.get("custom_scheme") or None,
                                      data_path=os.path.join(APP_ROOT, "clamshell.json"))
        self._clam_at = 0.0
        # 独显 ACPI 断电（借鉴 GHelper GPU Eco，2026-10-06 本机打通可写）：
        # 离电时把 RTX 4060 在 ACPI 层彻底断电，插电还原；游戏档例外。
        from .gpueco import GpuEco
        self.gpu_eco = GpuEco()
        self.gpu_eco.enabled = bool(cfg.get("gpu_eco_auto", True))
        # 显式 GPU 意图（「用独显」不能被 weak 档下一拍断电）。落盘不丢，
        # 但「交回系统」会清空；G-Helper 在跑时整个 Eco 写权限让出去。
        self.gpu_intent = GpuIntent(path=os.path.join(APP_ROOT, "gpu_intent.json"))
        self._ghelper_active = False
        self._ghelper_at = 0.0
        # 睡眠/唤醒重探：系统挂起前点亮独显、唤醒后强制重探硬件档案，
        # 避免带着 eco=1 进睡眠 → 唤醒后独显不可见被误判纯核显机（见 on_resume）
        self._needs_reprobe = False
        # 电源事件防抖（借鉴 GHelper charger_delay）：AC 插拔接触抖动时，新状态
        # 须连续稳定 ac_settle_s 秒才承认跳变，避免一次抖动触发整条昂贵巡检链
        # （独显 ACPI 断电/上电要 3.6s 重枚举 + 显示模式切换可能黑一下）。
        self._ac_stable = None
        self._ac_candidate = None
        self._ac_changed_at = 0.0
        self._ac_unstable = False
        # 配置值可能来自手改文件（字符串/负数）：__init__ 里抛异常 = 程序
        # 根本起不来，且用户只看得到「双击没反应」。这里既兜异常也夹范围。
        try:
            self._ac_settle_s = float(cfg.get("ac_settle_s", 5.0))
        except (TypeError, ValueError):
            self._ac_settle_s = 5.0
        self._ac_settle_s = min(max(self._ac_settle_s, 0.0), 60.0)
        # GPU 三态：把硬件有没有独显回填给 GpuEco，纯核显机不该出现断电/点亮逻辑
        if self.hwprof is not None:
            try:
                self.gpu_eco.has_dgpu = bool(
                    (getattr(self.hwprof, "profile", None) or {}).get("has_dgpu", True))
            except Exception:
                pass
        # 核显优先调度（2026-10-10 新增）：核显跑得动的程序不唤醒独显。
        # 本机核显档位首次运行自动探测一次并写回 config，之后以配置为准。
        from .gpupick import GpuPick, detect_igpu_tier
        self.gpupick = GpuPick()
        if cfg.get("gpupick_igpu_tier") is None:
            cfg["gpupick_igpu_tier"] = detect_igpu_tier()
            try:
                from . import config as _cfgmod
                _cfgmod.save(cfg)
            except Exception:
                pass
        self.gpupick.reload_cfg(cfg)
        # 常驻进程内存瘦身（对标 GHelper MemoryHelper.SetProcessWorkingSetSize）
        self._trim_at = 0.0
        self._trim_last_mb = 0.0
        self._care_at = 0.0
        self._env = {"items": [], "hints": []}
        self._env_at = 0.0
        self.last_battery: dict = {}
        self.last_display: dict = {}
        self._top_procs: list = []
        self._disp_fail_at = 0.0
        self._bat_n = 0
        # 亮度控制状态：applied=我们最后写入/确认的 DC 亮度；base=调暗前基准；
        # user_cap=用户手动改亮度后本次离电会话尊重其值
        self._br_applied = None
        self._br_base = None
        self._br_dimmed = False
        self._br_user_cap = None
        self._br_was_ac = None
        self._br_n = 0
        self._br_fail_at = 0.0
        # 亮度/还原动作走 SCHEME_CURRENT：必须确认活动计划是自建计划
        self._sch_ok_at = 0.0
        self._sch_ok_val = False
        # 原因文本刷新计时（拔电/插电但档位没变时，原因也要跟着变）
        self._reason_at = 0.0
        # 最近一次「非本程序」的前台窗口（面板当前台时，投票/记忆仍归真正的程序）
        self._last_fg: Optional[dict] = None
        # 名单外窗口化游戏记忆（如《信長之野望》这类窗口模式进程）：
        # 独显高负载 + 未知前台进程时识别，进程退出前一直按游戏档
        self._auto_game: Optional[str] = None
        # —— CPU 限频卡死看门狗（2026-10-06 事故固化）——
        # 症状：内核「已生效」的处理器上限被卡在 30%（600MHz），计划数据库里
        # 读出来却是 100，光切换计划刷不掉；必须「写值 + 重新激活」才恢复。
        # 实测恢复后 8.2M/s -> 68M/s（8 倍）。
        self._stall_n = 0          # 连续「高占用+低性能」采样数
        self._ppm_stage = 0        # 已用到的修复档位（0=无 1=重激活 2=借道刷新）
        self._ppm_last_at = 0.0
        self._ppm_note = ""
        self._ppm_fixes = 0

    def _confirm_needed(self, target: str) -> int:
        """确认次数：学习器给基线，算法层按场景类型加权。
        升档（进游戏/离开省电）要快 —— 玩家不想等；
        降档（回平衡/省电）慢一点 —— 避免切完窗口立刻掉性能。"""
        base = 1
        try:
            base = int(self.learner.confirm_needed(target or "balanced"))
        except Exception:
            base = 1
        if target == "gaming":
            return max(1, base - 1)          # 抢占式，优先保证帧率
        if target in ("battery", "saver", "balanced"):
            return max(2, base + 1)          # 稳一点再降
        return max(1, base)

    # ------------------------------------------------------------ 计划准备
    def ensure_scheme(self) -> str:
        """创建/复用自建电源计划（以当前系统平衡计划为模板）"""
        cfg = self.cfg
        guid = cfg.get("custom_scheme") or ""
        if guid and pc.list_schemes().get(guid):
            return guid

        base = cfg.get("original_scheme") or pc.active_scheme()
        if not base:
            schemes = pc.list_schemes()
            base = next(iter(schemes), "")
        if not base:
            base = "381b4222-f694-41f0-9685-ff5bb260df2e"

        cfg["original_scheme"] = base
        # duplicate_scheme 偶发瞬断（2026-10-17 01:12 实测一条：更新安装期
        # 创建即失败，全天仅一次且随后自愈）。失败呼声前给一次 1.5s 重试，
        # 挡住了这类「这辈子只碰一次」的失败 —— 而失败会让整个档位切换
        # 毛都不剩，安静得只有 error.log 知道。
        new = None
        for attempt in (0, 1):
            new = pc.duplicate_scheme(base)
            if new:
                break
            if attempt == 0:
                time.sleep(1.5)
                self._plan_cache.pop(base, None)
        if not new:
            raise RuntimeError("创建电源计划失败，请确认以管理员身份运行")
        pc.rename_scheme(new, cfg.get("custom_scheme_name", "笔记本自适应电源"))
        cfg["custom_scheme"] = new
        config.save(cfg)
        self._plan_cache.pop(base, None)
        self._plan_cache.pop(new, None)
        return new

    def _plan(self, scheme: str) -> pc.PowerPlan:
        if scheme not in self._plan_cache:
            self._plan_cache[scheme] = pc.load_plan(scheme)
            if len(self._plan_cache) > 4:
                # 先进先出：淘汰最久未重新加载的那个（dict.popitem 是 LIFO，
                # 会把刚放进来的这个弹出去，等于缓存永远失效）
                self._plan_cache.pop(next(iter(self._plan_cache)), None)
        return self._plan_cache[scheme]

    # ------------------------------------------------------------ 场景判定
    def _model_context(self, on_ac: bool, summary: Optional[dict],
                       st: dict, fg: dict):
        """判定现场 → 模型上下文。判定与手动教学共用这一份，防止特征口径漂移。

        前台一律压成**类别**（game/office/system/unknown）而不是 exe 名：
        模型因此能泛化到没见过的程序，这是它相对 learner 投票的增量所在。
        """
        fexe = (fg.get("process") or "").lower()
        games = norm_list(self.cfg.get("game_list"))
        offices = norm_list(self.cfg.get("office_list"))
        system = norm_list(self.cfg.get("system_whitelist") or MANUAL_SYSTEM_WHITELIST)
        cls = ("game" if fexe in games else
               "office" if fexe in offices else
               "system" if fexe in system else "unknown")
        g = (summary or {}).get("gpu")
        try:
            gv = float(g) if g is not None else 0.0
        except (TypeError, ValueError):
            gv = 0.0
        return make_context(ac=on_ac, summary=summary,
                           battery_percent=st.get("battery_percent"),
                           fg_class=cls, gpu_active=gv >= 20.0)

    def _model_suggest_locked(self, on_ac: bool, summary: Optional[dict],
                              st: dict, fg: dict, is_game: bool,
                              heavy: bool, rule_hit: bool, target: str) -> str:
        """返回模型建议（无建议则返回原档位）。硬闸门只在这里过一遍。"""
        self._model_suggest = ""
        if (self.cfg.get("learn_enabled", True) and not rule_hit
                and not is_game and on_ac and not heavy):
            try:
                ctx = self._model_context(on_ac, summary, st, fg)
                sug = self.model.predict(ctx)
                # 纵深防御：模型层已经只输出 office/battery，这里再钉死一次。
                # 存档被改坏 / 模型被换掉都不许把机器推去更耗电的档位。
                if sug in ("office", "battery") and sug in PROFILES and sug != target:
                    self._model_suggest = sug
                    return sug
            except Exception as _e:
                self._err("model.predict", _e)
        return target

    def detect(self, summary: Optional[dict] = None,
               fg: Optional[dict] = None) -> str:
        """返回自动判定出的档位名。

        summary 为 algo.LoadTracker 的负载摘要（可为 None，退化为纯场景判定）。
        fg 为调用方采好的前台窗口信息（不传则现采一次；主循环每轮只采一次，
        避免 5 秒内多次 GetForegroundWindow 结果互相矛盾）。
        判定顺序： 游戏 → 拔电续航 → 办公（2026-10-30 起「平衡/省电」两档
        并入办公/续航，判定不再产出它们；内部还原机制保留 balanced 不动）。
        """
        if fg is None:
            fg = hw.foreground()
        if fg.get("process"):
            self._last_fg = dict(fg)
        st = hw.power_status()
        # 与 battery_tick 用同一个防抖值：接触抖动时不要因为一次原始采样就判成
        # 「离电 → 续航档」，那会把刚稳定下来的档位来回切。
        on_ac = self._ac_confirmed(st.get("ac"))
        procs = hw.list_processes()
        fexe = (fg.get("process") or "").lower()
        fullscreen = bool(fg.get("fullscreen"))

        games = norm_list(self.cfg.get("game_list"))
        offices = norm_list(self.cfg.get("office_list"))
        system = norm_list(self.cfg.get("system_whitelist") or MANUAL_SYSTEM_WHITELIST)

        is_game = False
        if fexe in games:
            is_game = True
        elif fullscreen and fexe and fexe not in offices and fexe not in system:
            # 全屏独占窗口且不是办公/系统程序 -> 视为游戏
            is_game = True
        else:
            # 即使没有前台窗口，游戏进程在跑也算（如后台启动器 / 全屏游戏失去前台）
            for exe in games:
                if exe in procs and exe not in ("steam.exe", "gameoverlayui.exe",
                                                "epicgameslauncher.exe", "battle.net.exe"):
                    is_game = True
                    break

        # 名单外窗口化游戏识别（仅插电）：前台是未知进程 + 独显持续高负载。
        # 典型场景：窗口模式的《信長之野望》既不在游戏名单、又不是全屏，
        # 会被当成「重负载 → 办公档」，功耗分配器（CPU↔GPU 让渡）完全不工作。
        # 浏览器/办公程序在 office/system 名单里不会被误判；4K 视频播放的
        # 独显占用一般 <30%，50% 门槛足够安全。阈值可配 auto_game_gpu_pct。
        gpu_smooth = (summary or {}).get("gpu")
        auto_gpu = float(self.cfg.get("auto_game_gpu_pct", 50))
        if (on_ac and not is_game and fexe and fexe not in offices
                and fexe not in system and gpu_smooth is not None
                and float(gpu_smooth) >= auto_gpu):
            is_game = True
            self._auto_game = fexe
        elif self._auto_game:
            # 记忆中的名单外游戏：进程还在就维持游戏档（Alt-tab 查攻略不退档）
            if self._auto_game in procs and on_ac and (
                    fexe == self._auto_game
                    or (gpu_smooth is not None and float(gpu_smooth) >= 20.0)):
                is_game = True
            else:
                self._auto_game = None

        is_office = bool(fexe and fexe in offices)
        if not is_office and not fexe:
            # 没有前台窗口（在桌面/锁屏）但办公程序在跑 -> 按办公处理
            is_office = bool(offices & set(procs.keys()))

        # 负载信号（算法层）——用于「重负载保护」，解决"前台是浏览器但在导出视频"这类误判
        heavy = bool(summary and summary.get("heavy"))

        pct = st.get("battery_percent")
        # 注：battery_saver_percent（低电量进「省电」档）随档位合并一起退场
        #（2026-10-30）—— 离电一律续航档，省电档只比续航档多压一点参数，
        # 用户分不清也用不上；极限场景由 PD 弱电源封顶兜底。

        if is_game:
            # 游戏档不再分低电量档：离电也走游戏档（写入项本身就有 DC 版参数）
            target = "gaming"
        elif not on_ac:
            # 离电铁律：除游戏外一律续航档（办公/重负载也不例外——
            # 重负载想全速可以插电，或手动锁定档位）
            target = "battery"
        elif heavy:
            # 持续重负载（剪辑/编译/渲染）：插电时不降频、不激进省电
            target = "office"
        elif is_office:
            target = "office"
        else:
            # 2026-10-30：「平衡」并入办公 —— 插电的默认状态就是办公档的
            # 温和参数（proc 5~100%、亮度 75），不再有「系统平衡」这个
            # 独立档；回到系统计划的还原路径（退出/托盘）保留在内部。
            target = "office"

        # 自学习 A：这个程序以前被你安排过别的档位，照你的来（显式投票优先）
        rule_hit = False
        if self.cfg.get("learn_enabled", True) and fexe:
            r = self.learner.rule_for(fexe, on_ac)
            if r and r in PROFILES and r != target:
                # 游戏优先级最高，学习结果不覆盖；
                # 离电时学习结果若是耗电档（office/balanced）也压回续航
                if is_game:
                    pass
                elif not on_ac and r != "gaming":
                    target = "battery"
                else:
                    target = r
                rule_hit = True

        # 自学习 B：上下文在线模型（lp/onlinemodel.py）。
        # 硬闸门：显式规则不覆盖；游戏 / 离电 / 重负载一律不碰。模型本身也只
        # 输出省电方向的档位，最坏情况只是「更省电」，不会把机器推去烧电。
        return self._model_suggest_locked(on_ac, summary, st, fg, is_game,
                                           heavy, rule_hit, target)

    # ------------------------------------------------------------ 档位套用
    def apply(self, name: str, reason: str = "", dry: bool = False,
              fg: Optional[dict] = None) -> dict:
        """套用档位；dry=True 时只做预览，不真正写入。返回预览/结果信息"""
        name = name if name in PROFILES else "balanced"
        with self._lock:
            prof = PROFILES[name]
            st = hw.power_status()
            on_battery = not self._ac_confirmed(st.get("ac"))
            changed: List[str] = []
            result = {"profile": name, "on_battery": on_battery, "changed": [],
                      "nvml": prof.get("nvml")}

            # 先把上一档位「待了多久」交给学习器，用来判断判定是不是太急
            if self.current and self.current != name and self._applied_at:
                self.learner.feed(self.current, time.time() - self._applied_at)
            # 离开游戏档时清掉功耗分配器压下的上限记录。留着它会让
            # _expected_proc_max() 在后续档位继续取 min(…, 60)，看门狗误判为
            # 「本来就该 60%」而不再武装 —— 限频卡死自愈失效。
            if name != "gaming":
                self._alloc_applied = None
            self._applied_at = time.time()

            if name == "balanced":
                base = self.cfg.get("original_scheme") or pc.active_scheme()
                if dry:
                    result["note"] = "预览：切回系统自带计划 %s" % (base[:8] or "?")
                    return result
                # 切走之前先把「临时压过的 CPU 上限 / 亮度」还原 —— 此时活动计划
                # 还是自建计划，还原写入落点正确；否则切到系统计划后再还原，
                # 会把值写进系统「平衡」计划（违反硬性约束）。
                try:
                    self.care.reset()
                except Exception:
                    pass
                # 散热策略接管的硬件旋钮（散热方式/睿频策略/能效偏好）也要还原
                try:
                    self.thermal.hw_restore()
                except Exception:
                    pass
                # 合盖动作同理：切回系统计划后写入不再生效，先把自建计划里的值还原
                try:
                    self.clamshell.reset(reason="已切回系统平衡，还原合盖动作")
                except Exception:
                    pass
                self._br_reset()
                if base and base != self.cfg.get("custom_scheme"):
                    pc.set_active(base)
                else:
                    # original_scheme 配置异常（等于自建计划或已被删除）：
                    # 回退到当前活动计划，绝不把自建计划当"系统计划"
                    base = pc.active_scheme()
                    if base and base != self.cfg.get("custom_scheme"):
                        pc.set_active(base)
                self._restore_nvml()
                self.current = "balanced"
                self.last_reason = reason or "回到系统平衡"
                self.last_changed = []
                self.forget_scheme_ok()       # 现在活动的是系统计划
                self._emit()
                return result

            scheme = self.ensure_scheme()
            result["scheme"] = scheme

            # 1) 写入电源计划（AC / DC 两行都写，来回插拔时取值始终一致）
            for flag in ("dc", "ac"):
                on_bat = (flag == "dc")
                vals = prof.get("dc") if on_bat else prof.get("ac", {})
                for knob, val in vals.items():
                    meta = KNOBS.get(knob)
                    if not meta:
                        continue
                    # 睿频策略与散热策略写的是同一个旋钮（PERFBOOSTMODE）。
                    # 散热 quiet/perf 是用户的显式选择，优先级更高：此时档位不再写
                    # boost，否则两条链路每轮互相覆盖，值永远在抖。
                    if (knob == "boost"
                            and getattr(self.thermal, "mode", "auto") != "auto"):
                        continue
                    # 自愈：反复写不进去的项直接跳过，别每次轮询都白试
                    if self.learner.is_disabled(name, knob):
                        continue
                    # 自学习：你手动定过的值优先
                    if self.cfg.get("learn_enabled", True):
                        val = self.learner.knob_value(name, knob, val)
                    # 散热策略封顶：静音档把非游戏档的 CPU 上限压到策略值
                    val = self.thermal.apply_to_knobs(name, not on_bat, knob, val)
                    # Windows 节能模式让位期间，切档也不写自己的 CPU 上限，
                    # 否则每切一次档就给系统压好的频率再叠一层（两侧同改）
                    if knob == "proc_max" and self._esaver_on:
                        val = 100
                    for key in meta[1]:
                        s = self._plan(scheme).get(key)
                        if s is None:
                            continue
                        if s.current(on_bat) == val:
                            break
                        if s.vmax and val > s.vmax:
                            val = s.vmax
                        if s.vmin and val < s.vmin:
                            val = s.vmin
                        result["changed"].append("%s:%s→%s" % (meta[0], s.current(on_bat), val))
                        if dry:
                            # 预览：只报告，不写、不改缓存（否则预览一次就把
                            # 缓存填成目标值，用户真正套用时全被判为"已设置"而跳过）
                            break
                        if pc.set_value(scheme, s, val, on_bat):
                            changed.append(knob)
                            # 只有真写成功才同步缓存，避免失败项被永久跳过
                            if on_bat:
                                s.dc = val
                            else:
                                s.ac = val
                        else:
                            self.learner.note_fail(name, knob)
                            result.setdefault("failed", []).append(meta[0])
                        break

            if dry:
                result["note"] = "预览：%d 项待写入，随后切到自建计划" % len(result["changed"])
                return result

            # 2) 切到自建计划（亮度 / 显卡切换在这里一起生效）
            pc.set_active(scheme)
            self._sch_ok_at = time.time()     # 刚刚切到自建计划，缓存直接置真
            self._sch_ok_val = True

            # 3) NVIDIA 电源管理模式（**只在插电时碰独显**：离电走 AMD 核显，
            #    读/写 NVML 会把独显驱动唤醒，既违约束又毁续航）
            if prof.get("nvml") is not None and self.nvml.ready and not on_battery:
                prev = self.nvml.mode()
                # 只在首次记录用户原始模式：重复 apply 同一档时读到的已是
                # 我们自己写进去的值，再记就永远还原不回去了
                if prev is not None and self._nv_prev is None:
                    self._nv_prev = prev
                if self.nvml.set_mode(prof["nvml"]):
                    changed.append("nvml")

            if self.cfg.get("learn_enabled", True):
                if fg is None:
                    fg = hw.foreground()
                self.learner.note_switch((fg.get("process") or "").lower(), name,
                                         not on_battery)
            self.cfg["last_profile"] = name
            config.save(self.cfg)
            self.current = name
            self.last_reason = reason or name
            self.last_changed = changed
            # 切档会重写亮度 -> 亮度控制重新基线；充电降温的上限也要还原
            self._br_reset()
            try:
                self.care.reset()
            except Exception:
                pass
            self._emit()
            return result

    def _restore_nvml(self) -> None:
        # 离电时不碰独显（唤醒驱动会毁续航）；留着待下次插电再还原
        try:
            if self._nv_prev is not None and not hw.power_status().get("ac"):
                return
        except Exception:
            pass
        if self._nv_prev is not None and self.nvml.ready:
            ok = False
            try:
                ok = bool(self.nvml.set_mode(self._nv_prev))
            except Exception:
                ok = False
            # 还原失败时**不能**清掉记录：那是用户原本的 NVIDIA 电源管理模式，
            # 抹掉就再也不会还原，机器会被永久留在我们写入的模式上。
            if ok:
                self._nv_prev = None

    def _emit(self) -> None:
        if self.on_change:
            try:
                self.on_change(self.status())
            except Exception:
                pass
        if self.on_notify and self.cfg.get("notify", False):
            try:
                cur = self.current if self.current in PROFILES else "balanced"
                self.on_notify(PROFILES[cur]["label"], self.status()["reason"])
            except Exception:
                pass

    # ------------------------------------------------------------ 手动锁定
    def _drop_manual_on_boot(self) -> None:
        """耗电档的锁定不跨重启（对标荣耀高能模式：重启/休眠即失效）。

        只清「耗电档」——锁在续航档是保守选择，留着不会有代价。被清掉的档位
        记在 _manual_dropped，由 _loop 在首轮 apply 之后如实说一句，别让档位
        悄悄变样（「回执必须说真话」）。
        """
        if self.manual not in self._TTL_MODES:
            return
        self._manual_dropped = self.manual
        self.release_manual()
        self.cfg["auto_mode"] = True

    def set_manual(self, name: Optional[str]) -> None:
        """手动选档 = 给当前前台程序投一票，攒够了就记住"""
        self.manual = name
        self._manual_at = time.time() if name else 0.0
        self.cfg["manual_override"] = name
        self.cfg["manual_since"] = self._manual_at
        config.save(self.cfg)

        reason = "手动指定" if name else "取消锁定"
        learned = ""
        if name and self.cfg.get("learn_enabled", True):
            fg = hw.foreground()
            if not fg.get("process"):
                fg = self._last_fg or fg
            exe = (fg.get("process") or "").lower()
            st = hw.power_status()
            if exe and name in PROFILES:
                got = self.learner.vote(exe, name, bool(st.get("ac")))
                if got:
                    learned = "，已记住 %s" % exe
                    reason = "手动指定%s" % learned
            # 在线模型只学「用户纠正了自动判定」这一件事。base 取自动判定结果
            # （含模型自己上一拍的建议）——用户改掉它，正是最有价值的纠偏信号。
            # 自动档位被长期接受**不**喂给模型：那会形成「模型建议→被采纳→
            # 当成用户满意→更加自信」的自证循环，模型将再也无法被纠正。
            try:
                base = self.detect(summary=self.last_summary or {}, fg=fg)
                ctx = self._model_context(self._ac_confirmed(st.get("ac")),
                                          self.last_summary or {}, st, fg)
                self.model.teach(ctx, name, rejected=base, note="manual")
            except Exception as _e:
                self._err("model.teach", _e)
        self.apply(name or self.detect(), reason=reason)

    def set_auto(self) -> None:
        self.release_manual()
        config.save(self.cfg)
        self.apply(self.detect(), reason="切换到自动")

    def release_manual(self) -> None:
        """清掉手动锁定（含起始时刻），不落盘、不切档。

        所有「回到自动」的入口都走这里：面板、托盘、原生面板、过期。
        散落各处手写 `manual_override = None` 会漏掉 `manual_since`，
        留下一个永远对不上的时间戳 —— 配置项撒谎比没有更糟。
        """
        self.manual = None
        self._manual_at = 0.0
        self.cfg["manual_override"] = None
        self.cfg["manual_since"] = 0

    # --------------------------------------------------- 手动锁定的自动过期
    # 语义（对标荣耀「高能模式」/惠普 OMEN 的性能模式）：手动加速是**临时**的。
    # 这里只对耗电档（gaming/office）设期限：锁在续航档是保守选择，没有代价，
    # 给它加倒计时反而会让用户以为「省电也会自己跑掉」。
    _TTL_MODES = ("gaming", "office")

    def manual_ttl_s(self) -> float:
        """冷却时长（秒）；0 = 不自动解除。配置不可信 ⇒ 夹范围。"""
        try:
            v = float(self.cfg.get("manual_ttl_min", 60))
        except (TypeError, ValueError):
            v = 60.0
        if v != v or v <= 0:                      # NaN / 关闭
            return 0.0
        return min(v, 1440.0) * 60.0

    def manual_left_min(self) -> Optional[int]:
        """手动锁定还剩多少分钟（向上取整）；不适用时 None。"""
        if not self.manual or self.manual not in self._TTL_MODES:
            return None
        ttl = self.manual_ttl_s()
        if ttl <= 0:
            return None
        left = self._manual_at + ttl - time.time()
        if left <= 0:
            return 0
        return int(math.ceil(left / 60.0))

    def _manual_tick(self) -> None:
        """每拍检查手动锁定是否过期。过期就交回自动判定。

        必须放在 `_loop` 的自动分支**之外**：手动档下 `_loop` 整段跳过检测，
        过期逻辑挂在里面等于永远不执行（"写了没接线"的经典形态）。
        """
        if not self.manual or self.manual not in self._TTL_MODES:
            return
        ttl = self.manual_ttl_s()
        if ttl <= 0:
            return
        # 时钟回拨 / 从未记过起始时刻：补记一个，本轮不判过期。
        # （直接当过期处理会让「刚锁上就被解掉」变成偶发现象。）
        if self._manual_at <= 0 or self._manual_at > time.time() + 60:
            self._manual_at = time.time()
            self.cfg["manual_since"] = self._manual_at
            try:
                config.save(self.cfg)
            except Exception:
                pass
            return
        if time.time() - self._manual_at < ttl:
            return
        was = PROFILES.get(self.manual, {}).get("label", self.manual)
        self.release_manual()
        self.cfg["auto_mode"] = True        # 面板的「自动判定」开关要跟着亮回去
        try:
            config.save(self.cfg)
        except Exception:
            pass
        self.governor.reset()               # 交回自动时别带着旧的候选计数
        self.apply(self.detect(),
                   reason="「%s」已锁定 %d 分钟，交回自动判定"
                          % (was, int(ttl // 60)))

    # ------------------------------------------------- 离电前自动充满（B 之后）
    # 学你平时几点拔电（lp/departure.py），到点前 40 分钟把上限提到 100%。
    # 前提是**能写**：常驻进程是普通权限，写华硕的 HKLM 上限会被拒。被拒时
    # 绝不弹 UAC —— 自动行为弹框比不充满更糟（人可能已经走了），只把事实写进
    # 状态，由面板如实显示「需要管理员权限」。
    def _charge_writable(self) -> bool:
        if self._chg_writable is None:
            try:
                self._chg_writable = bool(hw.charge_limit_writable())
            except Exception:
                self._chg_writable = False
        return self._chg_writable

    def _restore_charge_tick(self, care) -> None:
        """上一次「本次充满」用过之后，插回电源就把上限交回养护值。

        为什么必须做：`clear_intent()` 只结束「意图」，**不会把上限改回去**。
        于是出门前放开到 100%、回来插上就一直是 100% —— 养护被自己关掉，
        而面板上 intent 早已结束、看起来一切正常。写不了就等用户点「回养护」，
        这里绝不提权（自动行为弹 UAC 比不改更糟）。
        """
        try:
            if care.intent_active() or not care.restore_due():
                return
            if not self._charge_writable():
                return
            w = care.apply_limit(care.target_limit)
            if w.get("ok"):
                care.clear_restore_due()
        except Exception as _e:
            self._err("auto_full.restore", _e)

    def auto_full_tick(self, on_ac: bool) -> None:
        care = getattr(self, "care", None)
        if care is None or not getattr(care, "enabled", True):
            self._auto_full = {}
            return
        if not on_ac or not self.cfg.get("auto_full_enabled", True):
            self._auto_full = {}
            return
        # 先收尾上一次「本次充满」：出门时放开到 100%，插回来就得交回养护值，
        # 否则 100% 会一直留着 —— 等于养护被自己关掉，而且没有任何提示。
        self._restore_charge_tick(care)
        pred = care.next_departure()
        if not pred:
            self._auto_full = {}
            return
        st = {"hhmm": pred.get("hhmm"), "n": pred.get("n"),
              "in_min": pred.get("in_min")}
        # 已经因为「要出门」放开了：如实显示，不要重复下单
        if care.intent_active():
            self._auto_full = dict(st, state="active")
            return
        if not pred.get("due"):
            self._auto_full = dict(st, state="watching")
            return
        today = time.strftime("%Y-%m-%d")
        if self._auto_full_day == today:
            self._auto_full = dict(st, state="done_today")
            return
        pct = (self.last_battery or {}).get("percent")
        if pct is not None and float(pct) >= care.full_limit - 1:
            self._auto_full_day = today
            self._auto_full = dict(st, state="already_full")
            return
        if not self._charge_writable():
            # 关键：只记录，不弹 UAC、不再重试（面板会显示 need_admin）
            self._auto_full = dict(st, state="need_admin")
            return
        w = (care.set_full_intent(reason="auto_travel", hours=care.intent_h)
             .get("write") or {})
        self._auto_full_day = today
        self._auto_full = dict(st, state="filling" if w.get("ok") else "failed")
        if not w.get("ok"):
            self._err("auto_full.write", RuntimeError(str(w.get("reason") or "写入失败")))

    # ------------------------------------------------------------ 自学习接口
    def _model_report_safe(self) -> dict:
        try:
            return self.model.report()
        except Exception as _e:
            self._err("model.report", _e)
            return {}

    def learn_report(self) -> dict:
        if time.time() - self._learn_cache_at > 20:
            try:
                self._learn_cache = self.learner.report(bool(hw.power_status().get("ac")))
            except Exception:
                self._learn_cache = {}
            try:
                self._learn_cache["model"] = self.model.report()
            except Exception as _e:
                self._err("model.report", _e)
                self._learn_cache["model"] = {"samples": 0, "active": False}
            self._learn_cache_at = time.time()
        return self._learn_cache

    def learn_reset(self) -> None:
        try:
            self.learner.reset()
        except Exception:
            pass
        # 模型不清 = 清完还是被模型改档，「回到出厂判定」就成了假回执
        try:
            self.model.reset()
        except Exception as _e:
            self._err("model.reset", _e)
        self._learn_cache_at = 0.0
        self.current = None
        self.apply(self.detect(), reason="学习数据已清空")

    def learn_set_enabled(self, on: bool) -> None:
        self.cfg["learn_enabled"] = bool(on)
        config.save(self.cfg)

    def learn_forget(self, exe: str) -> None:
        self.learner.unlearn(exe)

    def learn_revive(self) -> None:
        self.learner.revive_all()

    def set_knob_pref(self, mode: str, knob: str, value: int) -> dict:
        """手动改某个旋钮并记进偏好（下次同一档位沿用）"""
        meta = KNOBS.get(knob)
        if not meta or mode not in PROFILES:
            return {"error": "bad knob"}
        cur = self.status()["knobs"].get(knob, {}).get("value")
        self.learner.set_pref(mode, knob, int(value),
                              int(cur) if cur not in (None, "—") else None)
        self.apply(mode, reason="按你的偏好调整")
        return {"mode": mode, "knob": knob, "value": int(value)}

    def clear_knob_pref(self, mode: str, knob: str) -> dict:
        """取消某个档位某个旋钮的「记忆」，回到该档位出厂参数（面板 ⟲ 按钮）。

        旧实现是「拿当前值再记一遍」，等于什么都没取消 —— 这里真正清掉偏好，
        然后重新 apply 该档位，让它回落到 profiles 里的默认值。
        """
        if knob not in KNOBS or mode not in PROFILES:
            return {"error": "bad knob"}
        try:
            self.learner.clear_knob_pref(mode, knob)
        except Exception:
            pass
        # 清完偏好后重新套用，让计划值回到档位默认
        try:
            self._plan_cache.pop(self.cfg.get("custom_scheme") or "", None)
        except Exception:
            pass
        if self.current == mode:
            self.apply(mode, reason="已取消该旋钮的记忆，恢复默认")
        return {"mode": mode, "knob": knob, "cleared": True}

    def flush_learn(self) -> None:
        try:
            self.learner.flush()
        except Exception:
            pass

    # ------------------------------------------------------------ 状态
    def status(self) -> dict:
        st = dict(hw.power_status())
        # 整份 status 统一使用「已确认稳定」的 AC（防抖值）：真实插拔最多延迟
        # 一个 settle 窗口（≤ac_settle_s），换来接触抖动时 UI 不闪。注意这里只
        # **读** _ac_stable（由巡检线程推进），绝不在 status 里调 _stable_ac ——
        # 否则网页轮询节奏会干扰防抖计时。尚未巡检过（None）则退回原始读数。
        ac_now = (self._ac_stable if getattr(self, "_ac_stable", None) is not None
                  else st.get("ac"))
        st["ac"] = ac_now
        fg = hw.foreground()
        scheme = pc.active_scheme()
        plan = self._plan(scheme) if scheme else pc.PowerPlan("")
        on_battery = not ac_now
        knobs = {}
        for k, meta in KNOBS.items():
            # 别名可能只有 1 个（gpu_pref/pmf/wifi_saver…）：按顺序试到有为止，
            # 不能无脑取 meta[1][1] —— 计划里缺这个设置时 IndexError 会把
            # 整个 status()（面板 API 的支撑）炸掉（2026-10-20 实测踩到）
            s = None
            for alias in meta[1]:
                s = plan.get(alias)
                if s is not None:
                    break
            knobs[k] = {"name": meta[0], "value": s.current(on_battery) if s else None,
                        "options": dict(s.options) if s else {}}
        cur = self.current and self.current in PROFILES and self.current or "balanced"
        return {
            "mode": cur,
            "mode_label": PROFILES[cur]["label"],
            "reason": self.last_reason,
            # ac 与上面 on_battery 同源（都是已确认稳定的防抖值），整份 payload 自洽
            "ac": ac_now,
            # 电源事件防抖：ac_unstable=True 表示正在等 settle 窗口（接触抖动中），
            # 面板可据此展示「供电状态确认中…」
            "ac_unstable": bool(getattr(self, "_ac_unstable", False)),
            "battery": st.get("battery_percent"),
            "charging": st.get("charging"),
            "foreground": fg.get("process", ""),
            "title": fg.get("title", ""),
            "scheme": scheme,
            # getattr：测试会用别的模块整体替身 pc，替身未必有 scheme_name
            "scheme_name": scheme_label(
                scheme or "", self.cfg.get("custom_scheme") or "",
                self.cfg.get("custom_scheme_name") or "",
                getattr(pc, "scheme_name", None)),
            "nvml_ready": self.nvml.ready,
            "nvml_mode": self.nvml.mode(),
            "knobs": knobs,
            "auto": bool(self.cfg.get("auto_mode", True)) and not self.manual,
            # 手动锁定耗电档的剩余时间（分钟）。None = 不适用（没锁 / 锁的是
            # 续航档 / 关掉了自动解除）。面板据此显示「约 N 分钟后回自动」。
            "manual_left_min": self.manual_left_min(),
            "manual_ttl_min": int(self.manual_ttl_s() // 60),
            # 离电前自动充满：{hhmm,n,in_min,state}；state ∈
            # watching / due→filling / active / already_full / done_today /
            # need_admin（无权限）/ failed
            "auto_full": dict(self._auto_full),
            "changed": self.last_changed,
            "learn_on": bool(self.cfg.get("learn_enabled", True)),
            "learn_rules": len(self.learner.data.get("rules", {})),
            "learn_hours": round(int(self.learner.data.get("uptime_seconds", 0)) / 3600.0, 2),
            "learn_switches": int(self.learner.data.get("switches", 0)),
            # 在线模型诊断位（面板不渲染，供 CLI / 排障看）：samples=累计教导次数，
            # suggested=本拍模型是否改了档位。不进 UI —— 面板刚做过信息降噪。
            "model_samples": self._model_report_safe().get("samples", 0),
            "model_suggest": self._model_suggest,
            "autostart": bool(config.autostart_enabled()),
            "app_version": APP_VERSION,
            "load": self.last_summary or {},
            "load_state": (self.last_summary or {}).get("state", ""),
            "busy": (self.last_summary or {}).get("busy", 0),
            "heavy": bool((self.last_summary or {}).get("heavy")),
            "cooldown_left": max(0, round(self.governor.cooldown
                                          - (time.time() - self.governor.last_switch)))
            if self.governor.last_switch else 0,
            "power": self.last_power or {},
            "alloc": self.alloc_report(),
            "battery_info": self.battery_report(),
            "thermal": self.thermal.summary(),
            "thermal_line": self.thermal.line(),
            "thermal_hw_line": self.thermal.hw_line(),
            "thermal_note": self._thermal_note,
            "fan": hw.fan_status(),
            "hw": self.hw_report(),
            "clamshell": self.clamshell_report(),
            "pd": self.pd_report(),
            "pd_line": self.pd.line(),
            "gpu_eco": self.gpu_eco.report(),
            "gpupick": self.gpupick_report(),
            "ppm_note": self._ppm_note,
            "ppm_fixes": self._ppm_fixes,
            # Windows 节能模式（2026-10-17）：energy_saver=系统正在替我们限频
            # （此时工具已让位/即将让位）；overlay 是滑块的实时档位，供展示。
            "energy_saver": self._energy_saver(st),
            "overlay": pp.OVERLAY_LABEL.get(self._overlay_guid() or "", "未知"),
            # 面板字体比例（config.panel_font_scale，网页端用 CSS zoom 应用）
            "panel_font_scale": float(self.cfg.get("panel_font_scale", 1.0) or 1.0),
        }

    def _wire_temp_backup(self) -> None:
        """给 CPU 温度挂第二个数据源（华硕 ATKACPI）。

        主源是 PDH 的 Thermal Zone，但它一旦失效，上层会拿到 None —— 所有跟温度
        有关的决策（散热档、游戏档分配、PPM 自愈）会一起瞎掉，而且**不会报错**。

        本机实测两条通道差值恒定 0.1℃（tools/probe_temp_sources.py，2026-10-07），
        所以 Failover 是安全的。

        两个约束：
        - 复用 lp.atkacpi 的**全局单例**，绝不新建句柄。ATKACPI 是独占内核句柄，
          多一个就多一条死锁路径（2026-10-07 的退出卡死就是这么来的）。
        - 惰性：只有主源读不到时才真的去调它，正常情况零额外开销。
        """
        try:
            from . import atkacpi as _atk
        except Exception:
            return

        def _backup():
            try:
                a = _atk.get()
            except Exception:
                return None
            return a.cpu_temp() if a else None

        try:
            # 每 3 分钟比对一次两条通道，用来发现"某个源在悄悄漂移"
            self.pmon.set_temp_backup(_backup, cross_check_every=180.0)
        except Exception:
            pass

    # ------------------------------------------------------------ 循环
    def start(self) -> None:
        self._stop = False
        # 启动自愈（借鉴 GHelper 启动纠正 GPU 模式）：上一会话被强杀可能留下
        # eco=1（独显 ACPI 断电），但插电本应独显可用。balanced 档下 tick()
        # 会提前 return、不纠正，这里显式点亮，避免带着「独显消失」进系统
        # （那正是 2026-10-25 误判纯核显机的同一条死路）。功能被用户关闭时
        # 不动（尊重其手动设置）；离电时也不动（本就应当断电）。
        self._self_heal_eco()
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()
        threading.Thread(target=self._top_proc_loop, daemon=True).start()

    @staticmethod
    def _should_heal_eco(on_ac: bool, enabled: bool, eco) -> bool:
        """启动自愈判据：插电 + 功能开启 + 当前确实断电（eco==1）。

        注意**不能**加 `has_dgpu` 闸门：eco==1 时独显正从 WMI/NVML 消失，
        hwprofile 恰恰会把它算成「无独显」；用 has_dgpu 当条件会让自愈
        永远不触发（保护逻辑失效的经典陷阱）。eco==1 本身就是「有独显且
        被断电」的铁证。
        """
        return bool(enabled) and bool(on_ac) and eco == 1

    def _self_heal_eco(self) -> None:
        """启动时纠正遗留的独显断电态（上一会话被强杀可能留下 eco=1）。

        · 先读一次 eco 通道：返回 1 说明确有独显且被断电 —— 顺手把
          gpu_eco.has_dgpu 纠正为 True，否则 mode() 会一直报「无独显」。
        · 仅「插电 + 功能开启 + eco==1」才点亮（离电本就该断电；弱电源档
          的刻意断电会在下一轮 tick 重新判定，最多一次无害的 blink）。
        """
        try:
            eco = self.gpu_eco.read()
            # eco==1 是「有独显且断电」的铁证（此刻它从 WMI/NVML 消失，
            # 会被 hwprofile 误判纯核显机）—— 纠正 has_dgpu，避免 UI 报「无独显」
            if eco == 1:
                self.gpu_eco.has_dgpu = True
            if not self.gpu_eco.enabled:
                return
            st = hw.power_status()
            if self._should_heal_eco(bool(st.get("ac")), True, eco):
                self.gpu_eco.ensure_on_nowait()
        except Exception as _e:
            self._err("eco.selfheal", _e)

    def stop(self) -> None:
        self._stop = True

    def pump_tick(self) -> None:
        """主线程空闲时调用：刷新托盘提示（离电时降频到 6s 一次）"""
        period = 6 if not (self.last_battery or {}).get("ac", True) else 2
        if int(time.time()) % period != 0:
            return
        try:
            st = self.status()
            tip = "%s · %s" % (st["mode_label"], st["reason"])
            al = st.get("alloc") or {}
            pw = st.get("power") or {}
            bi = st.get("battery_info") or {}
            if (not st.get("ac")) and bi.get("discharging"):
                # 离电：最有用的信息是「还能撑多久」
                bits = []
                w = bi.get("rate_avg_w") or bi.get("rate_w")
                if w:
                    bits.append("放电 %.1fW" % w)
                if bi.get("percent") is not None:
                    bits.append("%d%%" % bi["percent"])
                if bi.get("eta_minutes"):
                    bits.append("还剩 %s" % fmt_minutes(bi["eta_minutes"]))
                tip = "%s · %s" % (st["mode_label"], " · ".join(bits) or st["reason"])
            elif al.get("verdict_cn") and al.get("verdict") != "unknown":
                bits = []
                if pw.get("cpu_w") is not None:
                    bits.append("CPU %.0fW" % pw["cpu_w"])
                if pw.get("gpu_w") is not None:
                    bits.append("GPU %.0fW" % pw["gpu_w"])
                if pw.get("gpu_temp") is not None:
                    bits.append("GPU %.0f℃" % pw["gpu_temp"])
                elif pw.get("cpu_temp") is not None:
                    bits.append("CPU %.0f℃" % pw["cpu_temp"])
                tip = "%s · %s｜%s%s" % (
                    st["mode_label"], " / ".join(bits) or st["reason"],
                    al["verdict_cn"],
                    ("（预计 +%.0f%%）" % al["est_gain_pct"]) if al.get("est_gain_pct") else "")
            # 弱电源：电池正在补电是最该被看见的信息
            pdinfo = st.get("pd") or {}
            if pdinfo.get("active"):
                tip = "%s｜%s" % (tip, self.pd.line())
            # Windows 节能模式正在统一限频：说明「卡/慢」的来源不是本工具
            if st.get("energy_saver"):
                tip = "%s｜Windows 节能接管" % tip
            if getattr(self, "_tray", None):
                self._tray.set_tooltip(tip[:127])
        except Exception:
            pass

    # ------------------------------------------------------------ 功耗分配
    def set_proc_max(self, pct: int) -> bool:
        """只改「最大处理器状态」这一项（AC/DC 都写）。功耗分配器的唯一执行动作。"""
        scheme = self.cfg.get("custom_scheme") or ""
        if not scheme or not pc.list_schemes().get(scheme):
            return False
        try:
            plan = pc.load_plan(scheme)
        except Exception:
            return False
        s = plan.get("PROCTHROTTLEMAX") or plan.get("bc5038f7-23e0-4960-96da-33abaf5935ec")
        if s is None:
            return False
        v = int(pct)
        if s.vmax:
            v = min(v, int(s.vmax))
        if s.vmin:
            v = max(v, int(s.vmin))
        done = False
        for on_bat in (False, True):
            if s.current(on_bat) == v:
                done = True
                continue
            if pc.set_value(scheme, s, v, on_bat):
                done = True
        # 写失败绝不能记成已生效：限频看门狗靠 _alloc_applied 判断「期望值」，
        # 记成生效会让自愈永久失效，面板显示的百分比也是假的。
        self._alloc_applied = v if done else None
        # 这个旋钮有两个写入方（功耗分配器 / PD 保护），但只有分配器记着
        # 「当前档位」_cur。不同步的话：PD 保护把上限放开回 100% 之后，分配器
        # 仍以为自己在 60% —— 之后每轮都判「维持现状」，CPU↔GPU 让渡在整局
        # 游戏里静默失效（GPU 再也拿不到 Dynamic Boost 的那几瓦）。
        try:
            if done:
                if getattr(self, "current", None) == "gaming":
                    self.alloc.sync_cur(v)
            else:
                # 没写进去：撤销分配器的记账，下一轮从计划真值重新起步
                self.alloc.write_failed()
        except Exception:
            pass
        self._plan_cache.pop(scheme, None)
        return done

    def _effective_proc_max(self) -> int:
        """该游戏档「基准」CPU 上限（含用户手动/自学习覆盖），分配器以此为天花板"""
        prof = PROFILES.get(self.current or "", {})
        st = hw.power_status()
        table = prof.get("dc") if not st.get("ac") else prof.get("ac", {})
        base = int((table or {}).get("proc_max", 100))
        if self.cfg.get("learn_enabled", True):
            try:
                base = int(self.learner.knob_value(self.current or "gaming", "proc_max", base))
            except Exception:
                pass
        base = max(10, min(100, base))
        # 弱电源保护的天花板（100 = 不限制）
        try:
            cap = int(getattr(self.pd, "cpu_cap", 100))
            if cap < 100:
                base = min(base, cap)
        except Exception:
            pass
        return base

    def _igpu_available(self) -> bool:
        """本机有没有核显可退 —— 弱电源「强制核显」的前置条件。

        无核显机型（部分 HX 独显本、BIOS 里关掉 iGPU 的机器）上，把独显
        ACPI 断电 = 直接黑屏。所以只有在**明确测到**核显不存在时才拒绝；
        探测失败/没探测过一律返回 True，不改变既有行为（宁可不特殊照顾，
        也不能因为探测失败就废掉弱电源策略）。
        """
        try:
            p = getattr(self.hwprof, "profile", None) or {}
        except Exception:
            p = {}
        if not p:
            return True
        names = p.get("gpu_names") or []
        if not names:                 # 连显卡都没枚举出来：不敢下结论
            return True
        return bool(p.get("igpu_name"))

    def _err(self, scope: str, exc: BaseException) -> None:
        """静默地记一笔异常到 error.log（去重/限长，绝不抛、绝不弹窗）。"""
        try:
            from . import errlog
            errlog.log(scope, exc)
        except Exception:
            pass

    def _alloc_tick(self, st: dict, procs: dict, raw: dict, summary: dict) -> None:
        """游戏档下：读温度/功耗 -> 判定瓶颈 -> 必要时让渡 CPU 预算给独显

        注意：**只在插电时生效**。离电时本机跑的是 AMD 核显（独显休眠），
        既没有 Dynamic Boost 可让，也不该去唤醒独显驱动，所以直接跳过。
        """
        on_ac = bool(st.get("ac"))
        try:
            snap = self.pmon.sample(want_gpu=on_ac)
        except Exception:
            return
        self.last_power = snap
        self._power_at = time.time()
        # 硬件自适应：游戏档插电时把独显实测功耗喂给峰值学习器。
        # 这样「让渡停止点」不用猜 —— 第一局游戏内就能从通用兜底 60W 抬到真值。
        try:
            gw = snap.get("gpu_w")
            if gw and on_ac and self.current == "gaming" and self.hwprof is not None:
                self.hwprof.learn_gpu_peak(gw)
                self.alloc.set_hw_tgp(self.hwprof.gpu_tgp_max())
        except Exception:
            pass
        # 离电时把电池放电功率喂给分配器当整机真值（面板「整机」与电池卡一致）；
        # 插电时没有真值通道，仍用 soc+独显+固定开销
        if not on_ac:
            try:
                b = self.last_battery or {}
                r = b.get("rate_avg_w") or b.get("rate_w")
                self.alloc.dc_true_w = float(r) if r and r > 0 else None
            except Exception:
                self.alloc.dc_true_w = None
        else:
            self.alloc.dc_true_w = None
        gaming = self.current == "gaming"
        base = self._effective_proc_max() if gaming else None
        # 游戏调度环境（HAGS/游戏模式/GameDVR）：只读检测，5 分钟缓存一次
        if gaming and (time.time() - self._env_at) > 300:
            self._env_at = time.time()
            try:
                self._env = hw.gaming_env()
                self.alloc.set_env(self._env)
            except Exception:
                pass
        try:
            req = self.alloc.feed(snap, base, active=(gaming and on_ac), on_ac=on_ac)
        except Exception:
            return
        if req and req.get("proc_max") is not None:
            if self.set_proc_max(req["proc_max"]):
                self.last_reason = "%s · %s" % (
                    PROFILES.get(self.current or "gaming", {}).get("label", ""),
                    req.get("reason") or "功耗分配调整")
                self._emit()
        # 把独显功耗/温度并进负载摘要，面板与自学习都能用
        if summary is not None:
            summary["power"] = {
                "cpu_w": snap.get("cpu_w"), "gpu_w": snap.get("gpu_w"),
                "cpu_temp": snap.get("cpu_temp"), "gpu_temp": snap.get("gpu_temp"),
                "gpu_util": snap.get("gpu_util"), "gpu_clock": snap.get("gpu_clock"),
            }

    def reload_alloc_cfg(self) -> None:
        """面板改完功耗分配参数后热重载（无需重启）"""
        try:
            self.alloc.reload_cfg(self.cfg)
        except Exception:
            pass
        try:
            self.care.reload_cfg(self.cfg)
            self.care.scheme_guid = self.cfg.get("custom_scheme") or None
            if not getattr(self.care, "enabled", True):
                self.care.relief_off(reason="电池养护已关闭，还原 CPU 上限")
        except Exception:
            pass
        try:
            self.thermal.reload_cfg(self.cfg)
            self.thermal.scheme = self.cfg.get("custom_scheme") or None
        except Exception:
            pass
        try:
            self.clamshell.reload_cfg(self.cfg)
            if not self.clamshell.enabled and self.clamshell.engaged:
                self.clamshell.reset(reason="合盖不休眠已关闭，还原合盖动作")
            self.gpupick.reload_cfg(self.cfg)
        except Exception:
            pass
        # 面板改完参数后，把「自动位」（用户没填的键）按硬件档案补一遍
        try:
            if self.hwprof is not None:
                self.hwprof.apply(self.cfg)
                self.alloc.set_hw_tgp(self.hwprof.gpu_tgp_max())
        except Exception:
            pass

    def hw_report(self) -> dict:
        """硬件自适应档案摘要：让人一眼看出「这些判据是按我的机器测出来的」"""
        try:
            if self.hwprof is not None:
                return self.hwprof.summary()
        except Exception:
            pass
        return {}

    def alloc_report(self) -> dict:
        r = self.alloc.report or {}
        out = dict(r)
        out.setdefault("verdict_cn", VERDICT_CN.get(out.get("verdict", "unknown"), "判定中"))
        out.setdefault("action_cn", ACTION_CN.get(out.get("action", "none"), "—"))
        out["enabled"] = bool(self.alloc.enabled)
        out["applied_pct"] = self._alloc_applied
        out["events"] = list(self.alloc.events[-8:])
        out["ok"] = self.pmon.available
        out["err"] = self.pmon._err
        return out

    # ------------------------------------------------------------ 离电续航
    def _refresh_target_hz(self, st: Optional[dict] = None):
        """离电时该用多低的刷新率；返回 None 表示「不动 / 还原」"""
        if not self.cfg.get("refresh_on_battery", True):
            return None
        st = st or hw.power_status()
        if st.get("ac"):
            # 弱电源保护正在降刷 —— 这里必须维持，否则每轮都会被当成「该还原」刷回去
            if getattr(self, "_pd_hz", 0):
                return self._pd_hz
            return None                      # 插电 -> 还原到原刷新率
        if self.current == "gaming":
            return None                      # 离电也打游戏：帧率优先，别压刷新率
        hz = int(self.cfg.get("dc_refresh_hz", 60) or 0)
        return hz or None

    def _refresh_tick(self, st: Optional[dict] = None) -> None:
        """把屏幕刷新率跟着电源状态来回切（失败退避，不反复折腾显示子系统）"""
        tgt = self._refresh_target_hz(st)
        now = time.time()
        try:
            if tgt is None:
                # 还原同样要退避：DisplayCtl 内部自己吞异常、只返回 False，
                # 外层 except 永远进不去 —— 不退避就会每 5 秒去切一次显示模式，
                # 打游戏时表现为周期性黑屏闪一下。
                if self.disp.changed and now >= self._disp_fail_at:
                    if self.disp.restore():
                        self._disp_fail_at = 0.0
                    else:
                        self._disp_fail_at = now + 60.0
            elif now >= self._disp_fail_at and self.disp.current_hz() != tgt:
                if self.disp.apply(tgt):
                    self._disp_fail_at = 0.0
                else:
                    self._disp_fail_at = now + 60.0     # 面板不支持就一分钟内别再来
        except Exception:
            self._disp_fail_at = now + 60.0
        self.last_display = self.disp.sample()

    def _stable_ac(self, raw_ac: bool, now: Optional[float] = None) -> bool:
        """电源事件防抖（借鉴 GHelper charger_delay）。

        返回「已确认稳定」的 AC 状态。raw_ac 与当前稳定值不同、但还没稳定够
        ac_settle_s 秒时，返回旧值（不打断巡检链）；一旦候选值持续够久，才
        承认跳变。单次采样的接触抖动（下一轮又变回原值）会被直接滤掉，因为
        它撑不到 settle 窗口就已被「等于稳定值」分支清零。
        """
        if now is None:
            # 单调时钟：系统对时 / 用户改时间不应让 5s 窗口瞬间失效或永不提交
            now = time.monotonic()
        if self._ac_stable is None:
            self._ac_stable = raw_ac
            self._ac_unstable = False
            return raw_ac
        if raw_ac == self._ac_stable:
            # 没有跳变进行中：清空候选与告警
            self._ac_candidate = None
            self._ac_changed_at = 0.0
            self._ac_unstable = False
            return raw_ac
        # raw 与稳定值不同 —— 处于「待确认跳变」状态
        if raw_ac != self._ac_candidate:
            self._ac_candidate = raw_ac
            self._ac_changed_at = now
        if now - self._ac_changed_at >= self._ac_settle_s:
            self._ac_stable = raw_ac
            self._ac_candidate = None
            self._ac_changed_at = 0.0
            self._ac_unstable = False
        else:
            self._ac_unstable = True
        return self._ac_stable

    def _ac_confirmed(self, raw: Optional[bool] = None) -> bool:
        """已确认稳定的 AC（防抖值）——巡检链的每个决策点都应该用它。

        只读 `_ac_stable`（由 battery_tick 推进），不在这里推进计时：否则
        面板轮询/多线程调用会打乱 settle 窗口。还没巡检过时退回原始读数，
        保证启动瞬间与单元测试的行为不变。
        """
        v = getattr(self, "_ac_stable", None)
        if v is not None:
            return bool(v)
        if raw is not None:
            return bool(raw)
        try:
            return bool(hw.power_status().get("ac"))
        except Exception:
            return True

    def battery_tick(self, st: Optional[dict] = None) -> dict:
        """读一次电池 + 校准刷新率。每轮检测调一次，开销 ≈ 0.3 ms。"""
        st = st or hw.power_status()
        # 电源事件防抖（charger_delay）：插拔接触抖动时先「按住」旧值，稳定够久
        # 才承认跳变，避免一次抖动触发独显 ACPI 3.6s 重枚举 + 显示模式切换等
        # 整条昂贵巡检链。拷贝一份再改，避免污染调用方传入的 dict。
        st = dict(st)
        st["ac"] = self._stable_ac(bool(st.get("ac")))
        # 唤醒后置的重探标志：硬件可能变了（独显重新可见），先重探再继续，
        # 否则后续巡检会沿用睡眠前被断电的独显状态。
        if getattr(self, "_needs_reprobe", False):
            self._needs_reprobe = False
            self._reprobe_hw()
        self._bat_n += 1
        # 插电时放电功率没意义（但健康度/充电状态要留），降到每 6 轮读一次
        if st.get("ac") and (self._bat_n % 6) and self.last_battery:
            info = self.last_battery
        else:
            try:
                info = self.bat.sample()
            except Exception:
                info = self.last_battery or {}
            self.last_battery = info
        self._refresh_tick(st)
        # 自身省电：离电时把本进程切 EcoQoS + 低优先级，插电还原
        eco = bool(self.cfg.get("self_eco_on_battery", True)) and not st.get("ac")
        if eco != getattr(self, "_eco_on", None):
            self._eco_on = eco
            hw.self_power_saver(eco)
        self._brightness_tick(st)
        self._care_tick(st, info)
        self._pd_tick(st, info)
        self._thermal_tick()
        self._clamshell_tick(st)
        self._gpu_eco_tick(st)
        self._gpupick_tick(st)
        self._trim_tick()
        self._esaver_tick(st)          # Windows 节能模式让位/回收（先于看门狗）
        self._ppm_watchdog(st)
        return info

    # ------------------------------------- 弱电源（100W PD）零补电保护
    def _pd_tick(self, st: dict, info: dict) -> None:
        """插着电却仍在放电 ⇒ 电源供不上（100W PD 打游戏），逐级压制到电池不再出力。

        判据直接用「电池充放电功率」，不去猜适配器多少瓦 —— 这是唯一可靠的信号，
        也不需要标定 ChargerMode 之类的厂商私有 ID。
        """
        try:
            ac = bool(st.get("ac"))
            # ---- 供电会话跟踪：换充电器必须作废上一个充电器学到的上限
            try:
                if self.pdsrc is not None:
                    chg = self.pdsrc.note_ac(ac)
                    if chg == "new":
                        adopted = self.pdsrc.adopt()
                        self.pd.reset_learning()
                        if adopted is not None:
                            # firm 跟着沿用：上次若被放电精确标定过，这个值就能
                            # 直接用于提前限帧；只是充电下界则不行（见 pdbudget
                            # ._over_expected 里的说明）。
                            self.pd.set_supply(adopted.get("watts"),
                                               firm=bool(adopted.get("firm")))
                        self._pd_supply_saved = None   # 新会话重新计写入节流
            except Exception:
                pass
            if not (self.pd.enabled and ac):
                if self.pd.active or self._pd_hz or self._pd_dim:
                    self._pd_apply({"reset": True})
                    try:
                        self.pd.feed(False, None, 0.0)
                    except Exception:
                        pass
                self._pd_at = time.time()
                return
            # 防抖窗口内（稳定值仍是 True，但原始采样已经变成「离电」）不做
            # 压制判定：**「刚拔掉电源」和「PD 供不上」在信号上完全一样**
            # （ac=True + 电池在放电），急着降刷会让每次拔电都黑一下屏。
            # 真拔电会在 settle 窗口结束后的第一拍被确认，那时走上面的还原分支。
            if self._ac_unstable:
                self._pd_at = time.time()
                return
            # 插电时 battery_tick 每 6 轮才采一次电池（省电策略），这里强制刷新：
            # 一次 ACPI 查询 ≈ 0.2ms，可忽略，但拿到的 rate 才是当前值
            try:
                b = self.bat.sample(force=True)
            except Exception:
                b = info or {}
            rate = b.get("rate_avg_w")
            if rate is None:
                rate = b.get("rate_w")
            now = time.time()
            dt = (now - self._pd_at) if self._pd_at else 5.0
            self._pd_at = now
            req = self.pd.feed(True, rate, dt, self._machine_w())
            if req:
                self._pd_apply(req)
            self._pd_save_supply(now)
            # 供电档位变了（换了充电器 / 刚测出能力）→ 更新分配器的独显预算，
            # 让「让渡停止点」跟着这根线的能力走，而不是只认硬件上限。
            try:
                self.alloc.set_supply_gpu_budget(
                    self.pd_tier_policy().get("gpu_budget_w"))
            except Exception as _e:
                self._err("pd.alloc_budget", _e)
        except Exception as _e:
            self._err("pd", _e)

    def _power_snap(self, max_age: float = 20.0,
                    want_gpu: Optional[bool] = None) -> dict:
        """拿一份不太旧的功耗快照。

        平时 `_alloc_tick` 每轮都会刷新 `last_power`；但**手动档**（auto_mode
        关闭）下 `_alloc_tick` 根本不跑，`last_power` 永远是空的 —— 那样
        `_machine_w()` 恒为 None（预测式 PD 保护退化成"等电池放电 12 秒"），
        限频看门狗和电池养护拿不到温度/占用也全部失效。所以按新鲜度兜底自采。

        want_gpu 省略时按当前是否插电决定：离电绝不唤醒 NVIDIA 驱动。
        """
        now = time.time()
        p = self.last_power or {}
        if p.get("soc_w") is not None and (now - (self._power_at or 0.0)) <= max_age:
            return p
        if want_gpu is None:
            try:
                want_gpu = bool((self.last_battery or hw.power_status()).get("ac"))
            except Exception:
                want_gpu = False
        try:
            snap = self.pmon.sample(want_gpu=want_gpu)
            if snap:
                self.last_power = snap
                self._power_at = now
                return snap
        except Exception:
            pass
        return p

    def _machine_w(self) -> Optional[float]:
        """整机功耗估算 = SoC + 独显 + 平台开销（PD 供电预算用）。

        system_w 这个计数器实测只是 APU 侧估算，**不含 NVIDIA 独显**
        （2026-10-07 实测：游戏中 system_w 20W，而 SoC 28W + 独显 41.5W），
        所以这里必须自己把独显加回来，否则会严重低估整机功耗。
        """
        try:
            p = self._power_snap()
            soc = p.get("soc_w")
            gpu = p.get("gpu_w") or 0.0
            if soc is None:
                return None
            oh = float(self.cfg.get("pd_overhead_w", 12.0) or 12.0)
            return float(soc) + float(gpu) + oh
        except Exception:
            return None

    def _pd_save_supply(self, now: Optional[float] = None) -> None:
        """把本次会话学到的供电能力存档（限频：变化 >3W 且最少间隔 5 分钟）。

        不再写 config.pd_supply_w：那个键是**全局**的，换充电器时不会作废，
        冷启动会被 reload_cfg 当成真值读回来 —— 正是「200W 上学到 130W、
        带到 100W Type-C 上继续当 130W 用」的成因。现在改存 pd_supply.json，
        由 PdSource 按供电会话管理。
        """
        try:
            v = getattr(self.pd, "supply_w", None)
            if not v:
                return
            now = now or time.time()
            last = getattr(self, "_pd_supply_saved_at", 0.0)
            saved = getattr(self, "_pd_supply_saved", None)
            if saved is not None and (abs(v - saved) < 3.0 or now - last < 300):
                return
            self._pd_supply_saved = v
            self._pd_supply_saved_at = now
            if self.pdsrc is not None:
                # learn_info 让「这个值哪来的」可溯源（machine_w/rate_w/how）
                self.pdsrc.save(v, firm=bool(getattr(self.pd, "supply_firm", False)),
                                info=getattr(self.pd, "learn_info", None) or None)
        except Exception:
            pass

    def _pd_apply(self, req: dict) -> None:
        """执行 PD 保护动作（刷新率 / 亮度 / CPU 上限）。全部可逆，失败静默。

        2026-10-24：独显断电已从本链路移除 —— 事中因功率不足掐独展会破坏
        正在运行的程序。换核显渲染只走事前路径（weak 档 → gpupick 注册表
        偏好 + 独显闲时 GPU Eco 断电，见 _gpu_eco_tick）。
        """
        try:
            if req.get("reset"):
                if self._pd_hz:
                    self._pd_hz = 0
                    try:
                        self.disp.restore()
                    except Exception:
                        pass
                if self._pd_dim:
                    self._pd_dim = False
                    self._pd_brightness_restore()
                self._pd_write_proc_max()
                return
            if req.get("refresh"):
                try:
                    want = self.disp.lowest_hz() or int(req["refresh"])
                    if self.disp.apply(want):
                        self._pd_hz = want
                except Exception:
                    pass
            if req.get("refresh_off"):
                self._pd_hz = 0
                try:
                    self.disp.restore()
                except Exception:
                    pass
            if req.get("brightness"):
                # 亮度写的是**当前活动计划**（BrightnessCtl 内部按 active_scheme 写）。
                # 自建计划没生效时写就会污染系统「平衡」计划，必须先过这道闸。
                if self._scheme_active_ok():
                    try:
                        if self.bright.apply(ac=int(req["brightness"])):
                            self._pd_dim = True
                    except Exception:
                        pass
            if req.get("brightness_off"):
                self._pd_dim = False
                if self._scheme_active_ok():
                    self._pd_brightness_restore()
            if req.get("cpu_cap") is not None:
                self._pd_write_proc_max()
        except Exception:
            pass

    def _pd_brightness_restore(self) -> None:
        """把亮度还原成当前档位的插电亮度"""
        try:
            prof = PROFILES.get(self.current or "balanced", {})
            want = int((prof.get("ac") or {}).get("bright") or 0)
            if want:
                self.bright.apply(ac=want)
        except Exception:
            pass

    def _pd_write_proc_max(self) -> None:
        """把 CPU 上限写成 min(档位基准, PD 天花板)"""
        try:
            self.set_proc_max(self._effective_proc_max())
        except Exception:
            pass

    def pd_report(self) -> dict:
        r = self.pd.report()
        r["hz_applied"] = self._pd_hz
        r["dim_applied"] = self._pd_dim
        try:
            if self.pdsrc is not None:
                s = self.pdsrc.summary()
                r["session_s"] = s.get("session_s")
                r["history"] = s.get("history") or []
        except Exception:
            pass
        return r

    # ---------------------------------------------- CPU 限频卡死看门狗
    def _expected_proc_max(self, st: dict) -> int:
        """当前档位「本应生效」的 CPU 上限（考虑散热封顶/养护降温/功耗分配）。
        只有本应放开到 ≥90% 时，看门狗才有资格怀疑卡死 —— 续航/静音档本来就是
        故意压频率的，绝不能当故障去"修"。"""
        try:
            cur = self.current or "balanced"
            if cur == "balanced":
                return 100                 # 系统「平衡」计划默认不设上限
            prof = PROFILES.get(cur, {})
            side = prof.get("dc" if not st.get("ac") else "ac", {})
            v = int(side.get("proc_max", 100) or 100)
            v2 = self.thermal.apply_to_knobs(cur, bool(st.get("ac")), "proc_max", v)
            if v2:
                v = min(v, int(v2))
            # 只有**游戏档**才认功耗分配器压下来的上限。离开游戏档后
            # _alloc_applied 若不清零，会把办公档的"本应生效值"也压到 60，
            # 于是看门狗永远算不出 ≥90%，限频卡死自愈从此失灵。
            if self._alloc_applied is not None and cur == "gaming":
                v = min(v, int(self._alloc_applied))
            # 弱电源压制也是「故意降频」，必须豁免，否则看门狗会把它当卡死去"修"
            cap = int(getattr(self.pd, "cpu_cap", 100))
            if cap < 100:
                v = min(v, cap)
            if getattr(self.care, "_relief_on", False):
                cap = getattr(self.care, "_relief_base_ac", None)
                _ = cap                    # 养护降温期间不武装（可能是它压的）
                return 0
            return v
        except Exception:
            return 0

    # ------------------------------------- Windows 节能模式让位（2026-10-17）
    def _overlay_guid(self) -> Optional[str]:
        """Windows「电源模式」滑块当前叠加层 GUID（带 2s 缓存）。

        status() 被面板秒级轮询，而叠加层本身秒级才会变；缓存一次读取，
        显示链路与轮询判权共用，不必每秒都翻一次 powrprof。
        """
        now = time.time()
        if self._ov_at and now - self._ov_at < 2.0:
            return self._ov
        try:
            self._ov = pp.overlay()
        except Exception:
            self._ov = None
        self._ov_at = now
        return self._ov

    def _energy_saver(self, st: dict) -> bool:
        """Windows 节能模式是否正在替我们限频（离电 + 叠加层=最佳能效）。

        Energy Saver 触发时 Windows 把电源模式滑块压到「最佳能效」，由系统
        统一限频。此时工具若再叠加自己的 CPU 上限：有效值是两者取小、没有
        额外收益，却让「卡/慢」的来源不可观测，限频看门狗还会把 Windows
        造成的低频误判为「内核卡死」反复自愈（写进去也被叠加层盖回去）。
        插电时用户手动把滑块拨到最佳能效是主动选择，不让位。
        """
        if st.get("ac"):
            return False
        return self._overlay_guid() == pp.OVERLAY_SILENT

    def _esaver_tick(self, st: dict) -> None:
        """Windows 节能模式接管：让位 / 回收，只动 PROCTHROTTLEMAX 一个旋钮。

        · 进入：CPU 上限放开到 100（交给系统统一限）；
        · 退出：按 AC/DC 两侧分别补写回本档位应有的值。
        只放 proc_max —— 刷新率/亮度/独显 Eco 这些杠杆 Windows 节能模式
        一概不碰，不存在双重压制，保持工具自己的策略不变。
        用户可在 config esaver_defer=false 关掉让位（仍会显示 Windows 状态）。
        """
        es = self._energy_saver(st) and bool(self.cfg.get("esaver_defer", True))
        if es == self._esaver_on:
            return
        self._esaver_on = es
        if es:
            if self.current and self.current != "balanced":
                try:
                    self.set_proc_max(100)
                    self.last_reason = "Windows 节能模式接管 CPU 限频，工具暂让位"
                    self._emit()
                except Exception:
                    pass
            return
        # 退出让位：补写本档位两侧应有的 CPU 上限
        if self.current and self.current != "balanced":
            try:
                self._esaver_restore()
                self.last_reason = "Windows 节能模式已退出，恢复本档位 CPU 上限"
                self._emit()
            except Exception:
                pass

    def _esaver_restore(self) -> None:
        """按 AC/DC 两侧分别补写本档位 proc_max。

        不能图省事两侧写同一个值：续航档 DC=30 / AC=100，saver 档 DC=15，
        写混一刻，拔电再战时限频就悄悄消失了 —— 「曾修过的保护逻辑悄悄
        失效」正是这个项目栽得最多的坑。值含自学习覆盖、散热策略封顶、
        弱电源封顶三重取小（与 apply() 写入路径保持一致）。
        """
        cur = self.current or "balanced"
        if cur == "balanced":
            return
        prof = PROFILES.get(cur) or {}
        scheme = self.cfg.get("custom_scheme") or ""
        if not scheme or not pc.list_schemes().get(scheme):
            return
        try:
            s = self._plan(scheme).get("PROCTHROTTLEMAX")
        except Exception:
            return
        if s is None:
            return
        for on_bat in (False, True):
            table = prof.get("dc") if on_bat else prof.get("ac", {})
            v = int((table or {}).get("proc_max", 100) or 100)
            if self.cfg.get("learn_enabled", True):
                try:
                    v = int(self.learner.knob_value(cur, "proc_max", v))
                except Exception:
                    pass
            v2 = self.thermal.apply_to_knobs(cur, not on_bat, "proc_max", v)
            if v2:
                v = min(v, int(v2))
            cap = int(getattr(self.pd, "cpu_cap", 100) or 100)
            if cap < 100:
                v = min(v, cap)
            v = max(10, min(100, v))
            if s.current(on_bat) == v:
                continue
            if pc.set_value(scheme, s, v, on_bat):
                if on_bat:
                    s.dc = v
                else:
                    s.ac = v

    def _ppm_watchdog(self, st: dict) -> None:
        """检测并自愈「内核已生效处理器上限被卡死」。

        判据：整机占用 ≥25% 但 CPPC 性能请求仍贴着最低档（≤40%，
        本机最低性能 = 标称的 30% = 600MHz），连续 6 个采样（约 30 秒）。
        正常情况占用高时性能请求必然拉满；只有卡死时才会双低。
        误判代价极低（重写的是自建计划自己的值 + 重新激活，无副作用）。
        **例外**：Windows 节能模式让位期间（_esaver_on）低频是系统故意的，
        不是卡死 —— 自愈写进去的值也会被叠加层盖回去，纯属白折腾还误报。
        """
        if self._esaver_on:
            self._stall_n = 0
            return
        pw = self._power_snap(want_gpu=bool(st.get("ac")))
        util = pw.get("cpu_util")
        perf = pw.get("cpu_perf_pct")
        if util is None or perf is None:
            return
        # 本应放开的档位才武装（续航/静音/养护降温是故意压频率）
        if self._expected_proc_max(st) < 90:
            self._stall_n = 0
            return
        stuck = (util >= 25.0) and (0 < perf <= 40.0)
        if not stuck:
            if self._ppm_stage:
                self._ppm_stage = 0
                self._stall_n = 0
                self._ppm_note = ""
            return
        self._stall_n += 1
        if self._stall_n < 6:
            return
        now = time.time()
        # 档位越高冷却越长（1/2 档 60s，反复失败后 10 分钟再试）
        cooldown = 60.0 if self._ppm_stage < 2 else 600.0
        if (now - self._ppm_last_at) < cooldown:
            return
        self._ppm_last_at = now
        self._ppm_heal()

    def _ppm_heal(self) -> None:
        """分档自愈：
        第 1 档：把当前活动计划原样重新激活一次（零写入，多数卡死这一步就好）；
        第 2 档：借自建计划「过一道」——重写自建计划的处理器上限并激活、
                 再切回原计划。实测这才能把卡死的内核值刷掉。
        全程不写系统「平衡」计划任何一个字节。
        """
        self._ppm_fixes += 1
        act = pc.active_scheme() or ""
        scheme = self.cfg.get("custom_scheme") or ""
        try:
            if self._ppm_stage < 1:
                if act:
                    pc.set_active(act)          # 原样重新激活 = 重新下发参数
                    self._ppm_stage = 1
                    self._ppm_note = ("检测到 CPU 被限频卡死（占用高但频率贴地），"
                                      "已重新下发电源参数，观察 1 分钟")
                    return
            # 第 2 档：借自建计划刷新
            if scheme:
                for on_bat in (False, True):
                    pc.write_fast(scheme, "PROCTHROTTLEMIN", 5, on_bat)
                    pc.write_fast(scheme, "PROCTHROTTLEMAX", 100, on_bat)
                pc.set_active(scheme)
                time.sleep(0.4)
                if act and act != scheme:
                    pc.set_active(act)          # 切回原计划（通常为系统平衡）
                self._ppm_stage = 2
                self._ppm_note = ("CPU 限频卡死已用「重写+激活」强制刷新"
                                  "（第 %d 次）；若仍卡顿建议重启一次" % self._ppm_fixes)
                self.forget_scheme_ok()
        except Exception:
            pass

    # -------------------------------------------------------- 合盖不休眠
    def _clamshell_tick(self, st: dict) -> None:
        """蛤壳模式（对标 GHelper ClamshellModeControl，默认关闭）。

        低频（30 s）—— 合盖动作不可能秒级变化，没必要每轮读；
        但**关闭开关时必须立刻还原**，所以先判开关再节流。
        """
        cl = self.clamshell
        try:
            # 上次没走完 reset()（崩溃/被强杀）：计划里可能还留着「合盖不动作」。
            # 这条必须在开关判断**之前**跑 —— 用户可能已经把开关关掉了，
            # 那样更没人来收尾。
            if cl.recover_pending():
                cl.recover()
            if not cl.enabled:
                if cl.engaged:
                    cl.reset(reason="合盖不休眠已关闭，还原合盖动作")
                return
            now = time.time()
            if (now - self._clam_at) < 30.0:
                return
            self._clam_at = now
            cl.tick(bool(st.get("ac")), self._scheme_active_ok())
        except Exception:
            pass

    # -------------------------------------------------------- 独显 Eco 断电
    def _ghelper_check(self) -> bool:
        """G-Helper 是否在跑（10 秒缓存，避免每拍全量枚举进程）。

        两个程序写同一个 ATKACPI 通道（GPUEcoROG 0x00090020），同时写会
        互相覆盖。检测到它就让出写权限：GPU 模式由 G-Helper 管，本软件
        只保留 PD 供电学习、档位与电池养护。进程刚起来/刚退出最多 10 秒
        完成切换，面板上会如实显示。
        """
        now = time.time()
        if now - getattr(self, "_ghelper_at", 0.0) < 10.0:
            return bool(getattr(self, "_ghelper_active", False))
        try:
            self._ghelper_active = ghelper_running(hw.list_processes())
        except Exception as _e:
            self._err("ghelper.detect", _e)
            # 探测失败保持上一次结论，不把「读不到」当成「没在跑」而抢写。
        self._ghelper_at = now
        return bool(self._ghelper_active)

    def _dgpu_busy(self) -> bool:
        """独显是否正在/刚刚在出力（有程序靠它渲染）。

        2026-10-24 用户反馈定界：断独显只能是**事前**决策。weak 档强制核显
        前先确认独显是闲的 —— 忙的时候一刀掐掉，正在跑的程序（游戏的
        D3D/Vulkan 上下文）直接受损。判据（满足其一即忙）：
          · NVML 实时利用率 ≥3%，或功耗 ≥10W（渲染中/刚渲染完）
          · 当前就在游戏档（alt-tab 小窗后利用率掉零也算忙，宁可晚断）
        读不到（NVML 未就绪）按不忙处理 —— 读不到通常意味着独显没在渲染。
        """
        try:
            p = self._power_snap(max_age=20.0) or {}
            u = p.get("gpu_util")
            w = p.get("gpu_w")
            if u is not None and float(u) >= 3.0:
                return True
            if w is not None and float(w) >= 10.0:
                return True
        except Exception:
            pass
        return getattr(self, "current", None) == "gaming"

    def _gpu_now(self) -> dict:
        """面板展示用：现在实际在出力的是哪块显卡。

        与 `_dgpu_busy` 同源但用途不同 —— 那个是「能不能断独显」的闸门
        （游戏档一律算忙），这个是「现在到底谁在跑」的读数，所以不掺档位
        判断，只看独显的真实利用率/功耗。独显被断电（eco=1）是最硬的事实：
        此时它已从 PnP 消失，利用率根本读不到。
        两样都读不到时返回空 which，前端显示「—」——不猜。
        """
        eco = None
        try:
            eco = self.gpu_eco.read()
            if int(eco or 0) == 1:
                return {"which": "igpu", "why": "off", "eco": 1}
        except Exception:
            pass
        p: dict = {}
        try:
            p = self._power_snap(max_age=20.0) or {}
        except Exception:
            p = {}
        u, w = p.get("gpu_util"), p.get("gpu_w")
        if u is None and w is None:
            return {"which": "", "why": "nodata"}
        try:
            busy = ((u is not None and float(u) >= 3.0)
                    or (w is not None and float(w) >= 10.0))
        except Exception:
            busy = False
        return {"which": "dgpu" if busy else "igpu",
                "why": "busy" if busy else "idle", "eco": eco}

    def _gpu_eco_tick(self, st: dict) -> None:
        """离电时把独显 ACPI 断电（借鉴 GHelper GPU Eco），插电还原。

        写后回读校验在 gpueco 内部做；这里只管开关与档位例外：
        · 系统自带「平衡」档 → 一切自动化不干预
        · 离电 + 游戏档 → 不断电（离电也允许跑游戏）
        开关由 config gpu_eco_auto 控制（默认开），关闭时自动还原。

        插电时的 force_off 只有一个来源：档位 force_igpu（weak 档，充电器
        能力不够，程序**启动前**就定核显）。2026-10-24 起它还多一道闸：
        独显正在出力时不碰（_dgpu_busy）—— 已经断着的保持断，在用着的
        保持用，等它闲下来再断。PD 阶梯不再有独显断电（S4 已废除）。
        """
        ge = self.gpu_eco
        ge.enabled = bool(self.cfg.get("gpu_eco_auto", True))
        # 共存仲裁先于一切：G-Helper 在跑就让出写权限，只读一次也不做。
        ge.suspended = self._ghelper_check()
        if ge.suspended:
            return
        want = self.gpu_intent.get()
        tier_off = False
        try:
            # 无核显机型不断电：断掉独显就没有输出设备了（黑屏）
            # 用户显式点了「用独显」时，weak 档不再强制断电 —— 这正是
            # Type-C 下「点了独显却起不来」的根因（注册表写了、硬件没电）。
            tier_off = (want != "dgpu"
                        and bool(self.pd_tier_policy().get("force_igpu"))
                        and bool(st.get("ac")) and self._igpu_available())
        except Exception as _e:
            self._err("gpueco.force_off", _e)
        # 「用核显」是全局意图：插电也按省电断电（仍受忙闸与外接屏护栏约束）。
        force_off = bool(tier_off or want == "igpu")
        if force_off and self._dgpu_busy():
            # 忙：已断的保持断，在用的保持用 —— 绝不掐掉正在渲染的程序
            force_off = (ge.read() == 1)
        # 外接显示器直连独显：护栏优先级高于一切省电意图（见 gpueco.tick）。
        ext_disp = False
        try:
            from . import atkacpi as _atk
            _aa = _atk.get()
            if _aa is not None:
                _d = _aa.gpu_display_connected()
                if _d:
                    ext_disp = True
        except Exception as _e:
            self._err("gpueco.display", _e)
        try:
            ge.tick(bool(st.get("ac")), getattr(self, "current", None),
                    force_off=force_off, ext_display_connected=ext_disp)
        except Exception:
            pass

    # -------------------------------------------------- 睡眠 / 唤醒（WM_POWERBROADCAST）
    def on_suspend(self) -> None:
        """系统即将睡眠：尽力点亮独显，避免带着 eco=1 进睡眠。

        唤醒后独显若仍断电、WMI/NVML 集体看不见它，硬件档案就会误判这台机器
        没有独显（2026-10-25 强杀误判事故就是同一条死路）。点亮动作非阻塞，
        是否真生效由唤醒后的 on_resume 重探兜底。
        """
        try:
            self.gpu_eco.ensure_on_nowait()
        except Exception as _e:
            self._err("suspend.eco", _e)

    def on_resume(self) -> None:
        """系统唤醒：硬件状态可能变了（独显重新可见），唤醒后由主巡检线程
        强制重探硬件档案并复位 GPU Eco 判定——见 battery_tick 里的
        _needs_reprobe 处理。这里只置标志，不在此做耗时探测。
        """
        self._needs_reprobe = True

    def _reprobe_hw(self) -> None:
        """强制重探硬件档案（唤醒后调用）。读盘 + 枚举 NVML/WMI/ATKACPI，
        全部只读；独显一旦重新可见，apply() 会把当初自动关掉的功能恢复回来。
        """
        try:
            from . import hwprofile as _hp
            self.hwprof = _hp.ensure(self.cfg, nvml=self.nvml, display=self.disp,
                                     force=True)
            if self.hwprof is not None:
                self.alloc.set_hw_tgp(self.hwprof.gpu_tgp_max())
                # 独显「在场性」只升不降：一旦确认有独显就粘住，绝不因休眠 /
                # 临近 eco 断电时独显瞬时不可见而被降级成纯核显机（2026-10-25
                # 误判事故的同源风险）。只有明确证据（profile 说有，或 eco==1
                # 铁证）才升为 True，永不下调。
                try:
                    prof_hd = bool((getattr(self.hwprof, "profile", None) or {})
                                   .get("has_dgpu", True))
                    if prof_hd or self.gpu_eco.read() == 1:
                        self.gpu_eco.has_dgpu = True
                except Exception:
                    pass
            # 复位 GPU Eco 的「已应用」记忆，让下次巡检重新判定，
            # 不沿用睡眠前的状态（那时可能是断电）
            self.gpu_eco._applied = None
        except Exception as _e:
            self._err("resume.reprobe", _e)

    def pd_tier_policy(self) -> dict:
        """当前供电档位的策略（整机/GPU 预算、是否强制核显）。"""
        try:
            return self.pd.tier_policy() or {}
        except Exception:
            return {}

    def _gpupick_tick(self, st: dict) -> None:
        """核显优先调度（2026-10-10 新增）。

        只做两件事：推进手动试探采样；把「名单命中 / 用户钉住」的前台程序
        写成核显偏好。名单外的程序一个字节都不动 —— 拿用户正在玩的游戏
        赌帧率是越界行为。写注册表是给**下次启动**准备的，运行中的程序不受影响。
        """
        gp = self.gpupick
        try:
            gp.reload_cfg(self.cfg)
        except Exception as _e:
            self._err("gpupick.cfg", _e)
        try:
            from . import hw as _hw
            fg = _hw.foreground()
        except Exception:
            return
        name = (fg or {}).get("process", "")
        if not gp.enabled or not name:
            return
        if getattr(self, "current", None) == "balanced":
            return                      # 系统自带平衡档：一切自动化不干预
        mode, _src, _note, _tier = gp.classify(name)
        # 弱电源档（插电但供电不足）：不管内置名单怎么判，一律走核显。
        # 65W 下让独显跑 3D 必然持续从电池取电，比画质下降严重得多。
        # 注意这只是写「图形首选项」注册表 —— 对**下次启动**生效，运行中
        # 的程序不受影响（事中不碰独显，2026-10-24）。
        try:
            if (self.gpu_intent.get() != "dgpu"
                    and bool(self.pd_tier_policy().get("force_igpu"))
                    and bool(st.get("ac")) and self._igpu_available()):
                mode = "igpu"
        except Exception as _e:
            self._err("gpupick.tier", _e)
        if mode is None:
            return
        path = (fg or {}).get("path", "")
        if path:
            gp.apply_for(path, name)

    def _gp_target(self) -> dict:
        """按钮/试探要作用在哪个程序上。

        关键：用户点面板按钮时，前台窗口**就是面板自己**，而 hw.foreground()
        按设计会把自家人排除（返回空进程名）—— 于是四个按钮点了没反应，
        看起来像"按钮失效"。真实意图显然是"我刚刚在用的那个程序"，所以用
        `_last_fg`（最近一次非本程序的前台窗口）兜底。learner 的档位投票早就
        这么干了，gpupick 这层漏了。
        """
        from .gpupick import pick_target
        try:
            from . import hw as _hw
            fg = _hw.foreground() or {}
        except Exception:
            fg = {}
        try:
            return pick_target(fg, self._last_fg)
        except Exception:
            return {"process": "", "path": "", "pid": 0, "stale": False}

    def gpupick_report(self) -> dict:
        """面板用：整体状态 + 当前前台程序的判定。"""
        try:
            r = self.gpupick.report()
        except Exception:
            r = {"enabled": False}
        t = self._gp_target()
        name, path = t["process"], t["path"]
        try:
            mode, src, note, tier = self.gpupick.classify(name)
        except Exception:
            mode, src, note, tier = None, "", "", 0
        r["current"] = {
            "process": name,
            "path": path,
            "mode": mode,
            "src": src,
            "note": note,
            "tier": tier,
            "managed": bool(path) and path in self.gpupick.data.get("orig", {}),
            # 面板当前台 ⇒ 显示的是"上一个真实前台程序"，UI 要如实说清楚
            "stale": t["stale"],
            # 现在实际在出力的是哪块 GPU（与「下次启动生效」的偏好无关）
            "now": self._gpu_now(),
        }
        # 显式意图 + 共存仲裁（2026-11-28）：面板要能说清「现在谁在管独显」，
        # 以及上次点按钮是真的恢复了硬件，还是只是写了下次启动的偏好。
        try:
            gi = self.gpu_intent.report()
        except Exception:
            gi = {"want": "", "note": "", "restore": ""}
        r["intent"] = gi.get("want", "")
        r["intent_note"] = gi.get("note", "")
        r["intent_restore"] = gi.get("restore", "")
        r["ghelper"] = self._ghelper_check()
        r["eco_suspended"] = bool(self.gpu_eco.suspended)
        return r

    def gpupick_set(self, exe_name, mode) -> dict:
        """手动钉住：igpu / dgpu / None（交回系统）。不给名字就钉当前前台程序。

        用户是在面板上点按钮的，此刻前台就是面板自己 —— 所以名字和路径都从
        `_gp_target()` 拿（它会退到"上一个真实前台程序"），否则按前台取会拿到
        空名字，按钮形同失效。
        """
        try:
            if not self.gpupick.enabled:
                # 2026-10-25 事故：调度被关时按钮仍可见，点击在后端悄悄钉进
                # 注册表、界面却停在「未启用」—— 用户看到的就是「点了没反应」。
                # 明确拒绝并说明，别做半截事。
                self.gpupick._last_note = "核显优先调度未启用（config gpupick_enabled）"
                return self.gpupick_report()
            t = self._gp_target()
            name = exe_name or t["process"]
            if not name:
                self.gpupick._last_note = "没有前台程序可钉"
                return self.gpupick_report()
            if not exe_name and name.lower() == "explorer.exe":
                # _last_fg 兜底抓到桌面外壳：把 explorer 钉到独显 =
                # 资源管理器常驻唤醒独显，纯费电，绝不可能是用户意图。
                self.gpupick._last_note = "目标成了系统外壳，请先切到目标程序再点"
                return self.gpupick_report()
            self.gpupick.set_user(name, mode if mode in ("igpu", "dgpu") else None)
            path = t["path"]
            if path:
                if mode == "igpu":
                    self.gpupick.reg_set(path, 1)
                elif mode == "dgpu":
                    self.gpupick.reg_set(path, 2)
                else:
                    self.gpupick.reg_restore(path)
            else:
                self.gpupick._last_note = ("已记住 %s（拿不到完整路径，"
                                           "注册表偏好下次启动再写）" % name)
            # 2026-11-28：注册表只管「下次启动用哪块 GPU」，管不了硬件有没有电。
            # weak 档会把独显 ACPI 断电，于是「点了独显却起不来」。这里补上
            # 显式意图 + 立即恢复，并把真实回执写进面板，不做半截事。
            want = mode if mode in ("igpu", "dgpu") else ""
            gh = self._ghelper_check()
            self.gpu_eco.suspended = gh
            restore_msg = ""
            if gh:
                note = "GPU 电源由 G-Helper 管理，请在其界面切 Standard/Ultimate"
            elif want == "dgpu":
                try:
                    ok = self.gpu_eco.set(0)
                    restore_msg = ("独显已恢复（回读确认）" if ok
                                   else "独显恢复未确认，详见 error.log")
                except Exception as _e:
                    self._err("gpueco.restore_for_user", _e)
                    restore_msg = "独显恢复失败，详见 error.log"
                note = restore_msg
            elif want == "igpu":
                note = "空闲后自动断电，运行中的程序不受影响"
            else:
                note = "已交回自动判定"
            self.gpu_intent.set(want, note=note, restore=restore_msg)
        except Exception as _e:
            self._err("gpupick.set", _e)
        return self.gpupick_report()

    # ------------------------------------------- 充电上限：「本次充满 / 回养护」
    def charge_limit_set(self, action: str = "full", reason: str = "manual") -> dict:
        """面板按钮入口。full=本次充满 / restore=回养护上限 / clear=只结束意图。

        写入 HKLM 需要管理员，常驻进程没有 ⇒ 被拒时用 ShellExecute(runas) 把
        自己再拉起来一次（弹一次 UAC）。**返回值必须如实区分三种结果**：
        已生效 / 已发起提权（等用户点 UAC）/ 失败，否则面板会给出假反馈。
        """
        care = getattr(self, "care", None)
        if care is None or not getattr(care, "enabled", True):
            return {"ok": False, "msg": "电池养护未启用"}
        try:
            if action == "restore":
                r = care.restore_limit()
                w = r.get("write") or {}
                if w.get("ok"):
                    return {"ok": True, "pending": True,
                            "msg": "已下发养护上限 %d%%，EC 约 15 分钟内生效" % care.target_limit}
                return self._chg_limit_result(w, care, care.target_limit, "回养护")
            if action == "clear":
                care.clear_intent("手动结束充满意图")
                return {"ok": True, "msg": "已结束本次充满"}
            r = care.set_full_intent(reason=reason if reason in (
                "manual", "travel", "calibrate") else "manual")
            w = r.get("write") or {}
            if w.get("ok"):
                return {"ok": True, "pending": True,
                        "msg": "已下发 %d%%，本次允许充满（EC 约 15 分钟内生效）"
                               % care.full_limit}
            return self._chg_limit_result(w, care, care.full_limit, "充满")
        except Exception as e:
            return {"ok": False, "msg": "充电上限操作失败：%r" % (e,)}

    def _chg_limit_result(self, w: dict, care, value: int, what: str) -> dict:
        """写入没成功时：能提权就提请权，不能就让用户去 MyASUS。"""
        if w.get("need_admin"):
            from . import hw as _hwm
            if _hwm.elevate_self("--set-charge-limit %d" % value):
                # 提权子进程写完之后 EC 还要十几分钟才跟上 —— 主进程这里也置成
                # 「待生效」，否则面板会立刻显示成已经切换成功，是假反馈。
                try:
                    care._start_pending(int(value))
                except Exception:
                    pass
                return {"ok": True, "elevating": True, "pending": True,
                        "msg": "已请求管理员权限，请在 UAC 里确认（确认后约 15 分钟生效）"}
            return {"ok": False, "elevating": False,
                    "msg": "提权失败（UAC 被取消？）。也可自己去 MyASUS → 设备设置 → "
                           "电池健康充电 切换"}
        return {"ok": False, "elevating": False,
                "msg": (w.get("reason") or "写入失败") +
                       "。可去 MyASUS → 设备设置 → 电池健康充电 手动切换"}

    def gpupick_restore_all(self) -> dict:
        """一键把所有被本模块改过的条目还原成原值。"""
        try:
            n = self.gpupick.restore_all()
            self.gpupick._last_note = "已还原 %d 个条目" % n
        except Exception:
            pass
        return self.gpupick_report()

    # -------------------------------------------------------- 常驻内存瘦身
    def _trim_tick(self) -> None:
        """定期把常驻进程的工作集压回去（对标 GHelper MemoryHelper.cs）。

        pythonw 长期驻留会攒下碎片/缓存页；SetProcessWorkingSetSize(-1,-1)
        让内核把可回收页换出，工作集立刻回落。15 分钟一次，代价可忽略。
        """
        if not bool(self.cfg.get("gc_trim", True)):
            return
        now = time.time()
        if (now - self._trim_at) < 900.0:
            return
        self._trim_at = now
        try:
            import gc as _gc
            _gc.collect()
        except Exception:
            pass
        try:
            import ctypes as _ct
            k32 = _ct.WinDLL("kernel32", use_last_error=True)
            h = k32.GetCurrentProcess()
            k32.SetProcessWorkingSetSize.argtypes = [_ct.c_void_p, _ct.c_size_t, _ct.c_size_t]
            k32.SetProcessWorkingSetSize.restype = _ct.c_int
            SIZE_T_MAX = (_ct.c_size_t(-1)).value          # (SIZE_T)-1
            k32.SetProcessWorkingSetSize(h, SIZE_T_MAX, SIZE_T_MAX)
        except Exception:
            pass

    def clamshell_report(self) -> dict:
        try:
            r = dict(self.clamshell.report())
            r["line"] = self.clamshell.line()
            return r
        except Exception:
            return {}

    def set_clamshell(self, enabled=None, on_battery=None) -> dict:
        """开关合盖不休眠；关闭时立刻还原（不能等到下一轮巡检）。"""
        if enabled is not None:
            self.cfg["clamshell_enabled"] = bool(enabled)
        if on_battery is not None:
            self.cfg["clamshell_on_battery"] = bool(on_battery)
        self.clamshell.reload_cfg(self.cfg)
        try:
            config.save(self.cfg)
        except Exception:
            pass
        if not self.clamshell.enabled:
            self.clamshell.reset(reason="合盖不休眠已关闭，还原合盖动作")
        else:
            self._clam_at = 0.0                 # 立即重判一次
            try:
                self.clamshell.tick(bool(hw.power_status().get("ac")),
                                    self._scheme_active_ok())
            except Exception:
                pass
        self._emit()
        return {"ok": True, "report": self.clamshell_report()}

    # -------------------------------------------------------- 散热策略
    def _thermal_tick(self) -> None:
        """把散热策略的硬件旋钮同步到自建计划（幂等：目标没变就只读不写）。

        只在自建计划处于活动状态时动手——处于系统「平衡」档时写进去
        要么不生效、要么会把系统计划顶掉，两条都不允许。
        注意：活动计划门控要**自己刷**，不能依赖亮度 tick 先跑
        （亮度通道不可用时 brightness_tick 会提前 return，门控就永远不更新）。
        """
        if getattr(self, "current", None) == "balanced":
            return
        if not self._scheme_active_ok():
            return
        try:
            note = self.thermal.hw_apply()
            if note:
                self._thermal_note = note
        except Exception:
            pass

    def set_thermal_mode(self, mode: str) -> dict:
        """切换散热策略（面板/网页/接口统一入口）。"""
        if not self.thermal.set_mode(mode):
            return {"ok": False, "error": "未知的散热策略"}
        try:
            config.save(self.cfg)
        except Exception:
            pass
        # 切到 auto 会主动还原，切到 quiet/perf 由下一轮 tick 写入
        if self.thermal.mode == "auto":
            try:
                self.thermal.hw_restore()
            except Exception:
                pass
        # 立刻重写一遍档位，让 cpu_cap 封顶生效；硬件旋钮也立即同步
        # （不等下一轮 5 秒巡检，否则面板点了没反应）
        if self.current and self.current != "balanced":
            try:
                self.apply(self.current, reason="散热策略：%s" % self.thermal.label)
            except Exception:
                pass
            try:
                self._thermal_tick()
            except Exception:
                pass
        self._emit()
        return {"ok": True, "mode": self.thermal.mode, "label": self.thermal.label}

    # -------------------------------------------------------- 充放电管理
    def _care_tick(self, st: dict, info: dict) -> None:
        """充放电行为统计 + 充电高热降温。开销：一次字典累加，落盘有节流。

        热负荷代理：本机电池温度不通过 ACPI 暴露（level=2 实测失败），
        用「CPU 热区温度 / 独显温度」的较大值代表机身热负荷。
        """
        if not getattr(self.care, "enabled", True):
            return
        now = time.time()
        dt = (now - self._care_at) if self._care_at else 0.0
        self._care_at = now
        pw = self._power_snap(want_gpu=bool((self.last_battery or {}).get("ac", True)))
        heats = [t for t in (pw.get("cpu_temp"), pw.get("gpu_temp")) if t]
        heat = max(heats) if heats else None
        try:
            self.care.set_context(gaming=(self.current == "gaming"))
            self.care.feed(info, heat, dt)
        except Exception:
            pass

    def _br_reset(self) -> None:
        """亮度控制重新基线（电源切换/切档后调用）"""
        self._br_applied = None
        self._br_user_cap = None
        self._br_dimmed = False
        self._br_base = None

    def forget_scheme_ok(self) -> None:
        """切档/外部改计划后作废「活动计划」缓存（20 s 缓存立即失效）"""
        self._sch_ok_at = 0.0
        self._sch_ok_val = False

    def _scheme_active_ok(self, force: bool = False) -> bool:
        """当前活动电源计划是不是自建计划？

        所有通过 SCHEME_CURRENT 写入的动作（亮度封顶/空闲调暗/充电降温还原）
        都必须先过这一关 —— 否则处于系统「平衡」档时会把值写进系统自带计划，
        违反「系统计划一个字节不改」的硬性约束。
        """
        guid = (self.cfg.get("custom_scheme") or "").lower()
        if not guid:
            return False
        now = time.time()
        if not force and (now - self._sch_ok_at) < 20.0:
            return self._sch_ok_val
        try:
            ok = (pc.active_scheme() or "").lower() == guid
        except Exception:
            ok = False
        self._sch_ok_at = now
        self._sch_ok_val = ok
        return ok

    # -------------------------------------------------------- 亮度优化
    def _br_cap_target(self) -> int:
        cap = int(self.cfg.get("dc_brightness_cap", 45) or 0)
        if self._br_user_cap is not None:
            cap = self._br_user_cap      # 用户手动调过 -> 本次离电尊重用户
        return max(0, min(100, cap))

    def _brightness_tick(self, st: dict) -> None:
        """离电亮度优化（文献：屏幕是离电第一耗电大户，占 20~50%）：
        1) 封顶：DC 亮度不超过 dc_brightness_cap（实测改计划值即时生效）；
        2) 空闲调暗：无输入 idle_dim_after_s 秒后降到 idle_dim_level（全屏/游戏不干预）；
        3) 尊重用户：手动改亮度后本次离电会话以用户值为准，不再强行封顶。
        powercfg 调用只发生在状态切换/低频轮询（约 1 分钟一次），空闲查询零开销。"""
        b = self.bright
        if not getattr(b, "available", False):
            return
        ac = bool(st.get("ac"))
        was = self._br_was_ac
        self._br_was_ac = ac
        if was is not None and was != ac:
            # 电源状态切换：重新基线（apply() 切档重写亮度，这里不冲突）
            self._br_reset()

        # 只在自建计划生效时动作（亮度走 SCHEME_CURRENT 写入；
        # 处于系统「平衡」档时写进去就改了系统计划）
        if not self._scheme_active_ok():
            self._br_reset()
            return

        if ac:
            if self._br_dimmed or self._br_applied is not None:
                # 回到插电：还原当前档位的插电亮度，状态清零
                try:
                    prof = PROFILES.get(self.current or "balanced", {})
                    want = int((prof.get("ac") or {}).get("bright") or 0)
                    if want:
                        b.apply(ac=want, dc=None)
                except Exception:
                    pass
                self._br_reset()
            return

        # ---------------- 离电 ----------------
        gaming = self.current == "gaming"
        dim_enabled = bool(self.cfg.get("idle_dim_enabled", True))
        dim_level = max(0, min(100, int(self.cfg.get("idle_dim_level", 20))))
        dim_after = int(self.cfg.get("idle_dim_after_s", 90))

        fg_full = False
        try:
            fg_full = bool(hw.foreground().get("fullscreen"))
        except Exception:
            pass
        idle = b.idle_seconds()

        # 空闲调暗 / 恢复：退出条件独立判断，避免「关了开关或进了全屏视频后
        # 永远停在调暗亮度」的卡死
        can_dim = dim_enabled and not gaming and not fg_full
        if self._br_dimmed and (not can_dim or idle < 5.0 or self._br_applied is None):
            back = self._br_base if self._br_base is not None else self._br_cap_target()
            if b.apply(dc=back):
                self._br_dimmed = False
                self._br_applied = back
                self._br_base = None
            return
        if (can_dim and not self._br_dimmed and self._br_applied is not None
                and idle >= dim_after):
            self._br_base = self._br_applied
            if b.apply(dc=dim_level):
                self._br_dimmed = True
                self._br_applied = dim_level
            return

        if self._br_dimmed:
            return

        # 封顶与用户覆盖检测：需要读计划值（powercfg /q），控制频率
        self._br_n += 1
        if self._br_applied is not None and (self._br_n % 12):
            return
        if time.time() < self._br_fail_at:
            return                          # 读/写失败后退避，别每轮都起子进程
        _, cur_dc = b.read()
        if cur_dc is None:
            self._br_fail_at = time.time() + 60.0
            return
        if self._br_applied is None:
            target = self._br_cap_target()
            if target > 0:
                if cur_dc > target:
                    if b.apply(dc=target):
                        self._br_applied = target
                    else:
                        self._br_fail_at = time.time() + 60.0
                else:
                    self._br_applied = cur_dc
            else:
                self._br_applied = cur_dc
        elif cur_dc != self._br_applied:
            # 用户在控制中心/快捷键改了亮度 -> 尊重
            self._br_user_cap = cur_dc
            self._br_applied = cur_dc

    def battery_report(self) -> dict:
        b = dict(self.last_battery or {})
        d = dict(self.last_display or {})
        b["display_hz"] = d.get("current_hz")
        b["display_orig_hz"] = d.get("original_hz")
        b["display_available"] = d.get("available_hz") or []
        b["display_changed"] = bool(d.get("changed"))
        b["display_err"] = d.get("err") or ""
        b["top_procs"] = list(self._top_procs)
        b["brightness_applied"] = self._br_applied
        b["brightness_dimmed"] = self._br_dimmed
        b["brightness_cap"] = self._br_cap_target()
        b["care"] = dict(self.care.report(), auto_full=dict(self._auto_full))
        b["care_line"] = self.care.summary_line()
        # 华硕「电池健康充电」上限（只读镜像值，装 MyASUS 后才有）
        b["charge_line"] = self.care.charge_line()
        if not self.cfg.get("battery_eta", True):
            b["eta_minutes"] = None
        return b

    # -------------------------------------------------------- 耗电排行（离电）
    def _top_proc_loop(self) -> None:
        """离电时每 60s 采样一次 CPU 占用前列进程；插电时清空并长眠。"""
        while not getattr(self, "_stop", False):
            try:
                b = self.last_battery or {}
                if b.get("discharging"):
                    self._top_procs = hw.top_cpu_procs(window=3.0, top_n=3)
                    time.sleep(60.0)
                else:
                    if self._top_procs:
                        self._top_procs = []
                    time.sleep(20.0)      # 插电时轻打盹，拔电能较快看到排行
            except Exception:
                time.sleep(20.0)

    def _loop(self) -> None:
        last_exe = None
        while not getattr(self, "_stop", False):
            # 先给个默认值：下面 try 里任何一步抛异常时，末尾的 poll 计算
            # 仍要有 AC 可读，否则 NameError 会把巡检线程直接带走
            on_ac_now = True
            try:
                self.battery_tick()          # 手动档也要跟电源状态走（刷新率/电量）
                # 本轮的 AC 一律用 battery_tick 推进出来的防抖值：以前这里读原始
                # 采样，接触抖动会让 _alloc_tick 判成「离电 → 交还控制权」，
                # 分配器状态（_cur/_probe）被清空，抖动恢复后要重新爬一遍；
                # 离电抖动还会顺手把 NVML 唤醒读独显，正好抵消 GPU Eco。
                st = dict(hw.power_status())
                st["ac"] = self._ac_confirmed(st.get("ac"))
                on_ac_now = st["ac"]
                # 手动锁定的自动过期：必须在这里（自动分支之外）——
                # 手动档下 `_loop` 整段跳过检测，挂在里面就等于永远不执行。
                try:
                    self._manual_tick()
                except Exception as _e:
                    self._err("manual_tick", _e)
                # 离电前自动充满：与档位无关（充电上限是另一条通道）
                try:
                    self.auto_full_tick(on_ac_now)
                except Exception as _e:
                    self._err("auto_full", _e)
                # 重启时被交回自动的手动锁定：说一句，别让档位悄悄变样
                if self._manual_dropped and self.current:
                    self.last_reason = "重新启动，上次手动锁定的「%s」已交回自动" % (
                        PROFILES.get(self._manual_dropped, {}).get("label")
                        or self._manual_dropped)
                    self._manual_dropped = ""
                # 原因文本保鲜：拔电/插电但档位没变时，「插电中/使用电池」要跟着改，
                # 否则会出现「用着电池、原因却写着插电中」的乌龙。
                # 游戏档除外 —— 那里的原因由功耗分配器实时写，别覆盖。
                if (self.current and self.current != "gaming"
                        and time.time() - self._reason_at > 20):
                    self._reason_at = time.time()
                    self.last_reason = build_reason(self._reason_text(),
                                                    self.last_summary or {})
                if self.cfg.get("auto_mode", True) and not self.manual:
                    # 1) 先采样负载（EWMA 平滑 + 持续性判定），拿到 summary 再判定场景
                    procs = hw.list_processes()
                    fg = hw.foreground()
                    if fg.get("process"):
                        self._last_fg = dict(fg)
                    raw = hw.load_sample(procs)
                    # 离电时**绝不读独显**（NVML 会把独显驱动唤醒、破坏 D3 省电）
                    if self.nvml.ready and on_ac_now:
                        try:
                            p = self.nvml.utilization()
                            if p is not None:
                                raw["gpu"] = float(p)
                        except Exception:
                            pass
                    summary = self.tracker.sample(raw.get("cpu"), raw.get("disk"),
                                                  raw.get("net"), raw.get("gpu"))
                    self.last_summary = summary

                    # 2) 场景判定（把负载摘要喂进去，用于重负载保护；
                    #    前台窗口本轮只采这一次，判定/学习/原因共用同一份）
                    target = self.detect(summary, fg=fg)
                    # 沿用本轮开头那份（含防抖 AC）快照，不再重复读一次原始状态
                    exe = (fg.get("process") or "").lower()

                    # 前台程序换人时，给它建一份画像
                    if exe != last_exe:
                        if exe:
                            self.learner.observe(exe, target or "balanced", on_ac_now)
                        last_exe = exe

                    # 3) 切换闸门：连续命中 + 冷却期 + 游戏抢占
                    priority = target == "gaming" and target != self.current
                    ok, why = self.governor.offer(
                        target, self._confirm_needed(target or "balanced"),
                        self.current, priority=priority)
                    self._cand_n = self.governor.hits
                    if ok:
                        self.apply(target, reason=build_reason(
                            self._reason_text(fg), summary, why), fg=fg)

                    # 4) 功耗分配层：游戏档下按温度/瓶颈动态分配 CPU↔GPU 预算
                    self._alloc_tick(st, procs, raw, summary)
                else:
                    last_exe = None
                    self._cand, self._cand_n = None, 0
                    self.governor.reset()
                    self.alloc.reset()
            except Exception as _e:
                self._err("loop", _e)
            # 配置值不可信（面板 POST / 手改 json 都可能塞进字符串）：
            # float("abc") 会在这里抛异常并把**整个巡检线程**带走 —— 程序还在
            # 托盘里、面板还能开，但所有自动保护静默停摆。所以既兜异常又夹范围。
            try:
                poll = float(self.cfg.get("poll_seconds", 5))
            except (TypeError, ValueError):
                poll = 5.0
            poll = min(max(poll, 1.0), 300.0)
            if not on_ac_now:
                poll = max(8.0, poll * 1.6)   # 离电：检测节奏放慢，自身也省电
            time.sleep(poll)

    def _reason_text(self, fg: Optional[dict] = None) -> str:
        """原因行的场景部分。2026-10-08 用户反馈文字重复：
        电量与顶部 chip/电池卡重复、窗口标题与副标题重复 —— 全部精简掉，
        只留「电源状态 · 前台程序（短名）」。"""
        if fg is None:
            fg = hw.foreground()
        st = hw.power_status()
        parts = []
        parts.append("插电中" if st.get("ac") else "使用电池")
        if fg.get("process"):
            # 去掉 .exe 后缀：workbuddy.exe -> workbuddy（面板里更清爽）
            parts.append((fg["process"] or "").rsplit(".", 1)[0])
        return " · ".join(parts)


# 启动时的系统白名单（避免把全屏的开发工具/播放器误判成游戏）
MANUAL_SYSTEM_WHITELIST = [
    "explorer.exe", "dwm.exe", "shellexperiencehost.exe", "searchhost.exe",
    "startmenuexperiencehost.exe", "textinputhost.exe", "ctfmon.exe",
    "applicationframehost.exe", "lockapp.exe", "systemsettings.exe",
    "snmode.exe", "widgetservice.exe", "searchapp.exe", "workspaceaothost.exe",
    "screenclippinghost.exe", "microsoftedgeconfigservicehost.exe",
    "runtimebroker.exe", "wlanext.exe", "audiodg.exe", "conhost.exe",
    "python.exe", "pythonw.exe",
    "windowsinternal.composedshellexperiencehost.exe",
]
