# -*- coding: utf-8 -*-
"""
通用设备电量任务栏挂件 (Windows)
自动读取当前连接到电脑、且能获取电量的外设，并排显示在任务栏上。

电量数据源（多路并行互补，自动去重）：
  1. Windows 系统电池属性全设备扫描（覆盖蓝牙手柄/耳机/鼠标/键盘等）
  2. WinRT BLE GATT Battery Service 主动读取（覆盖带标准 0x180F 电池服务的已连接 BLE 设备）
  3. 罗技 HID++ 电池协议（0x1004 统一电池 / 0x1000 旧电池，覆盖罗技无线鼠标/键盘等）
  4. 罗技 0x51 耳机私有协议（PRO X 2 LIGHTSPEED 等 2.4G 耳机）
  5. XInput 手柄电池接口（Xbox 手柄通过无线适配器/有线连接时的档位电量）
"""
import ctypes
import ctypes.wintypes as w
import json
import math
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import uuid
import winreg
import atexit
import faulthandler
import gc
import traceback as _traceback
from ctypes import POINTER, byref, c_void_p, sizeof, Structure

APP_VERSION = "1.1.4"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if getattr(sys, "frozen", False):
    # 打包成 exe 后写入用户目录，避免安装目录不可写或临时解压目录被清理
    DATA_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "BatteryWidget")
else:
    DATA_DIR = SCRIPT_DIR
os.makedirs(DATA_DIR, exist_ok=True)
APP_DIR = DATA_DIR
CONFIG_PATH = os.path.join(DATA_DIR, "battery_widget_config.json")
DIAG_LOG_PATH = os.path.join(DATA_DIR, "diag.log")
CRASH_LOG_PATH = os.path.join(DATA_DIR, "crash.log")


def diag_log(msg, exc_info=False, stack=False):
    """本地诊断日志：定位无提示退出/卡死根因（自动截断防膨胀，绝不影响主流程）。"""
    try:
        if os.path.exists(DIAG_LOG_PATH) and os.path.getsize(DIAG_LOG_PATH) > 768 * 1024:
            with open(DIAG_LOG_PATH, "rb") as rf:
                rf.seek(-300 * 1024, os.SEEK_END)
                tail = rf.read()
            with open(DIAG_LOG_PATH, "wb") as wf:
                wf.write(tail)
        with open(DIAG_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] pid={os.getpid()} {msg}\n")
            if exc_info:
                f.write("".join(_traceback.format_exc()) + "\n")
            if stack:
                f.write("".join(_traceback.format_stack(limit=18)[:-1]) + "\n")
    except Exception:
        pass
RUN_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "BatteryWidget"


def resource_path(name):
    base = getattr(sys, "_MEIPASS", None) or SCRIPT_DIR
    p = os.path.join(base, name)
    if os.path.exists(p):
        return p
    return os.path.join(SCRIPT_DIR, name)


# ---------------- 内存占用控制 ----------------
_TRIM_READY = False


def trim_working_set(collect=True):
    """把进程里已经不活跃的内存页还给系统，显著降低任务管理器里显示的内存占用。

    挂件长期驻留，Python/tkinter/PIL 的堆只涨不缩；每次刷新后主动回收一次即可，
    代价是下次访问这些页时重新缺页（毫秒级，对 20~60 秒一次的刷新无感）。
    实测 SetProcessWorkingSetSizeEx(-1,-1) 在本机返回 ERROR_INVALID_PARAMETER，
    所以直接用 psapi.EmptyWorkingSet。
    """
    global _TRIM_READY
    try:
        if collect:
            gc.collect()
        if not _TRIM_READY:
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            psapi.EmptyWorkingSet.argtypes = [w.HANDLE]
            psapi.EmptyWorkingSet.restype = w.BOOL
            kernel32.GetCurrentProcess.restype = w.HANDLE
            _TRIM_READY = True
            trim_working_set._api = psapi
        trim_working_set._api.EmptyWorkingSet(kernel32.GetCurrentProcess())
    except Exception:
        pass


def cache_put(cache, key, value, limit=128):
    """带上限的 FIFO 缓存：满了先淘汰最早写入的条目，杜绝图标/电量条缓存无限增长。"""
    if key not in cache and len(cache) >= limit:
        try:
            cache.pop(next(iter(cache)))
        except Exception:
            cache.clear()
    cache[key] = value
    return value

# ---------------- DPI & Win32 ----------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
gdi32.GetPixel.argtypes = [c_void_p, ctypes.c_int, ctypes.c_int]
gdi32.GetPixel.restype = w.DWORD
user32.GetDC.argtypes = [c_void_p]
user32.GetDC.restype = c_void_p
user32.ReleaseDC.argtypes = [c_void_p, c_void_p]
user32.SetWindowPos.argtypes = [w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT]
user32.SetWindowPos.restype = w.BOOL

try:
    user32.SetProcessDpiAwarenessContext(c_void_p(-4))
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040


class RECT(Structure):
    _fields_ = [("left", w.LONG), ("top", w.LONG), ("right", w.LONG), ("bottom", w.LONG)]


class MONITORINFO(Structure):
    _fields_ = [("cbSize", w.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", w.DWORD)]


user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = w.HWND
user32.GetWindowThreadProcessId.argtypes = [w.HWND, POINTER(w.DWORD)]
user32.GetWindowThreadProcessId.restype = w.DWORD
user32.MonitorFromWindow.argtypes = [c_void_p, w.DWORD]
user32.MonitorFromWindow.restype = c_void_p
user32.GetMonitorInfoW.argtypes = [c_void_p, POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = w.BOOL


# ---------------- Config ----------------
DEFAULT_CONFIG = {
    "refresh_sec": 20,
    "auto_refresh": True,    # False 时暂停后台周期扫描，仅手动刷新
    "theme": "auto",          # auto = 跟随 Windows 任务栏深浅色
    "view_mode": "icons",     # icons = 纯透明背景只显示图标, pill = 小胶囊, compact = 极简图标+微电量条
    "manual_pos": None,
    "hidden_names": [],       # 用户取消勾选不显示的设备名称
    "start_with_windows": False,
    "details_style": "list",  # list = 华为设备列表卡片, ring = 华为圆环电量卡片
}


def system_uses_light_taskbar():
    try:
        key = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            val, _ = winreg.QueryValueEx(k, "SystemUsesLightTheme")
            return bool(val)
    except Exception:
        return False


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    candidates = [CONFIG_PATH]
    if not getattr(sys, "frozen", False):
        legacy = os.path.join(SCRIPT_DIR, "battery_widget_config.json")
        if legacy not in candidates:
            candidates.append(legacy)
    for path in candidates:
        try:
            if not os.path.exists(path):
                continue
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, v in data.items():
                    if k in DEFAULT_CONFIG:
                        cfg[k] = v
            # 从旧脚本配置迁移到软件时默认跟随系统主题
            if path != CONFIG_PATH:
                cfg["theme"] = "auto"
            break
        except Exception:
            continue
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def is_autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY) as k:
            val, _ = winreg.QueryValueEx(k, RUN_VALUE_NAME)
            # 允许 pythonw 旧路径或当前 exe 路径
            val_norm = val.strip().strip('"').lower()
            exe_norm = os.path.abspath(sys.executable).lower() if getattr(sys, "frozen", False) else ""
            if exe_norm and exe_norm in val_norm:
                return True
            return val.lower() == autostart_command().lower()
    except Exception:
        return False


def autostart_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    pyw = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = r"D:\python\pythonw.exe"
    return f'"{pyw}" "{os.path.abspath(__file__)}"'


def set_autostart(enable):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enable:
            winreg.SetValueEx(k, RUN_VALUE_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_VALUE_NAME)
            except FileNotFoundError:
                pass


# 跨进程通知：双击桌面快捷方式/再次启动时，唤起已运行实例的详情窗口
SHOW_EVENT_NAME = "Local\\BatteryWidgetShowDetails"
kernel32.CreateEventW.argtypes = [c_void_p, w.BOOL, w.BOOL, w.LPCWSTR]
kernel32.CreateEventW.restype = c_void_p
kernel32.SetEvent.argtypes = [c_void_p]
kernel32.CloseHandle.argtypes = [c_void_p]
kernel32.WaitForSingleObject.argtypes = [c_void_p, w.DWORD]
kernel32.WaitForSingleObject.restype = w.DWORD


def signal_show_details():
    h = kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
    if h:
        kernel32.SetEvent(h)
        kernel32.CloseHandle(h)


# ---------------- PnP / SetupAPI helpers ----------------
setupapi = ctypes.WinDLL("setupapi", use_last_error=True)


class GUID(Structure):
    _fields_ = [("Data1", w.DWORD), ("Data2", w.WORD), ("Data3", w.WORD), ("Data4", ctypes.c_ubyte * 8)]


class SP_DEVINFO_DATA(Structure):
    _fields_ = [("cbSize", w.DWORD), ("ClassGuid", GUID), ("DevInst", w.DWORD), ("Reserved", c_void_p)]


class DEVPROPKEY(Structure):
    _fields_ = [("fmtid", GUID), ("pid", w.ULONG)]


def make_guid(s):
    u = uuid.UUID(s)
    g = GUID()
    g.Data1 = u.time_low
    g.Data2 = u.time_mid
    g.Data3 = u.time_hi_version
    g.Data4[:] = u.bytes[8:]
    return g


setupapi.SetupDiGetClassDevsW.restype = c_void_p
setupapi.SetupDiGetClassDevsW.argtypes = [POINTER(GUID), w.LPCWSTR, w.HWND, w.DWORD]
setupapi.SetupDiEnumDeviceInfo.argtypes = [c_void_p, w.DWORD, POINTER(SP_DEVINFO_DATA)]
setupapi.SetupDiGetDevicePropertyW.argtypes = [
    c_void_p, POINTER(SP_DEVINFO_DATA), POINTER(DEVPROPKEY),
    POINTER(w.DWORD), POINTER(ctypes.c_ubyte), w.ULONG, POINTER(w.ULONG), w.DWORD,
]
setupapi.SetupDiGetDeviceInstanceIdW.argtypes = [c_void_p, POINTER(SP_DEVINFO_DATA), w.LPWSTR, w.DWORD, POINTER(w.DWORD)]
setupapi.SetupDiDestroyDeviceInfoList.argtypes = [c_void_p]

PK_FRIENDLY_NAME = DEVPROPKEY(make_guid("a45c254e-df1c-4efd-8020-67d146a850e0"), 14)
PK_BUS_DESC = DEVPROPKEY(make_guid("540b947e-8b40-45bc-a8a2-6a0b894cbda2"), 4)
PK_CONTAINER_ID = DEVPROPKEY(make_guid("8c7ed206-3f8a-4827-b3ab-ae9e1faefc6c"), 24)
PK_BATT_104 = DEVPROPKEY(make_guid("104ea319-6ee2-4701-bd47-8ddbf425bbe5"), 2)
PK_BATT_670 = DEVPROPKEY(make_guid("670245f9-6e25-4179-85c1-981c33b9d3b7"), 4)

GENERIC_RW = 0xC0000000
FILE_SHARE_RW = 3
OPEN_EXISTING = 3
kernel32.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c_void_p, w.DWORD, w.DWORD, w.HANDLE]
kernel32.CreateFileW.restype = w.HANDLE
kernel32.CloseHandle.argtypes = [w.HANDLE]


class HIDD_ATTRIBUTES(Structure):
    _fields_ = [("Size", w.ULONG), ("VendorID", w.USHORT), ("ProductID", w.USHORT), ("VersionNumber", w.USHORT)]


class HIDP_CAPS(Structure):
    _fields_ = [
        ("Usage", w.USHORT), ("UsagePage", w.USHORT),
        ("InputReportByteLength", w.USHORT), ("OutputReportByteLength", w.USHORT), ("FeatureReportByteLength", w.USHORT),
        ("Reserved", w.USHORT * 17), ("NumberLinkCollectionNodes", w.USHORT),
        ("NumberInputButtonCaps", w.USHORT), ("NumberInputValueCaps", w.USHORT), ("NumberInputDataIndices", w.USHORT),
        ("NumberOutputButtonCaps", w.USHORT), ("NumberOutputValueCaps", w.USHORT), ("NumberOutputDataIndices", w.USHORT),
        ("NumberFeatureButtonCaps", w.USHORT), ("NumberFeatureValueCaps", w.USHORT), ("NumberFeatureDataIndices", w.USHORT),
    ]


hid_dll = ctypes.WinDLL("hid", use_last_error=True)
hid_dll.HidD_GetPreparsedData.argtypes = [w.HANDLE, POINTER(c_void_p)]
hid_dll.HidP_GetCaps.argtypes = [c_void_p, POINTER(HIDP_CAPS)]


def get_output_report_len(path_str):
    """通过 HIDP_GetCaps 获取输出报告长度（含 report id 字节）"""
    handle = kernel32.CreateFileW(path_str, GENERIC_RW, FILE_SHARE_RW, None, OPEN_EXISTING, 0, None)
    if handle in (-1, 0xFFFFFFFFFFFFFFFF, None):
        handle = kernel32.CreateFileW(path_str, 0, FILE_SHARE_RW, None, OPEN_EXISTING, 0, None)
    if handle in (-1, 0xFFFFFFFFFFFFFFFF, None):
        return 0
    try:
        pp = c_void_p()
        if hid_dll.HidD_GetPreparsedData(handle, byref(pp)):
            caps = HIDP_CAPS()
            hid_dll.HidP_GetCaps(pp, byref(caps))
            hid_dll.HidD_FreePreparsedData(pp)
            return int(caps.OutputReportByteLength)
    except Exception:
        pass
    finally:
        kernel32.CloseHandle(handle)
    return 0


def guess_kind(text):
    t = (text or "").lower()
    if re.search(r"(mouse|鼠标|trackball|mx master|mx anywhere|g pro|superlight|g502|g304|g102|basilisk|viper|deathadder)", t):
        return "mouse"
    if re.search(r"(keyboard|键盘|keychron|mx keys|k70|k95|g915|g913|g915| apex | huntsman|blackwidow)", t):
        return "keyboard"
    if re.search(r"(controller|xbox|dualshock|dualsense|gamepad|手柄|joy-con|switch pro|8bitdo|bt5.1 mouse)", t):
        if "mouse" in t:
            return "mouse"
        return "gamepad"
    if re.search(r"(headphone|headset|earbud|airpod|beats|ikf|edifier|漫步者|花再|耳机|耳麦|buds|cloud|arctis|inzone|lightSpeed|sound|audio)", t):
        return "headset"
    if re.search(r"(watch|band|手环|手表|gt[ _-]?\d|watch gt)", t):
        return "watch"
    if re.search(r"(phone|iphone|手机|pura|mate\s?\d|redmi|honor|magic\s?\d)", t):
        return "phone"
    return "device"


def clean_bt_name(name):
    if not name:
        return name
    s = re.sub(r"\s*(Hands-Free|Avrcp 传输|AVRCP Transport|LE|Stereo|耳机)\s*", " ", name, flags=re.IGNORECASE)
    s = re.sub(r"\s{2,}", " ", s).strip()
    # 去掉句首残留的“耳机 (”包裹
    m = re.match(r"^耳机\s*\((.+)\)$", name)
    if m:
        inner = m.group(1)
        inner = re.sub(r"\s*Hands-Free\s*", "", inner, flags=re.IGNORECASE).strip()
        return inner
    return s or name


# ---------------- Source 1: Windows battery properties (all present nodes) ----------------
# 采集过程的旁路信息（避免为判断蓝牙设备是否存在而重复枚举 PnP 节点）
_SCAN_META = {"bt_nodes": 0}


def _read_prop_str(h, di, key):
    buf = ctypes.create_string_buffer(520)
    size = w.ULONG(0)
    if setupapi.SetupDiGetDevicePropertyW(c_void_p(h), byref(di), byref(key), None, buf, 520, byref(size), 0):
        try:
            return ctypes.wstring_at(ctypes.addressof(buf))
        except Exception:
            return ""
    return ""


def collect_bt_props():
    """遍历所有在线 PnP 节点查系统电池电量属性，按物理容器去重"""
    found = []
    _SCAN_META["bt_nodes"] = 0
    h = setupapi.SetupDiGetClassDevsW(None, None, None, 2 | 4)
    if not h or h == c_void_p(-1).value:
        return found
    try:
        di = SP_DEVINFO_DATA()
        di.cbSize = sizeof(SP_DEVINFO_DATA)
        i = 0
        while setupapi.SetupDiEnumDeviceInfo(c_void_p(h), i, byref(di)):
            i += 1
            idbuf = ctypes.create_unicode_buffer(300)
            if not setupapi.SetupDiGetDeviceInstanceIdW(c_void_p(h), byref(di), idbuf, 300, None):
                continue
            iid = idbuf.value
            iid_up = iid.upper()
            # 统计当前在线的蓝牙节点数：没有任何蓝牙设备时直接跳过 WinRT GATT 读取，
            # 避免白白加载 asyncio + winrt（实测常驻约 5.5MB 内存）
            if iid_up.startswith(("BTHENUM\\", "BTHLE\\", "BTHLEDEVICE\\")):
                _SCAN_META["bt_nodes"] += 1
            # 跳过笔记本自身电池/电源/无线电节点
            if iid_up.startswith(("BATTERY\\", "ACPI\\", "SWD\\RADIO\\", "HTREE\\")):
                continue

            percent = None
            for key in (PK_BATT_104, PK_BATT_670):
                b2 = (ctypes.c_ubyte * 16)()
                pt = w.DWORD(0)
                size = w.ULONG(0)
                ok = setupapi.SetupDiGetDevicePropertyW(
                    c_void_p(h), byref(di), byref(key), byref(pt), b2, 16, byref(size), 0
                )
                if ok and size.value >= 1 and 0 < b2[0] <= 100:
                    percent = int(b2[0])
                    break
            if percent is None:
                continue

            # 限制为外设类型节点（蓝牙、HID、USB、音频、游戏外设等）
            kind_hint = guess_kind(iid) if "HID" in iid_up or "USB" in iid_up else None
            name = _read_prop_str(h, di, PK_FRIENDLY_NAME)
            bus = _read_prop_str(h, di, PK_BUS_DESC)

            # 只保留看起来像外设/蓝牙的节点，避免误抓硬盘/主板等非电池属性
            is_peripheral = any(p in iid_up for p in ("BTHENUM\\", "BTHLE\\", "BTHLEDEVICE\\", "HID\\", "USB\\", "SWD\\MMDEVAPI\\", "XUSB"))
            if not is_peripheral and guess_kind(name) == "device" and guess_kind(bus) == "device":
                continue

            best_name = clean_bt_name(name) or bus or clean_bt_name(bus) or name or "蓝牙设备"
            # 若名字带 Avrcp 等通用后缀且 bus 更具体，优先 bus
            if bus and ("avrcp" in best_name.lower() or "hands-free" in best_name.lower()) and bus.lower() not in best_name.lower():
                if len(bus) >= 4 and "hid" not in bus.lower():
                    best_name = clean_bt_name(bus)

            cid_buf = (ctypes.c_ubyte * 16)()
            csz = w.ULONG(0)
            ctype = w.DWORD(0)
            cid = ""
            if setupapi.SetupDiGetDevicePropertyW(c_void_p(h), byref(di), byref(PK_CONTAINER_ID), byref(ctype), cid_buf, 16, byref(csz), 0):
                cid = bytes(bytearray(cid_buf[:16])).hex()

            # 蓝牙地址（若 InstanceId 中带 12 位 MAC）
            mac_m = re.search(r"DEV_([0-9A-F]{12})", iid_up)
            mac = mac_m.group(1) if mac_m else ""

            disp_kind = guess_kind(best_name)
            if disp_kind == "device":
                disp_kind = guess_kind(bus) if bus else (kind_hint or "device")
            if disp_kind == "gamepad" and "mouse" in best_name.lower():
                disp_kind = "mouse"

            dedup_key = cid or mac or best_name
            found.append({
                "dedup_key": dedup_key,
                "mac": mac,
                "name": best_name,
                "kind": disp_kind,
                "level": percent,
                "charging": False,
                "approx": False,
                "source": "系统电池属性",
            })
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(c_void_p(h))

    # 按 dedup_key 去重，保留名字更干净的（短的优先，避免带一堆后缀）
    by_key = {}
    for item in found:
        k = item["dedup_key"]
        if k not in by_key or len(item["name"]) < len(by_key[k]["name"]):
            by_key[k] = item
    return list(by_key.values())


# ---------------- Source 2: WinRT BLE GATT active read (connected BLE devices) ----------------
def collect_ble_gatt():
    out = []
    try:
        import asyncio
        import winrt.windows.devices.bluetooth as bt
        import winrt.windows.devices.bluetooth.genericattributeprofile as gatt
        import winrt.windows.devices.enumeration as de
        import winrt.windows.storage.streams as streams

        batt_uuid = uuid.UUID("0000180f-0000-1000-8000-00805f9b34fb")
        lvl_uuid = uuid.UUID("00002a19-0000-1000-8000-00805f9b34fb")

        async def run():
            try:
                selector = bt.BluetoothLEDevice.get_device_selector()
                infos = await de.DeviceInformation.find_all_async_aqs_filter(selector)
            except Exception:
                return
            for info in infos:
                dev = None
                try:
                    dev = await bt.BluetoothLEDevice.from_id_async(info.id)
                    if not dev or dev.connection_status != bt.BluetoothConnectionStatus.CONNECTED:
                        continue
                    name = dev.name or "BLE 设备"
                    mac = f"{dev.bluetooth_address:012X}"
                    sr = await dev.get_gatt_services_for_uuid_async(batt_uuid)
                    if sr.status == gatt.GattCommunicationStatus.SUCCESS:
                        for svc in sr.services:
                            cr = await svc.get_characteristics_for_uuid_async(lvl_uuid)
                            if cr.status == gatt.GattCommunicationStatus.SUCCESS:
                                for ch in cr.characteristics:
                                    vr = await ch.read_value_async()
                                    if vr.status == gatt.GattCommunicationStatus.SUCCESS:
                                        reader = streams.DataReader.from_buffer(vr.value)
                                        lvl = int(reader.read_byte())
                                        if 0 <= lvl <= 100:
                                            out.append({
                                                "dedup_key": "ble_" + mac,
                                                "mac": mac,
                                                "name": clean_bt_name(name),
                                                "kind": guess_kind(name),
                                                "level": lvl,
                                                "charging": False,
                                                "approx": False,
                                                "source": "BLE GATT 电池服务",
                                            })
                except Exception:
                    continue
                finally:
                    if dev is not None:
                        try:
                            dev.close()
                        except Exception:
                            pass

        asyncio.run(run())
    except Exception:
        pass
    return out


# ---------------- Source 3 & 4: Logitech HID++ and 0x51 ----------------
def _flush_input(h):
    try:
        h.set_nonblocking(True)
        for _ in range(32):
            r = h.read(80)
            if not r:
                break
    except Exception:
        pass
    finally:
        try:
            h.set_nonblocking(False)
        except Exception:
            pass


def _hid_transact(h, buf, dev_idx, match_fidx, sw_id, timeout_s=1.0):
    _flush_input(h)
    try:
        wn = h.write(bytes(buf))
    except Exception:
        return None
    if wn != len(buf):
        return None
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            r = h.read(80, timeout_ms=50)
        except Exception:
            return None
        if not r or len(r) < 5:
            continue
        r = list(r)
        # Windows hidapi: r[0]=report id (0x10/0x11), r[1]=devIdx, r[2]=featIdx, r[3]=subcmd|swId
        if r[0] not in (0x10, 0x11) or r[1] != dev_idx:
            continue
        # 错误回复: 11 <dev> FF <orig_fidx> <orig_subcmd> ...
        if r[2] == 0xFF and len(r) >= 5:
            if r[3] == match_fidx and (r[4] & 0x0F) == sw_id:
                return None
            continue
        if r[2] == match_fidx and (r[3] & 0x0F) == sw_id:
            return bytes(r)
    return None


def _parse_batt_reply(r, fidx):
    if not r or len(r) < 7 or r[2] != fidx:
        return None
    level = r[4]
    st = r[6]
    if 0 <= level <= 100:
        return level, st in (1, 2, 3, 4)
    return None


class LogitechEngine:
    def __init__(self):
        self.hidpp_cache = []    # list of dict {path, dev_idx, fidx, use_func1, kind, name, fails}
        self.headset_cache = None

    def read_all(self):
        headsets = []
        others = []
        try:
            import hid
        except Exception:
            return headsets, others

        # A) 罗技 0x51 耳机（0xFFA0 接口，64 字节，报告 ID 0x51）
        hs_paths = [d["path"] for d in hid.enumerate(0x046D) if d["usage_page"] == 0xFFA0]
        paths_try = []
        if self.headset_cache and self.headset_cache in hs_paths:
            paths_try.append(self.headset_cache)
        for p in hs_paths:
            if p not in paths_try:
                paths_try.append(p)

        for p in paths_try:
            h = hid.device()
            try:
                h.open_path(p)
                res = self._read_51_battery(h)
                if res:
                    self.headset_cache = p
                    headsets.append({
                        "name": res[2], "kind": "headset", "level": res[0],
                        "charging": res[1], "approx": False, "source": "罗技耳机协议",
                    })
                    break
            except Exception:
                pass
            finally:
                try:
                    h.close()
                except Exception:
                    pass

        # B) 通用罗技 HID++ 电池设备（鼠标、键盘等）
        still_valid = []
        need_scan = not self.hidpp_cache
        for c in self.hidpp_cache:
            res = self._read_hidpp_at(c)
            if res:
                c["fails"] = 0
                still_valid.append(c)
                others.append(res)
            else:
                c["fails"] = c.get("fails", 0) + 1
                if c["fails"] <= 1:
                    # 单次抖动不立即隐藏，保留缓存继续观察（但不显示本次旧数据，避免误报关机设备）
                    still_valid.append(c)
                elif c["fails"] <= 3:
                    still_valid.append(c)
                    need_scan = True
                else:
                    need_scan = True
        self.hidpp_cache = still_valid

        # 定期或在缓存失效时做一次扫描（后台线程执行，不卡 UI）
        now = time.time()
        last_scan = getattr(self, "_last_scan_ts", 0)
        if need_scan and (now - last_scan > 8):
            self._last_scan_ts = now
            scanned = self._scan_hidpp_devices(hid)
            # 合并缓存：新扫到的更新/替换，旧缓存中已有且未在扫描列表的保留观察
            merged = {}
            for c in self.hidpp_cache:
                merged[(c["path"], c["dev_idx"])] = c
            for c in scanned:
                c["fails"] = 0
                merged[(c["path"], c["dev_idx"])] = c
            self.hidpp_cache = list(merged.values())
            for c in scanned:
                if "last_level" in c and not any(o["name"] == c["name"] for o in others):
                    others.append({
                        "name": c["name"], "kind": c["kind"], "level": c["last_level"],
                        "charging": c["last_charging"], "approx": False, "source": "罗技 HID++ 协议",
                    })

        return headsets, others

    def _read_51_battery(self, h):
        req = bytearray(64)
        req[0] = 0x51
        req[1] = 0x08
        req[3] = 0x03
        req[4] = 0x1A
        req[6] = 0x03
        req[8] = 0x04
        req[9] = 0x0A
        if h.write(bytes(req)) != 64:
            return None
        deadline = time.time() + 0.6
        while time.time() < deadline:
            r = h.read(80, timeout_ms=80)
            if not r:
                continue
            r = list(r)
            if len(r) >= 7 and r[0] == 0x51 and r[1] == 0x05 and r[6] == 0x00:
                return None
            if len(r) >= 13 and r[0] == 0x51 and r[1] == 0x0B and r[8] == 0x04:
                level = r[10]
                if 0 <= level <= 100:
                    return level, r[12] == 0x02, "PRO X 2 LIGHTSPEED"
        return None

    def _make_pkt(self, length, dev_idx, fidx, func, sw_id, params=b""):
        b = bytearray(length)
        b[0] = 0x11 if length >= 20 else 0x10
        b[1] = dev_idx
        b[2] = fidx
        b[3] = ((func & 0x0F) << 4) | (sw_id & 0x0F)
        b[4:4 + len(params)] = params
        return b

    def _find_feature(self, h, length, dev_idx, fid, sw_id=7, timeout_s=0.9):
        p = bytes([fid >> 8, fid & 0xFF])
        r = _hid_transact(h, self._make_pkt(length, dev_idx, 0, 0, sw_id, p), dev_idx, 0, sw_id, timeout_s=timeout_s)
        if r and len(r) >= 6 and r[2] == 0:
            fidx = r[4]
            return fidx if fidx != 0 else None
        return None

    def _batt_call(self, h, length, dev_idx, fidx, use_func1, sw_id=7, timeout_s=0.9):
        func = 1 if use_func1 else 0
        r = _hid_transact(h, self._make_pkt(length, dev_idx, fidx, func, sw_id), dev_idx, fidx, sw_id, timeout_s=timeout_s)
        return _parse_batt_reply(r, fidx)

    def _read_hidpp_at(self, c):
        import hid
        h = hid.device()
        try:
            h.open_path(c["path"])
            rb = self._batt_call(h, c["length"], c["dev_idx"], c["fidx"], c["use_func1"], timeout_s=0.8)
            if rb is None:
                return None
            return {
                "name": c["name"], "kind": c["kind"], "level": rb[0],
                "charging": rb[1], "approx": False, "source": "罗技 HID++ 协议",
            }
        except Exception:
            return None
        finally:
            try:
                h.close()
            except Exception:
                pass

    def _scan_hidpp_devices(self, hid):
        found = []
        seen_devs = set()  # 防止同一接收器的多个接口重复报告同一设备
        # 先枚举所有 VID_046D 设备
        all_devs = hid.enumerate(0x046D)
        by_iface = {}
        for d in all_devs:
            # 跳过耳机专用 0xFFA0/0xFF13 与标准 HID 鼠标键盘/消费控制接口
            up = d["usage_page"]
            if up < 0xFF00 or up in (0xFFA0, 0xFF13, 0xFFC0, 0xFFC1, 0xFFC2):
                continue
            if d["product_id"] == 0x0AF7:
                continue  # 耳机已由 0x51 协议处理
            if d["path"] not in by_iface:
                by_iface[d["path"]] = d

        found_pids = set()
        for path, d in by_iface.items():
            if d["product_id"] in found_pids:
                continue  # 该接收器已找到电池设备，不再空等其余接口
            length = get_output_report_len(path.decode() if isinstance(path, bytes) else path)
            if length not in (20, 7):
                continue
            # 跳过非 20 字节的接口（缩短扫描时间，罗技 2.4G 鼠标/键盘接收器均为 20B 长报告）
            if length != 20:
                continue
            h = hid.device()
            try:
                h.open_path(path)
            except Exception:
                continue
            try:
                for dev_idx in (0x01, 0xFF, 0x02, 0x03):
                    dev_key = (d["product_id"], dev_idx)
                    if dev_key in seen_devs:
                        continue
                    # 优先 Unified Battery 0x1004 (func1)，其次 0x1000 (func0)
                    fidx = self._find_feature(h, length, dev_idx, 0x1004, sw_id=7)
                    use_f1 = True
                    if not fidx and dev_idx in (0x01, 0xFF):
                        fidx = self._find_feature(h, length, dev_idx, 0x1000, sw_id=7)
                        use_f1 = False
                    if fidx:
                        rb = self._batt_call(h, length, dev_idx, fidx, use_f1, sw_id=7)
                        if rb is not None and 0 < rb[0] <= 100:
                            seen_devs.add(dev_key)
                            prod = d.get("product_string") or ""
                            kind = guess_kind(prod)
                            if kind == "device":
                                kind = "mouse" if up == 0xFF00 else "device"
                            # 名字优化：若 product_string 是 Receiver 之类的通用词，用友好中文名
                            pname = prod.strip()
                            if not pname or "receiver" in pname.lower() or "dongle" in pname.lower():
                                base = {0xC547: "罗技无线鼠标", 0xC539: "罗技无线鼠标", 0xC539: "罗技无线鼠标"}.get(d["product_id"], "罗技无线设备")
                                name = f"{base}({dev_idx})" if dev_idx not in (1, 0xFF) else base
                            else:
                                name = pname
                            found.append({
                                "path": path, "dev_idx": dev_idx, "fidx": fidx,
                                "use_func1": use_f1, "length": length,
                                "kind": kind, "name": name,
                                "last_level": rb[0], "last_charging": rb[1],
                            })
                            found_pids.add(d["product_id"])
                            break  # 单个接口找到有效电池设备后不再重复扫其它槽位
            except Exception:
                pass
            finally:
                try:
                    h.close()
                except Exception:
                    pass
        return found


# ---------------- Source 5: XInput gamepads ----------------
class _XInputBattery(ctypes.Structure):
    _fields_ = [("BatteryType", ctypes.c_ubyte), ("BatteryLevel", ctypes.c_ubyte)]


def collect_xinput():
    out = []
    xi = None
    for dllname in ("xinput1_4.dll", "xinput9_1_0.dll"):
        try:
            xi = ctypes.WinDLL(dllname)
            break
        except OSError:
            continue
    if xi is None:
        return out
    approx_map = {0: 5, 1: 25, 2: 55, 3: 100}
    for idx in range(4):
        try:
            b = _XInputBattery()
            ret = xi.XInputGetBatteryInformation(ctypes.c_ulong(idx), ctypes.c_ubyte(0), byref(b))
            if ret != 0:
                continue
            # BatteryType: 0=断开, 1=有线(USB充电), 2=碱性, 3=镍氢, 255=未知
            if b.BatteryType == 0:
                continue
            charging = (b.BatteryType == 1)
            lvl = approx_map.get(b.BatteryLevel, 50)
            out.append({
                "name": f"Xbox 手柄 {idx + 1}",
                "kind": "gamepad",
                "level": lvl,
                "charging": charging,
                "approx": True,
                "source": "XInput 手柄接口（档位估算）",
            })
        except Exception:
            continue
    return out


# ---------------- Orchestrator & dedup ----------------
KIND_ORDER = {"headset": 0, "mouse": 1, "keyboard": 2, "gamepad": 3, "device": 4}


def collect_all(logi_engine):
    headsets_l, others_l = logi_engine.read_all()
    candidates = []
    for it in headsets_l + others_l:
        it["id"] = f"hid_{it['kind']}_{it['name']}"
        it["key"] = f"hid|{it['kind']}|{it['name']}"
        candidates.append(it)

    bt_props = collect_bt_props()
    # 没有任何在线蓝牙节点时不做 WinRT GATT 读取：不加载 asyncio/winrt，省约 5.5MB 常驻内存
    gatt_items = collect_ble_gatt() if _SCAN_META.get("bt_nodes") else [] 

    # GATT 与属性合并：同蓝牙地址（MAC）匹配则合并
    merged_bt = list(bt_props)
    for g in gatt_items:
        matched = False
        if g.get("mac"):
            for item in merged_bt:
                if item.get("mac") and item["mac"] == g["mac"]:
                    item["level"] = g["level"]
                    item["source"] = item["source"] + " + BLE GATT"
                    if item["kind"] == "device" and g["kind"] != "device":
                        item["kind"] = g["kind"]
                    matched = True
                    break
        if not matched:
            merged_bt.append(g)

    for it in merged_bt:
        it["id"] = f"bt_{it['dedup_key']}"
        it["key"] = f"bt|{it['dedup_key']}"
        candidates.append(it)

    for x in collect_xinput():
        # 如果属性里已经有 Xbox 手柄在线，不重复添加
        if any(c["kind"] == "gamepad" and "xbox" in c["name"].lower() for c in candidates):
            continue
        x["id"] = f"xi_{x['name']}"
        x["key"] = f"xi|{x['name']}"
        candidates.append(x)

    # 全局同 key 去重 + 排序
    uniq = {}
    for c in candidates:
        if c["key"] not in uniq:
            uniq[c["key"]] = c
    items = sorted(uniq.values(), key=lambda d: (KIND_ORDER.get(d["kind"], 9), d["name"]))
    return items


# ---------------- Drawing helpers ----------------
def create_round_rect(canvas, x1, y1, x2, y2, r=6, **kwargs):
    points = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, **kwargs)


# ---------------- High-DPI supersampled icon helpers ----------------
def _rgba(hex_col, alpha=255):
    h = hex_col.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), alpha)


def _pil_round_line(d, pts, fill, width):
    w_int = max(1, int(round(width)))
    xy = [(float(x), float(y)) for x, y in pts]
    if len(xy) >= 2:
        d.line(xy, fill=fill, width=w_int, joint="curve")
    r = w_int / 2.0
    for x, y in xy:
        d.ellipse([x - r, y - r, x + r, y + r], fill=fill)


def _blend_hex(hex1, hex2, t):
    t = max(0.0, min(1.0, t))
    a, b = _rgba(hex1), _rgba(hex2)
    c = tuple(int(round(a[i] * (1 - t) + b[i] * t)) for i in range(3))
    return "#%02x%02x%02x" % c


def _render_device_icon(kind, px, color_hex, out_px=None):
    """鸿蒙风格清爽设备剪影：均匀圆润笔画 + 利落负空间细节，小尺寸边缘干净不臃肿。"""
    from PIL import Image, ImageDraw
    S = int(px * 10)  # 10x 超采样
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)  # 默认替换模式：alpha=0 的镂空可直接擦除像素
    u = S / 24.0
    col = _rgba(color_hex)
    cut = (0, 0, 0, 0)

    def rr(box, rad, fill=None, outline=None, width=1):
        b = [v * u for v in box]
        d.rounded_rectangle(
            b, radius=rad * u, fill=fill, outline=outline,
            width=max(1, int(round(width * u))),
        )

    def dot(cx, cy, r, fill):
        d.ellipse([(cx - r) * u, (cy - r) * u, (cx + r) * u, (cy + r) * u], fill=fill)

    if kind == "headset":
        # 纤细头梁弧线（带圆头端点）+ 修长圆润耳罩
        d.arc([3.8 * u, 2.3 * u, 20.2 * u, 18.7 * u], start=180, end=360,
              fill=col, width=max(2, int(round(2.15 * u))))
        rr([2.5, 10.6, 6.9, 20.0], 2.05, fill=col)
        rr([17.1, 10.6, 21.5, 20.0], 2.05, fill=col)
    elif kind == "mouse":
        rr([6.8, 2.3, 17.2, 21.7], 5.2, fill=col)
        rr([10.85, 5.2, 13.15, 9.3], 1.1, fill=cut)
        rr([11.5, 9.4, 12.5, 12.4], 0.35, fill=cut)
    elif kind == "keyboard":
        rr([2.4, 5.2, 21.6, 18.8], 3.0, fill=col)
        for xx in (4.65, 8.85, 13.05, 17.25):
            rr([xx, 7.5, xx + 2.2, 9.9], 0.4, fill=cut)
        rr([7.0, 11.8, 17.0, 13.8], 0.5, fill=cut)
    elif kind == "gamepad":
        # 饱满圆润的斜握把 + 主机身
        lw = max(2, int(round(5.0 * u)))
        for p0, p1 in (((6.2, 12.2), (4.7, 18.2)), ((17.8, 12.2), (19.3, 18.2))):
            d.line([(p0[0] * u, p0[1] * u), (p1[0] * u, p1[1] * u)], fill=col, width=lw)
            dot(p1[0], p1[1], 2.5, col)
        rr([2.4, 6.0, 21.6, 15.6], 4.4, fill=col)
        # 十字键与动作键镂空
        rr([6.2, 10.2, 10.0, 11.6], 0.35, fill=cut)
        rr([7.4, 9.0, 8.8, 12.8], 0.35, fill=cut)
        dot(16.2, 9.9, 0.95, cut)
        dot(18.0, 11.6, 0.95, cut)
    elif kind == "phone":
        rr([5.6, 1.8, 18.4, 22.2], 3.4, fill=col)
        rr([9.6, 4.1, 14.4, 5.2], 0.55, fill=cut)
        rr([9.8, 19.2, 14.2, 20.2], 0.5, fill=cut)
    elif kind == "watch":
        rr([8.4, 1.4, 15.6, 22.6], 1.8, fill=col)
        rr([5.2, 5.6, 18.8, 18.4], 3.4, fill=col)
        rr([18.2, 9.2, 20.2, 12.4], 0.7, fill=col)
        rr([7.4, 7.8, 16.6, 16.2], 2.0, fill=cut)
    else:
        # 通用智能设备：圆润竖向机身 + 顶部细灯带 + 底部指示灯点
        rr([5.6, 2.6, 18.4, 21.4], 4.0, fill=col)
        rr([8.8, 6.0, 15.2, 7.1], 0.55, fill=cut)
        dot(12.0, 16.8, 1.1, cut)

    target = int(out_px) if out_px else int(px)
    return im.resize((target, target), Image.LANCZOS)


def _render_bolt_icon(px, color_hex="#F5C542"):
    from PIL import Image, ImageDraw
    S = int(px * 8)
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    pts = [(0.58, 0.06), (0.20, 0.54), (0.46, 0.54), (0.36, 0.94), (0.80, 0.44), (0.53, 0.44)]
    d.polygon([(x * S, y * S) for x, y in pts], fill=_rgba(color_hex))
    return im.resize((px, px), Image.LANCZOS)


def _render_charge_badge(px, halo_hex, badge_hex="#3BD98C"):
    """充电徽章：薄荷绿圆底 + 白色闪电 + 一圈与背景同色(透明键色)的隔离环。"""
    from PIL import Image, ImageDraw
    S = int(px * 8)
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    m = S * 0.5
    r_halo = S * 0.50
    r_in = S * 0.39
    d.ellipse([m - r_halo, m - r_halo, m + r_halo, m + r_halo], fill=_rgba(halo_hex))
    d.ellipse([m - r_in, m - r_in, m + r_in, m + r_in], fill=_rgba(badge_hex))
    pts = [(0.56, 0.27), (0.33, 0.53), (0.47, 0.53), (0.42, 0.73), (0.68, 0.45), (0.53, 0.45)]
    d.polygon([(x * S, y * S) for x, y in pts], fill=(255, 255, 255, 255))
    return im.resize((px, px), Image.LANCZOS)


def _render_pill_bg(w_px, h_px, fill_hex, outline_hex, radius=13):
    from PIL import Image, ImageDraw
    s = 4
    W, H = int(w_px * s), int(h_px * s)
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle(
        [0.5 * s, 0.5 * s, W - 0.5 * s, H - 0.5 * s],
        radius=radius * s, fill=_rgba(fill_hex), outline=_rgba(outline_hex), width=1 * s,
    )
    return im.resize((int(w_px), int(h_px)), Image.LANCZOS)


def _render_round_rect(w_px, h_px, fill_hex, outline_hex=None, radius=10):
    from PIL import Image, ImageDraw
    s = 4
    W, H = max(1, int(round(w_px))), max(1, int(round(h_px)))
    im = Image.new("RGBA", (W * s, H * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    inset = 0.5 * s if outline_hex else 0
    d.rounded_rectangle(
        [inset, inset, W * s - inset, H * s - inset],
        radius=radius * s, fill=_rgba(fill_hex),
        outline=_rgba(outline_hex) if outline_hex else None, width=1 * s,
    )
    return im.resize((W, H), Image.LANCZOS)


def _render_progress_bar(w_px, h_px, pct, fill_hex, track_hex):
    """圆角进度条，颜色带轻微纵向渐变光泽。"""
    from PIL import Image, ImageDraw
    s = 4
    W, H = int(round(w_px)), int(round(h_px))
    im = Image.new("RGBA", (W * s, H * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    r = H * s / 2.0
    d.rounded_rectangle([0, 0, W * s - 1, H * s - 1], radius=r, fill=_rgba(track_hex))
    pct = max(0.0, min(100.0, float(pct or 0)))
    fw = int(round(W * s * pct / 100.0))
    if fw > 0:
        fw = max(fw, int(H * s))
        d.rounded_rectangle([0, 0, fw - 1, H * s - 1], radius=r, fill=_rgba(fill_hex))
        # 顶部一条柔和高光，让色条更通透
        hl = Image.new("RGBA", (W * s, H * s), (0, 0, 0, 0))
        hd = ImageDraw.Draw(hl)
        hd.rounded_rectangle([1, 1, fw - 2, int(H * s * 0.46)], radius=r * 0.8, fill=(255, 255, 255, 34))
        im = Image.alpha_composite(im, hl)
    return im.resize((W, H), Image.LANCZOS)


def _render_switch(w_px, h_px, on_hex, off_hex, is_on):
    from PIL import Image, ImageDraw
    s = 4
    W, H = int(w_px), int(h_px)
    im = Image.new("RGBA", (W * s, H * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    r = H * s / 2.0
    d.rounded_rectangle([0, 0, W * s - 1, H * s - 1], radius=r, fill=_rgba(on_hex if is_on else off_hex))
    pad = 2.5 * s
    d_knob = H * s - 2 * pad
    cx = (W * s - pad - d_knob / 2.0) if is_on else (pad + d_knob / 2.0)
    kr = d_knob / 2.0
    d.ellipse([cx - kr, H * s / 2.0 - kr, cx + kr, H * s / 2.0 + kr], fill=(255, 255, 255, 255), outline=(0, 0, 0, 40) if not is_on else None, width=max(1, int(s * 0.6)))
    return im.resize((W, H), Image.LANCZOS)


def _render_hw_battery(w_px, h_px, pct, fill_hex, outline_hex="#2E3136"):
    """华为卡片右侧的小电池图标：深色圆角描边 + 内部左侧绿色实填 + 右侧正极小凸头。"""
    from PIL import Image, ImageDraw
    s = 6
    W, H = int(round(w_px)), int(round(h_px))
    im = Image.new("RGBA", (W * s, H * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    bw = W * s * 0.86  # 电池主体宽度（右侧留给凸头）
    lw = max(2, int(round(1.15 * s)))
    rad = 3.2 * s
    d.rounded_rectangle(
        [lw / 2, lw / 2, bw - lw / 2, H * s - lw / 2],
        radius=rad, fill=(255, 255, 255, 255), outline=_rgba(outline_hex), width=lw,
    )
    # 右侧正极凸头
    nub_h = H * s * 0.40
    d.rounded_rectangle(
        [bw + 0.8 * s, (H * s - nub_h) / 2.0, W * s - 1, (H * s + nub_h) / 2.0],
        radius=0.9 * s, fill=_rgba(outline_hex),
    )
    # 内部电量填充
    p = max(0.0, min(100.0, float(pct if pct is not None else 0)))
    inner_x0 = lw + 1.1 * s
    inner_x1_max = bw - lw - 1.1 * s
    inner_y0 = lw + 1.1 * s
    inner_y1 = H * s - lw - 1.1 * s
    if p > 0 and inner_x1_max > inner_x0:
        fw = max((inner_y1 - inner_y0) * 0.8, (inner_x1_max - inner_x0) * p / 100.0)
        fw = min(fw, inner_x1_max - inner_x0)
        d.rounded_rectangle(
            [inner_x0, inner_y0, inner_x0 + fw, inner_y1],
            radius=1.5 * s, fill=_rgba(fill_hex),
        )
    return im.resize((W, H), Image.LANCZOS)


def _render_ring_photo(size_px, stroke_px, pct, ring_hex, track_hex):
    """圆角端点的圆环进度条（华为“设备电量”圆环风格）。"""
    from PIL import Image, ImageDraw
    import math
    s = 4
    S = int(round(size_px)) * s
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    sw = stroke_px * s
    r_outer = S / 2.0 - 1 * s
    cx = cy = S / 2.0
    r_mid = r_outer - sw / 2.0
    box = [cx - r_mid, cy - r_mid, cx + r_mid, cy + r_mid]
    # 底轨：整圆
    d.ellipse([cx - r_mid - sw / 2, cy - r_mid - sw / 2, cx + r_mid + sw / 2, cy + r_mid + sw / 2],
              outline=_rgba(track_hex), width=int(round(sw)))
    p = max(0.0, min(100.0, float(pct if pct is not None else 0)))
    if p > 0:
        col = _rgba(ring_hex)
        end_deg = -90.0 + 360.0 * p / 100.0
        if p >= 99.95:
            d.ellipse([cx - r_mid - sw / 2, cy - r_mid - sw / 2, cx + r_mid + sw / 2, cy + r_mid + sw / 2],
                      outline=col, width=int(round(sw)))
        else:
            d.arc(box, start=-90.0, end=end_deg, fill=col, width=int(round(sw)))
        # 两端补圆头
        cap_r = sw / 2.0
        for ang in (-90.0, end_deg):
            a = math.radians(ang)
            px, py = cx + r_mid * math.cos(a), cy + r_mid * math.sin(a)
            d.ellipse([px - cap_r, py - cap_r, px + cap_r, py + cap_r], fill=col)
    return im.resize((int(round(size_px)), int(round(size_px))), Image.LANCZOS)


def _render_refresh_icon(px, color_hex):
    """圆角线条的刷新箭头图标（开口朝右上，箭头落在弧线末端）。"""
    from PIL import Image, ImageDraw
    import math
    s = 6
    S = int(round(px)) * s
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    col = _rgba(color_hex)
    cx = cy = S / 2.0
    r = S * 0.31
    sw = max(2, int(round(S * 0.10)))
    # PIL 角度：0° 在 3 点钟，90° 在 6 点钟，顺时针递增；缺口留在顶部
    start_a, end_a = 310.0, 210.0
    d.arc([cx - r, cy - r, cx + r, cy + r], start=start_a, end=end_a, fill=col, width=sw)
    a0 = math.radians(start_a)
    sx, sy = cx + r * math.cos(a0), cy + r * math.sin(a0)
    d.ellipse([sx - sw / 2, sy - sw / 2, sx + sw / 2, sy + sw / 2], fill=col)
    a1 = math.radians(end_a)
    ex, ey = cx + r * math.cos(a1), cy + r * math.sin(a1)
    tx, ty = -math.sin(a1), math.cos(a1)
    nx, ny = math.cos(a1), math.sin(a1)
    tip = (ex + tx * sw * 2.5, ey + ty * sw * 2.5)
    b1 = (ex + nx * sw * 1.7, ey + ny * sw * 1.7)
    b2 = (ex - nx * sw * 1.7, ey - ny * sw * 1.7)
    d.polygon([tip, b1, b2], fill=col)
    return im.resize((int(round(px)), int(round(px))), Image.LANCZOS)


def _render_hw_header_badge(px, bg_hex="#4AC24F"):
    """华为卡片左上角绿色圆角方块 + 白色小电池图标。"""
    from PIL import Image, ImageDraw
    s = 6
    S = int(round(px)) * s
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([0, 0, S - 1, S - 1], radius=S * 0.28, fill=_rgba(bg_hex))
    white = (255, 255, 255, 255)
    # 白色电池主体（横放）
    bx0, by0, bx1, by1 = S * 0.20, S * 0.32, S * 0.73, S * 0.68
    d.rounded_rectangle([bx0, by0, bx1, by1], radius=S * 0.08, outline=white, width=max(2, int(S * 0.075)))
    d.rounded_rectangle([bx1 + S * 0.035, S * 0.42, S * 0.83, S * 0.58], radius=S * 0.03, fill=white)
    # 内部电量条
    d.rounded_rectangle([bx0 + S * 0.09, by0 + S * 0.09, bx0 + S * 0.36, by1 - S * 0.09], radius=S * 0.03, fill=white)
    return im.resize((int(round(px)), int(round(px))), Image.LANCZOS)


# ---------------- Refined Line-Style Taskbar Icon Rendering ----------------

def _render_line_device_icon(kind, px, color_hex):
    """轻盈细线条设备图标：10x 超采样轮廓线，LANCZOS 抗锯齿边缘，纯白线色填充保证色彩纯正。"""
    from PIL import Image, ImageDraw
    S = 24 * 10
    im = Image.new("L", (S, S), 0)
    d = ImageDraw.Draw(im)
    u = S / 24.0
    lw = int(round(1.62 * u))
    lw_thin = int(round(1.45 * u))

    def rr(b, r, w=lw):
        d.rounded_rectangle([b[0] * u, b[1] * u, b[2] * u, b[3] * u], radius=r * u, outline=255, width=w)

    if kind == "headset":
        d.arc([3.6 * u, 2.2 * u, 20.4 * u, 19.0 * u], start=180, end=360, fill=255, width=lw)
        rr([3.0, 10.6, 7.8, 20.2], 2.1)
        rr([16.2, 10.6, 21.0, 20.2], 2.1)
    elif kind == "mouse":
        rr([7.0, 2.2, 17.0, 21.8], 5.0)
        rr([11.0, 5.2, 13.0, 9.0], 0.9, w=int(1.2 * u))
    elif kind == "keyboard":
        rr([2.0, 5.6, 22.0, 18.4], 3.0)
        for kx in (5.2, 9.3, 13.4, 17.5):
            d.rounded_rectangle([kx * u, 8.3 * u, (kx + 1.5) * u, 9.8 * u], radius=0.3 * u, fill=255)
        d.rounded_rectangle([7.0 * u, 13.4 * u, 17.0 * u, 14.9 * u], radius=0.3 * u, fill=255)
    elif kind == "watch":
        rr([5.6, 5.4, 18.4, 18.6], 4.0)
        d.polygon([(8.4 * u, 5.4 * u), (9.0 * u, 2.4 * u), (15.0 * u, 2.4 * u), (15.6 * u, 5.4 * u)], outline=255, width=lw_thin)
        d.polygon([(8.4 * u, 18.6 * u), (9.0 * u, 21.6 * u), (15.0 * u, 21.6 * u), (15.6 * u, 18.6 * u)], outline=255, width=lw_thin)
    elif kind == "gamepad":
        # 圆润手柄外轮廓 + 十字键 + 动作圆点
        d.rounded_rectangle([2.0 * u, 6.0 * u, 22.0 * u, 17.8 * u], radius=5.2 * u, outline=255, width=lw)
        d.line([(6.0 * u, 11.9 * u), (9.8 * u, 11.9 * u)], fill=255, width=lw_thin)
        d.line([(7.9 * u, 10.0 * u), (7.9 * u, 13.8 * u)], fill=255, width=lw_thin)
        for bx, by in ((15.6, 10.6), (18.0, 13.2)):
            r = 0.95 * u
            d.ellipse([bx * u - r, by * u - r, bx * u + r, by * u + r], outline=255, width=int(1.1 * u))
    elif kind == "phone":
        rr([6.0, 2.0, 18.0, 22.0], 3.0)
        d.line([(10.0 * u, 5.0 * u), (14.0 * u, 5.0 * u)], fill=255, width=lw_thin)
        d.line([(10.0 * u, 19.2 * u), (14.0 * u, 19.2 * u)], fill=255, width=lw_thin)
    else:
        rr([5.6, 2.4, 18.4, 21.6], 4.0)
        d.line([(9.0 * u, 6.4 * u), (15.0 * u, 6.4 * u)], fill=255, width=lw_thin)
        r = 1.0 * u
        d.ellipse([12 * u - r, 17.4 * u - r, 12 * u + r, 17.4 * u + r], outline=255, width=int(1.2 * u))

    small_m = im.resize((int(px), int(px)), Image.LANCZOS)
    out = Image.new("RGBA", (int(px), int(px)), (0, 0, 0, 0))
    out.paste(_rgba(color_hex), (0, 0, int(px), int(px)), small_m)
    return out


_ULW_STRUCTS_READY = False

def _ensure_ulw_types():
    global _ULW_STRUCTS_READY
    import ctypes.wintypes as wt
    u, g = user32, ctypes.windll.gdi32
    if not _ULW_STRUCTS_READY:
        class _BMIH(ctypes.Structure):
            _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
                        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]
        class _BMI(ctypes.Structure):
            _fields_ = [("bmiHeader", _BMIH), ("bmiColors", wt.DWORD * 3)]
        class _BLEND(ctypes.Structure):
            _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                        ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]
        _ensure_ulw_types.BMI = _BMI
        _ensure_ulw_types.BLEND = _BLEND
        u.GetDC.argtypes = [wt.HWND]
        u.GetDC.restype = wt.HDC
        u.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
        u.ReleaseDC.restype = ctypes.c_int
        u.UpdateLayeredWindow.argtypes = [wt.HWND, wt.HDC, ctypes.c_void_p, ctypes.c_void_p, wt.HDC, ctypes.c_void_p, wt.COLORREF, ctypes.c_void_p, wt.DWORD]
        u.UpdateLayeredWindow.restype = wt.BOOL
        g.CreateCompatibleDC.argtypes = [wt.HDC]
        g.CreateCompatibleDC.restype = wt.HDC
        g.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
        g.CreateDIBSection.restype = wt.HBITMAP
        g.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
        g.SelectObject.restype = wt.HGDIOBJ
        g.DeleteObject.argtypes = [wt.HGDIOBJ]
        g.DeleteObject.restype = wt.BOOL
        g.DeleteDC.argtypes = [wt.HDC]
        g.DeleteDC.restype = wt.BOOL
        _ULW_STRUCTS_READY = True
    return _ensure_ulw_types.BMI, _ensure_ulw_types.BLEND


def push_ulw_rgba(hwnd, im, x, y):
    """用 UpdateLayeredWindow 把预乘 Alpha 的 RGBA 图推送到分层窗口（真正的逐像素半透明）。"""
    from PIL import Image, ImageChops
    BMI, BLEND = _ensure_ulw_types()
    w, h = im.size
    r, g, b, a = im.split()
    bgra = Image.merge("RGBA", (ImageChops.multiply(b, a), ImageChops.multiply(g, a), ImageChops.multiply(r, a), a))
    bgra_flip = bgra.transpose(Image.FLIP_TOP_BOTTOM)
    data = bgra_flip.tobytes()

    u, g = user32, ctypes.windll.gdi32
    hdc_screen = u.GetDC(None)
    hdc_mem = g.CreateCompatibleDC(hdc_screen)
    bmi = BMI()
    bmi.bmiHeader.biSize = ctypes.sizeof(bmi.bmiHeader)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = h
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0
    ppv = ctypes.c_void_p()
    hbmp = g.CreateDIBSection(hdc_screen, ctypes.byref(bmi), 0, ctypes.byref(ppv), None, 0)
    old = None
    try:
        ctypes.memmove(ppv, data, len(data))
        old = g.SelectObject(hdc_mem, hbmp)
        pt_dst = ctypes.wintypes.POINT(int(x), int(y))
        sz = ctypes.wintypes.SIZE(w, h)
        pt_src = ctypes.wintypes.POINT(0, 0)
        blend = BLEND(0, 0, 255, 1)
        ok = u.UpdateLayeredWindow(hwnd, hdc_screen, ctypes.byref(pt_dst), ctypes.byref(sz),
                                   hdc_mem, ctypes.byref(pt_src), 0, ctypes.byref(blend), 2)
        if not ok:
            raise OSError("UpdateLayeredWindow failed err=%s" % ctypes.GetLastError())
    finally:
        if old is not None:
            g.SelectObject(hdc_mem, old)
        g.DeleteObject(hbmp)
        g.DeleteDC(hdc_mem)
        u.ReleaseDC(None, hdc_screen)





# ---------------- Main Widget ----------------
class BatteryWidget:
    HEIGHT = 28
    COMPACT_HEIGHT = 32
    TRANSPARENT_BG = "#010101"

    def __init__(self):
        self.cfg = load_config()
        self.cfg["start_with_windows"] = is_autostart_enabled()
        self.data = []
        self.data_lock = threading.Lock()
        self.ui_queue = queue.Queue()
        self.stop_event = threading.Event()
        self.force_refresh = threading.Event()
        self.manual_refresh_req = threading.Event()
        self._auto_refresh_var = None
        self._icon_cache = {}
        self._bg_img_cache = {}
        self._slot_bounds = []
        self._tip_win = None

        self.root = tk.Tk()
        # 拦截外部 WM_CLOSE（如任务栏右键关闭/Alt+F4）：绝不绕过 quit() 悄悄销毁主根窗口
        self.root.protocol("WM_DELETE_WINDOW", self._on_root_close_request)
        self.root.report_callback_exception = self._on_tk_callback_error
        self.root.bind("<Destroy>", self._on_any_destroy, add="+")
        diag_log("main root created hwnd_id=%s" % self.root.winfo_id())
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self._canvas_bg = self.TRANSPARENT_BG
        self.root.configure(bg=self._canvas_bg)
        self._ulw_active = False
        self._ulw_img = None
        self._ulw_failed = False
        self._glass_pil_cache = {}
        try:
            if self.view_mode() != "icons":
                self.root.wm_attributes("-transparentcolor", self.TRANSPARENT_BG)
            self._use_layered_transparent = True
        except Exception:
            self._use_layered_transparent = False
        try:
            self.root.iconbitmap(resource_path("app.ico"))
        except Exception:
            pass

        self.font_num = tkfont.Font(family="Segoe UI", size=10, weight="bold")
        self.font_pct = tkfont.Font(family="Segoe UI", size=8)
        self.font_small = tkfont.Font(family="Microsoft YaHei UI", size=8)
        self.font_tip = tkfont.Font(family="Microsoft YaHei UI", size=9)

        self.canvas = tk.Canvas(
            self.root, width=150, height=self.HEIGHT,
            bg=self._canvas_bg, highlightthickness=0, bd=0,
        )
        self.canvas.pack()

        self.root.update_idletasks()
        self.hwnd = user32.GetParent(self.root.winfo_id())
        self._apply_window_styles()

        self._drag = {"active": False, "moved": False, "start_x": 0, "start_y": 0, "win_x": 0, "win_y": 0}
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag_motion)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._show_context_menu)
        self.canvas.bind("<Motion>", self._on_hover_motion)
        self.canvas.bind("<Leave>", self._on_canvas_leave)

        self.menu = tk.Menu(self.root, tearoff=0)
        self.tray_icon = None
        self._start_tray_icon()

        self._details_win = None
        self._details_canvas = None
        self._details_img_refs = []
        self._details_hot = []
        self._details_hover = None
        self._details_drag = None
        self._details_refreshing = False
        self._details_app_icon = None
        self._hover_idx = -1
        self._fs_hidden = False
        self._show_event = kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)

        self._apply_position(initial=True)
        self.draw()

        self.reader = LogitechEngine()
        threading.Thread(target=self._reader_loop, daemon=True).start()
        # 启动时先做一次初始读取（即使自动刷新关闭也能先看到初始电量，随后保持暂停）
        self.trigger_refresh()
        self.root.after(120, self._poll_ui_queue)
        self.root.after(2500, self._reposition_loop)
        self.root.after(300, self._poll_show_event)
        self.root.after(400, self._fullscreen_watch_loop)

    # ----- Styles & window -----
    def is_dark(self):
        t = self.cfg.get("theme", "auto")
        if t == "auto":
            return not system_uses_light_taskbar()
        return t != "light"

    def view_mode(self):
        vm = self.cfg.get("view_mode")
        return vm if vm in ("icons", "compact", "pill") else "icons"

    def cur_h(self):
        return self.HEIGHT if self.view_mode() == "pill" else self.COMPACT_HEIGHT

    def bg_color(self):
        # 详情窗口底色用纯色；任务栏挂件本体背景直接采样任务栏颜色
        return "#242424" if self.is_dark() else "#FFFFFF"

    def _sample_taskbar_bg(self):
        tray = user32.FindWindowW("Shell_TrayWnd", None)
        if not tray:
            return "#1F1F1F" if self.is_dark() else "#F3F3F3"
        tr = RECT()
        user32.GetWindowRect(tray, byref(tr))
        notify = user32.FindWindowExW(tray, None, "TrayNotifyWnd", None)
        nr = RECT()
        nx = (tr.right - 24) if not notify else nr.left
        if notify:
            user32.GetWindowRect(notify, byref(nr))
            nx = nr.left
        sample_x = int(nx) - 5
        sample_y = int((tr.top + tr.bottom) // 2)
        hdc = user32.GetDC(None)
        if not hdc:
            return "#1F1F1F" if self.is_dark() else "#F3F3F3"
        try:
            colors = []
            for dx in (0, -2, -4):
                c = gdi32.GetPixel(c_void_p(hdc), sample_x + dx, sample_y)
                if c != 0xFFFFFFFF:
                    r, g, b = c & 0xFF, (c >> 8) & 0xFF, (c >> 16) & 0xFF
                    colors.append((r, g, b))
            if colors:
                r = sum(x[0] for x in colors) // len(colors)
                g = sum(x[1] for x in colors) // len(colors)
                b = sum(x[2] for x in colors) // len(colors)
                return f"#{r:02x}{g:02x}{b:02x}"
        finally:
            user32.ReleaseDC(None, c_void_p(hdc))
        return "#1F1F1F" if self.is_dark() else "#F3F3F3"

    def fg_color(self):
        return "#ECECEC" if self.is_dark() else "#1F1F1F"

    def sub_color(self):
        return "#8E8E8E" if self.is_dark() else "#6B6B6B"

    def icon_color(self):
        return "#C9CDD3" if self.is_dark() else "#4A4F57"

    def level_color(self, level):
        if level is None:
            return self.sub_color()
        dark = self.is_dark()
        if level <= 20:
            return "#F07167" if dark else "#D84A3A"
        if level <= 35:
            return "#E8B04B" if dark else "#C98A12"
        return "#52C993" if dark else "#1A9E57"

    def _apply_window_styles(self):
        ex = user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE)
        ex |= WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, ex)
        # 去掉系统给窗口画的 1px 深色边框
        GWL_STYLE = -16
        st = user32.GetWindowLongW(self.hwnd, GWL_STYLE)
        st &= ~(0x00800000 | 0x00400000 | 0x00040000)  # WS_BORDER | WS_DLGFRAME | WS_THICKFRAME
        user32.SetWindowLongW(self.hwnd, GWL_STYLE, st)
        try:
            no_color = ctypes.c_uint32(0xFFFFFFFE)  # DWMWA_COLOR_NONE
            dwmapi.DwmSetWindowAttribute(c_void_p(self.hwnd), 34, byref(no_color), sizeof(no_color))
        except Exception:
            pass
        user32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0020)

    def _visible_items(self):
        with self.data_lock:
            data = list(self.data)
        hidden = set(self.cfg.get("hidden_names") or [])
        return [it for it in data if it["name"] not in hidden]

    def _item_width(self, item):
        if self.view_mode() == "icons":
            return 32
        if self.view_mode() == "compact":
            return 28
        lvl = item["level"]
        txt = f"~{lvl}" if item.get("approx") else f"{lvl}"
        tw = self.font_num.measure(txt)
        pw = self.font_pct.measure("%")
        w = 8 + 15 + 5 + tw + 1 + pw + 8
        if item.get("charging"):
            w += 10
        return w

    def _calc_width(self):
        items = self._visible_items()
        if not items:
            return 32 if self.view_mode() != "pill" else 102
        extra = 0 if self.view_mode() == "icons" else 6
        return sum(self._item_width(it) for it in items) + extra

    def _move_window(self, x, y):
        w_px = self._calc_width()
        h_px = self.cur_h()
        self.root.geometry(f"{w_px}x{h_px}+{int(x)}+{int(y)}")
        self.canvas.configure(width=w_px, height=h_px)
        user32.SetWindowPos(self.hwnd, HWND_TOPMOST, int(x), int(y), 0, 0, SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)

    def _apply_position(self, initial=False):
        mp = self.cfg.get("manual_pos")
        if isinstance(mp, (list, tuple)) and len(mp) >= 2:
            self._move_window(int(mp[0]), int(mp[1]))
        else:
            x, y = self._get_taskbar_snap_pos()
            self._move_window(x, y)

    def _get_taskbar_snap_pos(self):
        w_px = self._calc_width()
        h_px = self.cur_h()
        tray = user32.FindWindowW("Shell_TrayWnd", None)
        if not tray:
            return 1200, 1042
        tr = RECT()
        user32.GetWindowRect(tray, byref(tr))
        notify = user32.FindWindowExW(tray, None, "TrayNotifyWnd", None)
        nr = RECT()
        if notify:
            user32.GetWindowRect(notify, byref(nr))
        else:
            nr.left = tr.right - 200
        taskbar_h = tr.bottom - tr.top
        y = tr.top + max(0, (taskbar_h - h_px) // 2)
        x = nr.left - w_px - 8
        if taskbar_h > (tr.right - tr.left):
            x = tr.right + 6
            y = tr.bottom - h_px - 8
        return max(0, x), max(0, y)

    def _is_fullscreen_foreground(self):
        """前台窗口是否正好全屏覆盖挂件所在显示器（全屏视频/游戏/放映），是则返回 True。"""
        try:
            fg = user32.GetForegroundWindow()
            if not fg:
                return False
            pid = w.DWORD()
            user32.GetWindowThreadProcessId(fg, byref(pid))
            if pid.value == os.getpid():
                return False
            if not user32.IsWindowVisible(fg):
                return False
            cls = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(fg, cls, 64)
            if cls.value in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                return False
            hmon_fg = user32.MonitorFromWindow(c_void_p(fg), 2)  # MONITOR_DEFAULTTONEAREST
            hmon_self = user32.MonitorFromWindow(c_void_p(self.hwnd), 2)
            if not hmon_fg or (hmon_self and hmon_fg != hmon_self):
                return False
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if not user32.GetMonitorInfoW(hmon_fg, byref(mi)):
                return False
            r = RECT()
            user32.GetWindowRect(c_void_p(fg), byref(r))
            m = mi.rcMonitor
            return (r.left <= m.left and r.top <= m.top and r.right >= m.right and r.bottom >= m.bottom)
        except Exception:
            return False

    def _fullscreen_watch_loop(self):
        if self.stop_event.is_set():
            return
        try:
            fs = self._is_fullscreen_foreground()
            if fs != self._fs_hidden and not self._drag.get("active"):
                self._set_fullscreen_hidden(fs)
        except Exception:
            pass
        self.root.after(300, self._fullscreen_watch_loop)

    def _set_fullscreen_hidden(self, hide):
        """全屏应用时把挂件从画面中收起（只在任务栏可见时显示），退出全屏后自动恢复。"""
        if bool(hide) == self._fs_hidden:
            return
        self._fs_hidden = bool(hide)
        self._ulw_sig = None  # 强制下次绘制重新推送位图（窗口被 withdraw 过）
        if hide:
            self._hide_tip()
            try:
                if self._details_win is not None:
                    self._close_details()
            except Exception:
                pass
            try:
                self.root.withdraw()
            except Exception:
                pass
        else:
            try:
                self.root.deiconify()
                self.root.attributes("-topmost", True)
            except Exception:
                pass
            try:
                self._apply_window_styles()
            except Exception:
                pass
            try:
                self.draw()
            except Exception:
                pass

    def _reposition_loop(self):
        if self.stop_event.is_set():
            return
        if self._fs_hidden:
            self.root.after(2500, self._reposition_loop)
            return
        if not (isinstance(self.cfg.get("manual_pos"), (list, tuple)) and len(self.cfg.get("manual_pos")) >= 2) and not self._drag.get("active"):
            x, y = self._get_taskbar_snap_pos()
            r = RECT()
            user32.GetWindowRect(c_void_p(self.hwnd), byref(r))
            if abs(r.left - x) > 2 or abs(r.top - y) > 2 or abs((r.right - r.left) - self._calc_width()) > 2:
                self._move_window(x, y)
        if self._ulw_active and self._ulw_img is not None:
            try:
                rr = RECT()
                user32.GetWindowRect(c_void_p(self.hwnd), byref(rr))
                push_ulw_rgba(self.hwnd, self._ulw_img, rr.left, rr.top)
            except Exception:
                pass
        self.root.after(2500, self._reposition_loop)

    # ----- Drawing icons -----
    def _icon_photo(self, kind, px, color, bg_hex=None, crisp=False):
        key = (kind, px, color, bg_hex, crisp)
        if key not in self._icon_cache:
            from PIL import ImageTk, Image
            im = _render_bolt_icon(px, color) if kind == "bolt" else _render_device_icon(kind, px, color)
            if bg_hex:
                base = Image.new("RGBA", im.size, _rgba(bg_hex))
                base.alpha_composite(im)
                im = base
            elif crisp:
                # 纯透明键色(#010101)模式：alpha 二值化后像素要么 100% 图标色要么完全透明，任何壁纸/毛玻璃任务栏都无杂边
                r, g, b, a = im.split()
                a = a.point(lambda v: 255 if v >= 138 else 0)
                im = Image.merge("RGBA", (r, g, b, a))
            cache_put(self._icon_cache, key, ImageTk.PhotoImage(im))
        return self._icon_cache[key]

    def _line_icon_color(self, item, dark, hovered=False):
        """细线条图标配色：平时深炭灰(浅任务栏)/柔白(深任务栏)，充电华为绿，低电量红。"""
        lvl = item.get("level")
        if item.get("charging"):
            return "#35C76E" if dark else "#24B35E"
        if lvl is not None and lvl <= 20:
            return "#FF6670" if dark else "#EA4752"
        if hovered:
            return "#FFFFFF" if dark else "#15191F"
        return "#E6EAF2" if dark else "#363C46"

    def _line_icon_pil(self, kind, px, color_hex):
        key = ("line_ico", kind, int(px), color_hex)
        im = self._glass_pil_cache.get(key)
        if im is None:
            im = _render_line_device_icon(kind, int(px), color_hex)
            cache_put(self._glass_pil_cache, key, im, limit=64)
        return im

    def _line_slot_pil(self, item, sw, h_px, dark, hovered=False, icon_px=21):
        from PIL import Image
        col = self._line_icon_color(item, dark, hovered)
        out = Image.new("RGBA", (int(sw), int(h_px)), (0, 0, 0, 0))
        ico = self._line_icon_pil(item.get("kind", "device"), icon_px, col)
        out.alpha_composite(ico, ((int(sw) - icon_px) // 2, (int(h_px) - icon_px) // 2 - 1))
        return out

    def _disable_ulw(self):
        try:
            GWL_EXSTYLE = -20
            ex = user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, ex & ~0x00080000)
            user32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0020)
            self.root.wm_attributes("-transparentcolor", self.TRANSPARENT_BG)
        except Exception:
            pass
        self._ulw_active = False

    def _draw_ulw_icons(self, items, w_px, h_px, dark):
        """逐像素 Alpha 绘制轻盈细线图标（边缘平滑抗锯齿，纯透明背景无底板）。"""
        from PIL import Image
        self._ulw_active = True
        bg_now = self.TRANSPARENT_BG
        self._canvas_bg = bg_now
        self.canvas.delete("all")
        self.canvas.configure(bg=bg_now, width=w_px, height=h_px)
        self.root.configure(bg=bg_now)

        mp = self.cfg.get("manual_pos")
        if isinstance(mp, (list, tuple)) and len(mp) >= 2:
            x, y = int(mp[0]), int(mp[1])
        else:
            x, y = self._get_taskbar_snap_pos()

        self.root.geometry(f"{w_px}x{h_px}+{int(x)}+{int(y)}")
        self.root.update_idletasks()
        GWL_EXSTYLE = -20
        ex = user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE)
        if not (ex & 0x00080000):
            user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, ex | 0x00080000)
        user32.SetWindowPos(self.hwnd, HWND_TOPMOST, int(x), int(y), 0, 0, 0x0001 | 0x0010 | 0x0040)

        # 内容完全没变时不重画、不重新推送位图：省掉每次刷新的一堆临时 PIL 图和 GDI 位图
        sig = (
            int(w_px), int(h_px), bool(dark), int(self._hover_idx),
            tuple((it.get("key"), it.get("kind"), it.get("level"), bool(it.get("charging"))) for it in items),
        )
        if sig == getattr(self, "_ulw_sig", None) and self._ulw_img is not None:
            return
        self._ulw_sig = sig

        # 背景用 alpha=1 极微弱底（肉眼不可见）：逐像素透明窗口只有 alpha>0 像素才接收鼠标事件，
        # 全透明会让细线图标空隙穿透到任务栏导致悬停提示/点击失灵。
        strip = Image.new("RGBA", (int(w_px), int(h_px)), (0, 0, 0, 1))
        self._slot_bounds = []
        if not items:
            empty_col = "#E6EAF2" if dark else "#363C46"
            ico = self._line_icon_pil("device", 21, empty_col)
            strip.alpha_composite(ico, ((int(w_px) - 21) // 2, (int(h_px) - 21) // 2 - 1))
        else:
            cur_x = 0
            for idx, it in enumerate(items):
                sw = self._item_width(it)
                self._slot_bounds.append((cur_x, cur_x + sw, it))
                slot_im = self._line_slot_pil(it, sw, h_px, dark, hovered=(self._hover_idx == idx), icon_px=21)
                strip.alpha_composite(slot_im, (int(cur_x), 0))
                cur_x += sw

        push_ulw_rgba(self.hwnd, strip, int(x), int(y))
        self._ulw_img = strip

    def _update_tray_tip(self, items):
        if self.tray_icon is not None:
            try:
                parts = [f"{it['name']} {it['level']}%" for it in items[:4]]
                tip = " | ".join(parts) if parts else "未检测到电量设备"
                self.tray_icon.title = tip[:63]
            except Exception:
                pass

    def taskbar_mono_color(self):
        """鸿蒙状态栏风格统一单色：深色任务栏用柔白，浅色任务栏用深炭灰。"""
        return "#DFE3EA" if self.is_dark() else "#2E3238"

    def _slot_photo(self, item, sw, h_px, col, key_bg, hovered=False):
        """非 ULW 回退：细线图标二值化到透明键色。"""
        from PIL import ImageTk, Image
        dark = self.is_dark()
        key = ("line_slot_ck", item.get("kind"), sw, h_px, col, key_bg, item.get("charging"), item.get("level"), bool(hovered), dark)
        if key not in self._icon_cache:
            im = self._line_slot_pil(item, sw, h_px, dark, hovered=hovered, icon_px=21)
            r, g, b, a = im.split()
            a = a.point(lambda v: 255 if v >= 110 else 0)
            im = Image.merge("RGBA", (r, g, b, a))
            bg = Image.new("RGBA", im.size, _rgba(key_bg))
            bg.paste(im, (0, 0), im)
            cache_put(self._icon_cache, key, ImageTk.PhotoImage(bg))
        return self._icon_cache[key]

    def _pill_photo(self, w_px, h_px):
        fill = self.bg_color()
        outline = "#383838" if self.is_dark() else "#E4E4E4"
        key = (w_px, h_px, fill, outline)
        if key not in self._bg_img_cache:
            from PIL import ImageTk
            cache_put(self._bg_img_cache, key, ImageTk.PhotoImage(_render_pill_bg(w_px, h_px, fill, outline)))
        return self._bg_img_cache[key]

    def draw(self):
        if self._fs_hidden:
            return
        self._hide_tip()
        self.canvas.delete("all")
        dark = self.is_dark()
        sub = self.sub_color()
        icon_col = self.icon_color()

        items = self._visible_items()
        w_px = self._calc_width()
        h_px = self.cur_h()
        mode = self.view_mode()
        if mode == "icons" and not self._ulw_failed:
            try:
                self._draw_ulw_icons(items, w_px, h_px, dark)
                self._update_tray_tip(items)
                return
            except Exception as _ulw_err:
                self._ulw_failed = True
                self._ulw_active = False
                try:
                    diag_log("ULW liquid glass fallback to colorkey: %r" % (_ulw_err,))
                except Exception:
                    pass
        elif self._ulw_active:
            self._disable_ulw()
            if self._use_layered_transparent:
                try:
                    self.root.wm_attributes("-transparentcolor", self.TRANSPARENT_BG)
                except Exception:
                    pass

        # 纯透明键色：任务栏是半透明毛玻璃壁纸时也不会因底色误差留下彩色描边
        bg_now = self.TRANSPARENT_BG if self._use_layered_transparent else self._sample_taskbar_bg()
        if self._use_layered_transparent:
            try:
                self.root.wm_attributes("-transparentcolor", self.TRANSPARENT_BG)
            except Exception:
                pass
        self._canvas_bg = bg_now
        self.root.configure(bg=bg_now)
        self.canvas.configure(bg=bg_now, width=w_px, height=h_px)

        if not (isinstance(self.cfg.get("manual_pos"), (list, tuple)) and len(self.cfg.get("manual_pos")) >= 2):
            x, y = self._get_taskbar_snap_pos()
            r = RECT()
            user32.GetWindowRect(c_void_p(self.hwnd), byref(r))
            if abs(r.left - x) > 2 or abs(r.top - y) > 2 or abs((r.right - r.left) - w_px) > 2 or abs((r.bottom - r.top) - h_px) > 2:
                self._move_window(x, y)

        if mode == "pill":
            self.canvas.create_image(w_px // 2, h_px // 2, image=self._pill_photo(w_px, h_px), anchor="center")

        self._slot_bounds = []
        cy = h_px // 2
        if not items:
            if mode == "icons":
                self.canvas.create_image(w_px / 2, cy, image=self._icon_photo("device", 20, sub, crisp=True), anchor="center")
            elif mode == "compact":
                self.canvas.create_image(w_px / 2, cy, image=self._icon_photo("device", 18, sub, crisp=True), anchor="center")
            else:
                self.canvas.create_image(18, cy, image=self._icon_photo("device", 14, sub, bg_hex=self.bg_color()), anchor="center")
                self.canvas.create_text(28, cy + 1, text="无电量设备", anchor="w", fill=sub, font=self.font_small)
        else:
            cur_x = 0 if mode == "icons" else 3
            for idx, item in enumerate(items):
                sw = self._item_width(item)
                self._slot_bounds.append((cur_x, cur_x + sw, item))
                lvl = item["level"]
                col = self.level_color(lvl)
                if mode == "icons":
                    self.canvas.create_image(
                        cur_x, 0, anchor="nw",
                        image=self._slot_photo(item, sw, h_px, self._line_icon_color(item, dark, self._hover_idx == idx), bg_now, hovered=(self._hover_idx == idx)),
                    )
                elif mode == "compact":
                    cx = cur_x + sw / 2
                    self.canvas.create_image(cx, cy - 3, image=self._icon_photo(item["kind"], 16, icon_col, crisp=True), anchor="center")
                    # 底部微电量条（圆角胶囊条）
                    bx0 = cur_x + 4
                    bx1 = cur_x + sw - (12 if item.get("charging") else 4)
                    bw = max(8, int(bx1 - bx0))
                    self.canvas.create_image(
                        bx0, h_px - 6, anchor="nw",
                        image=self._bar_photo_cached(bw, 4, lvl or 0, col, "#3A3A3A" if dark else "#D5D5D5"),
                    )
                    if item.get("charging"):
                        self.canvas.create_image(cur_x + sw - 8, h_px - 8, image=self._icon_photo("bolt", 8, "#F5C542", crisp=True), anchor="center")
                else:
                    icon_cx = cur_x + 8 + 7.5
                    self.canvas.create_image(icon_cx, cy, image=self._icon_photo(item["kind"], 15, icon_col, bg_hex=self.bg_color()), anchor="center")
                    txt = f"~{lvl}" if item.get("approx") else f"{lvl}"
                    tx = cur_x + 8 + 15 + 5
                    self.canvas.create_text(tx, cy + 0.5, text=txt, anchor="w", fill=col, font=self.font_num)
                    px_end = tx + self.font_num.measure(txt) + 1
                    self.canvas.create_text(px_end, cy + 2, text="%", anchor="w", fill=sub, font=self.font_pct)
                    end_x = px_end + self.font_pct.measure("%")
                    if item.get("charging"):
                        self.canvas.create_image(end_x + 6, cy, image=self._icon_photo("bolt", 10, "#F5C542", bg_hex=self.bg_color()), anchor="center")
                cur_x += sw

        if self.tray_icon is not None:
            try:
                parts = [f"{it['name']} {it['level']}%" for it in items[:4]]
                tip = " | ".join(parts) if parts else "未检测到电量设备"
                self.tray_icon.title = tip[:63]
            except Exception:
                pass

    def _bar_photo_cached(self, w, h, lvl, col, track):
        from PIL import ImageTk
        key = ("bar", int(w), int(h), int(round(lvl)), col, track)
        if key not in self._bg_img_cache:
            cache_put(self._bg_img_cache, key, ImageTk.PhotoImage(_render_progress_bar(w, h, lvl, col, track)))
        return self._bg_img_cache[key]

    # ----- Tooltip (especially useful in compact mode) -----
    def _on_canvas_leave(self, e):
        self._hide_tip()
        if self._hover_idx != -1:
            self._hover_idx = -1
            self.draw()

    def _on_hover_motion(self, e):
        if self._drag.get("active"):
            return
        found = None
        found_idx = -1
        for idx, (x0, x1, item) in enumerate(self._slot_bounds):
            if x0 <= e.x <= x1:
                found = (x0, item)
                found_idx = idx
                break
        if not found:
            self._hide_tip()
            if self._hover_idx != -1:
                self._hover_idx = -1
                self.draw()
            return
        x0, item = found
        if found_idx != self._hover_idx:
            self._hover_idx = found_idx
            self.draw()
        lvl = item["level"]
        approx = "（估算）" if item.get("approx") else ""
        state = " · 充电中" if item.get("charging") else ""
        text = f"{item['name']}  {lvl}%{approx}{state}" if lvl is not None else str(item["name"])
        self._show_tip(text, int(x0))

    def _show_tip(self, text, offset_x):
        if self._tip_win is not None:
            try:
                lbl = self._tip_win.winfo_children()[0]
                if lbl.cget("text") == text and self._tip_win.winfo_viewable():
                    return
            except Exception:
                pass
            self._hide_tip()
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        bg = "#2B2B2B" if self.is_dark() else "#FFFFFF"
        fg = "#F0F0F0" if self.is_dark() else "#222222"
        lbl = tk.Label(win, text=text, bg=bg, fg=fg, font=self.font_tip, padx=9, pady=5)
        lbl.pack()
        win.update_idletasks()
        r = RECT()
        user32.GetWindowRect(c_void_p(self.hwnd), byref(r))
        tw = win.winfo_width()
        th = win.winfo_height()
        sw = user32.GetSystemMetrics(0)
        tx = max(0, min(r.left + offset_x, sw - tw - 8))
        ty = max(0, r.top - th - 6)
        win.geometry(f"+{tx}+{ty}")
        self._tip_win = win

    def _hide_tip(self, *_):
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except Exception:
                pass
            self._tip_win = None

    # ----- Mouse interaction -----
    def _on_press(self, e):
        self._drag.update({
            "active": True, "moved": False,
            "start_x": e.x_root, "start_y": e.y_root,
            "win_x": self.root.winfo_x(), "win_y": self.root.winfo_y(),
        })

    def _on_drag_motion(self, e):
        if not self._drag["active"]:
            return
        dx = e.x_root - self._drag["start_x"]
        dy = e.y_root - self._drag["start_y"]
        if abs(dx) > 3 or abs(dy) > 3:
            self._drag["moved"] = True
        if self._drag["moved"]:
            nx = self._drag["win_x"] + dx
            ny = self._drag["win_y"] + dy
            self._move_window(nx, ny)

    def _on_release(self, e):
        was_moved = self._drag.get("moved")
        self._drag["active"] = False
        if was_moved:
            r = RECT()
            user32.GetWindowRect(c_void_p(self.hwnd), byref(r))
            self.cfg["manual_pos"] = [r.left, r.top]
            save_config(self.cfg)
        else:
            self.open_details(refresh=True)

    # ----- Menus -----
    def _toggle_device_visible(self, name):
        hidden = list(self.cfg.get("hidden_names") or [])
        if name in hidden:
            hidden.remove(name)
        else:
            hidden.append(name)
        self.cfg["hidden_names"] = hidden
        save_config(self.cfg)
        self.draw()

    def _build_menu(self):
        self.menu.delete(0, tk.END)
        self.menu.add_command(label=f"电量助手 v{APP_VERSION}   (单击看详情 / 拖动换位)", state=tk.DISABLED)
        self.menu.add_command(label="打开电量详情窗口", command=lambda: self.open_details(refresh=True))
        self.menu.add_command(label="立即刷新", command=self.trigger_refresh)
        ar_mark = "✓ " if self._auto_refresh_enabled() else "    "
        self.menu.add_command(label=f"{ar_mark}自动刷新（后台定时读取）", command=lambda: self._set_auto_refresh(not self._auto_refresh_enabled()))

        with self.data_lock:
            all_data = list(self.data)
        sub_vis = tk.Menu(self.menu, tearoff=0)
        hidden_set = set(self.cfg.get("hidden_names") or [])
        if all_data:
            for it in all_data:
                mark = "   " if it["name"] in hidden_set else "✓ "
                sub_vis.add_command(label=f"{mark}{it['name']} ({it['level']}%)", command=lambda n=it["name"]: self._toggle_device_visible(n))
        else:
            sub_vis.add_command(label="当前无电量设备", state=tk.DISABLED)
        self.menu.add_cascade(label="显示哪些设备", menu=sub_vis)

        sub_view = tk.Menu(self.menu, tearoff=0)
        vm = self.view_mode()
        sub_view.add_command(label=("✓ " if vm == "icons" else "    ") + "纯透明图标（只留图标）", command=lambda: self.set_view_mode("icons"))
        sub_view.add_command(label=("✓ " if vm == "compact" else "    ") + "极简小图标 + 微电量条", command=lambda: self.set_view_mode("compact"))
        sub_view.add_command(label=("✓ " if vm == "pill" else "    ") + "精致小胶囊（带百分比数字）", command=lambda: self.set_view_mode("pill"))
        self.menu.add_cascade(label="显示样式", menu=sub_view)

        sub_theme = tk.Menu(self.menu, tearoff=0)
        cur_theme = self.cfg.get("theme", "auto")
        for key, label in (("auto", "跟随任务栏"), ("dark", "深色"), ("light", "浅色")):
            mark = "✓ " if cur_theme == key else "    "
            sub_theme.add_command(label=f"{mark}{label}", command=lambda k=key: self.set_theme(k))
        self.menu.add_cascade(label="外观主题", menu=sub_theme)

        self.menu.add_command(label="查看所有设备详情", command=self.show_details)

        sub_refresh = tk.Menu(self.menu, tearoff=0)
        for sec in (15, 20, 30, 60, 120):
            mark = "✓ " if self.cfg.get("refresh_sec") == sec else "    "
            sub_refresh.add_command(label=f"{mark}{sec} 秒", command=lambda s=sec: self.set_refresh_interval(s))
        self.menu.add_cascade(label="刷新间隔", menu=sub_refresh)

        self.menu.add_command(label="吸附到系统托盘左侧", command=self.snap_to_tray)

        auto_label = "✓ 开机自动启动" if is_autostart_enabled() else "   开机自动启动"
        self.menu.add_command(label=auto_label, command=self.toggle_autostart)
        self.menu.add_separator()
        self.menu.add_command(label="退出", command=self.quit)

    def _show_context_menu(self, e):
        self._build_menu()
        try:
            self.menu.tk_popup(e.x_root, e.y_root)
        finally:
            self.menu.grab_release()

    def set_refresh_interval(self, sec):
        self.cfg["refresh_sec"] = sec
        save_config(self.cfg)
        self.trigger_refresh()

    def snap_to_tray(self):
        self.cfg["manual_pos"] = None
        save_config(self.cfg)
        self._apply_position(initial=True)

    def set_theme(self, mode):
        self.cfg["theme"] = mode
        save_config(self.cfg)
        self.draw()
        if self._details_win is not None:
            self._render_details_body()

    def toggle_theme(self):
        modes = ["auto", "dark", "light"]
        cur = self.cfg.get("theme", "auto")
        self.set_theme(modes[(modes.index(cur) + 1) % len(modes)] if cur in modes else "auto")

    def set_view_mode(self, mode):
        self.cfg["view_mode"] = mode
        save_config(self.cfg)
        self._apply_position()
        self.draw()

    def toggle_autostart(self):
        try:
            set_autostart(not is_autostart_enabled())
        except Exception:
            pass

    def trigger_refresh(self):
        self.manual_refresh_req.set()
        self.force_refresh.set()

    def _poll_show_event(self):
        if self.stop_event.is_set():
            return
        if self._show_event:
            try:
                if kernel32.WaitForSingleObject(self._show_event, 0) == 0:
                    self.open_details(refresh=True)
            except Exception:
                pass
        self.root.after(300, self._poll_show_event)

    def show_details(self):
        self.open_details(refresh=True)

    def _auto_refresh_enabled(self):
        return bool(self.cfg.get("auto_refresh", True))

    def _toggle_auto_refresh(self):
        self._set_auto_refresh(not self._auto_refresh_enabled())

    def _set_auto_refresh(self, enabled):
        self.cfg["auto_refresh"] = bool(enabled)
        save_config(self.cfg)
        if enabled:
            # 重新打开自动刷新时立即读一次最新电量
            self.trigger_refresh()
        if self._details_win is not None:
            self._render_details_body()

    def _ui_palette(self):
        if self.is_dark():
            return {
                "win": "#171A21", "card": "#222631", "card_hover": "#282D3A", "border": "#2E3442",
                "fg": "#F3F5F9", "sub": "#949DB0", "track": "#363D4D",
                "accent": "#3ED598", "accent_fg": "#0B2118", "accent_hover": "#5CE4AB",
                "btn": "#2B3140", "btn_hover": "#373F52", "close_bg": "#D93B3B", "close_hover": "#E54848",
            }
        return {
            "win": "#F5F6FA", "card": "#FFFFFF", "card_hover": "#F1F5FC", "border": "#E2E6EE",
            "fg": "#171B24", "sub": "#687285", "track": "#E6EAF2",
            "accent": "#1DAE6E", "accent_fg": "#FFFFFF", "accent_hover": "#179B62",
            "btn": "#EAEFF7", "btn_hover": "#DCE6F4", "close_bg": "#E54848", "close_hover": "#D93B3B",
        }

    def _round_photo(self, w, h, fill, outline=None, radius=10):
        from PIL import ImageTk
        key = ("rr", int(w), int(h), fill, outline, radius)
        if key not in self._bg_img_cache:
            cache_put(self._bg_img_cache, key, ImageTk.PhotoImage(_render_round_rect(w, h, fill, outline, radius)))
        return self._bg_img_cache[key]

    def _switch_photo(self, w, h, on_col, off_col, is_on):
        from PIL import ImageTk
        key = ("sw", w, h, on_col, off_col, bool(is_on))
        if key not in self._bg_img_cache:
            cache_put(self._bg_img_cache, key, ImageTk.PhotoImage(_render_switch(w, h, on_col, off_col, is_on)))
        return self._bg_img_cache[key]

    def _fit_text(self, text, font, max_w):
        text = str(text or "")
        if font.measure(text) <= max_w:
            return text
        while text and font.measure(text + "…") > max_w:
            text = text[:-1]
        return text + "…" if text else ""

    def open_details(self, refresh=False):
        self._hide_tip()
        # 关闭自动刷新后，打开弹窗只展示已有读数，不再主动打扰设备
        if refresh and self._auto_refresh_enabled():
            self._details_refreshing = True
            self.trigger_refresh()
        win = self._details_win
        if win is not None:
            try:
                if win.winfo_exists():
                    self._render_details_body()
                    win.deiconify()
                    win.lift()
                    win.focus_force()
                    self._position_details_window(win, force=True)
                    return
            except Exception:
                pass

        pal = self._ui_palette()
        win_bg = self._hw_palette()["win_bg"]
        win = tk.Toplevel(self.root)
        win.title("电量助手 - 设备电量")
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.resizable(False, False)
        win.configure(bg=win_bg)
        win.protocol("WM_DELETE_WINDOW", self._close_details)
        win.bind("<Escape>", lambda _e: self._close_details())
        win.bind("<FocusOut>", lambda _e: None)

        cv = tk.Canvas(win, bg=win_bg, highlightthickness=0, bd=0, width=440, height=360)
        cv.pack(fill="both", expand=True)
        cv.bind("<Motion>", self._details_on_motion)
        cv.bind("<Leave>", self._details_on_leave)
        cv.bind("<Button-1>", self._details_on_press)
        cv.bind("<B1-Motion>", self._details_on_drag)
        cv.bind("<ButtonRelease-1>", self._details_on_release)

        self._details_win = win
        self._details_canvas = cv
        self._details_img_refs = []
        self._details_hot = []
        self._details_hover = None
        self._details_drag = None

        win.update_idletasks()
        outer = user32.GetParent(win.winfo_id()) or win.winfo_id()
        ex = user32.GetWindowLongW(c_void_p(outer), GWL_EXSTYLE)
        user32.SetWindowLongW(c_void_p(outer), GWL_EXSTYLE, ex | WS_EX_TOOLWINDOW)
        try:
            pref = ctypes.c_int(2)  # DWMWCP_ROUND 圆角
            dwmapi.DwmSetWindowAttribute(c_void_p(outer), 33, byref(pref), sizeof(pref))
            bc = _rgba(pal["border"])
            cref = ctypes.c_uint32(bc[0] | (bc[1] << 8) | (bc[2] << 16))
            dwmapi.DwmSetWindowAttribute(c_void_p(outer), 34, byref(cref), sizeof(cref))
        except Exception:
            pass

        try:
            from PIL import Image, ImageTk
            app_im = Image.open(resource_path("app.png")).convert("RGBA").resize((26, 26), Image.LANCZOS)
            self._details_app_icon = ImageTk.PhotoImage(app_im)
        except Exception:
            self._details_app_icon = None

        self._render_details_body()
        self._position_details_window(win, force=True)
        win.lift()
        win.focus_force()

    def _details_hot_action(self, x, y):
        for x0, y0, x1, y1, action in self._details_hot:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return action
        return None

    def _details_on_motion(self, e):
        action = self._details_hot_action(e.x, e.y)
        if self._details_canvas is not None:
            try:
                self._details_canvas.configure(cursor="hand2" if action else "")
            except Exception:
                pass
        if action != self._details_hover:
            self._details_hover = action
            self._render_details_body()

    def _details_on_leave(self, _e):
        if self._details_hover is not None:
            self._details_hover = None
            self._render_details_body()

    def _details_on_press(self, e):
        action = self._details_hot_action(e.x, e.y)
        if action in ("close", "closebtn"):
            self._close_details()
            return
        if action == "refresh":
            self._manual_refresh_details()
            return
        if action == "switch":
            self._set_auto_refresh(not self._auto_refresh_enabled())
            return
        if action in ("seg_list", "seg_ring"):
            self.cfg["details_style"] = "list" if action == "seg_list" else "ring"
            try:
                save_config(self.cfg)
            except Exception:
                pass
            self._render_details_body()
            return
        if self._details_win is not None and e.y < 68:
            outer = user32.GetParent(self._details_win.winfo_id()) or self._details_win.winfo_id()
            r = RECT()
            user32.GetWindowRect(c_void_p(outer), byref(r))
            self._details_drag = (e.x_root - r.left, e.y_root - r.top)

    def _details_on_drag(self, e):
        if self._details_drag and self._details_win is not None:
            try:
                outer = user32.GetParent(self._details_win.winfo_id()) or self._details_win.winfo_id()
                nx = e.x_root - self._details_drag[0]
                ny = e.y_root - self._details_drag[1]
                user32.SetWindowPos(outer, HWND_TOPMOST, int(nx), int(ny), 0, 0, 0x0001 | 0x0010)
            except Exception:
                pass

    def _details_on_release(self, _e):
        self._details_drag = None

    def _manual_refresh_details(self):
        if not self._details_refreshing:
            self._details_refreshing = True
            self.trigger_refresh()
            self._render_details_body()
            # 兜底：若长时间未返回结果也恢复按钮可点状态
            self.root.after(10000, self._clear_details_refreshing)

    def _clear_details_refreshing(self):
        self._details_refreshing = False
        if self._details_win is not None:
            try:
                if self._details_win.winfo_exists():
                    self._render_details_body()
            except Exception:
                pass

    def _close_details(self):
        win = self._details_win
        self._details_win = None
        self._details_canvas = None
        self._details_img_refs = []
        self._details_hot = []
        self._details_hover = None
        self._details_drag = None
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
        # 详情弹窗用完即释放：回收它持有的 PhotoImage 和画布内存
        trim_working_set()

    def _position_details_window(self, win, force=False):
        try:
            if win is None or not win.winfo_exists():
                return
            win.update_idletasks()
            outer = user32.GetParent(win.winfo_id()) or win.winfo_id()
            ww = int(getattr(win, "_req_w", 440))
            wh = int(getattr(win, "_req_h", 360))
            r = RECT()
            user32.GetWindowRect(c_void_p(self.hwnd), byref(r))
            sw = user32.GetSystemMetrics(0)
            sh = user32.GetSystemMetrics(1)
            cur = RECT()
            user32.GetWindowRect(c_void_p(outer), byref(cur))
            tx = max(8, min(r.left + 15 - ww // 2, sw - ww - 8))
            ty = max(8, min(r.top - wh - 12, sh - wh - 48))
            # 非高度变化且非首次打开时保留用户拖动后的横向位置
            if not force and cur.right > cur.left and abs(cur.bottom - cur.top - wh) < 4:
                return
            user32.SetWindowPos(outer, HWND_TOPMOST, int(tx), int(ty), ww, wh, 0x0040 | 0x0010)
        except tk.TclError:
            pass
        except Exception:
            diag_log("_position_details_window error", exc_info=True)

    def _hw_palette(self):
        """华为“设备电量”卡片浅色配色（纯白大圆角卡片 + 浅灰底 + 华为绿）。"""
        return {
            "win_bg": "#F2F3F5",
            "card": "#FFFFFF",
            "card_hover": "#F7F8FA",
            "fg": "#1D2129",
            "icon_dark": "#2B2E33",
            "sub": "#8C919B",
            "divider": "#F0F1F4",
            "green": "#4AC24F",
            "green_dark": "#35A13A",
            "green_hover": "#3EB647",
            "red": "#FA5151",
            "track": "#ECEEF2",
            "seg_track": "#E4E6EB",
            "icon_hover_bg": "#E5E7EC",
            "btn_gray": "#E6E8ED",
            "btn_gray_hover": "#DADCE2",
        }

    def _hw_batt_photo(self, lvl, fill_hex):
        from PIL import ImageTk
        key = ("hw_batt", int(lvl) if lvl is not None else -1, fill_hex)
        if key not in self._bg_img_cache:
            cache_put(self._bg_img_cache, key, ImageTk.PhotoImage(_render_hw_battery(28, 14, lvl, fill_hex)))
        return self._bg_img_cache[key]

    def _ring_photo_cached(self, size_px, stroke_px, lvl, ring_hex, track_hex):
        from PIL import ImageTk
        key = ("hw_ring", size_px, stroke_px, int(lvl) if lvl is not None else -1, ring_hex, track_hex)
        if key not in self._bg_img_cache:
            cache_put(self._bg_img_cache, key, ImageTk.PhotoImage(_render_ring_photo(size_px, stroke_px, lvl, ring_hex, track_hex)))
        return self._bg_img_cache[key]

    def _hw_badge_photo(self, px):
        from PIL import ImageTk
        key = ("hw_badge", px)
        if key not in self._bg_img_cache:
            cache_put(self._bg_img_cache, key, ImageTk.PhotoImage(_render_hw_header_badge(px)))
        return self._bg_img_cache[key]

    def _render_details_body(self):
        win = self._details_win
        cv = self._details_canvas
        if win is None or cv is None:
            return
        try:
            if not win.winfo_exists() or not cv.winfo_exists():
                return
        except Exception:
            return

        hp = self._hw_palette()
        W = 440
        f_title = tkfont.Font(family="Microsoft YaHei UI", size=12, weight="bold")
        f_sec = tkfont.Font(family="Microsoft YaHei UI", size=10, weight="bold")
        f_name = tkfont.Font(family="Microsoft YaHei UI", size=10)
        f_sub = tkfont.Font(family="Microsoft YaHei UI", size=8)
        f_pct = tkfont.Font(family="Segoe UI", size=10, weight="bold")
        f_ring_pct = tkfont.Font(family="Segoe UI", size=12, weight="bold")
        f_seg = tkfont.Font(family="Microsoft YaHei UI", size=9)
        f_seg_on = tkfont.Font(family="Microsoft YaHei UI", size=9, weight="bold")
        f_btn = tkfont.Font(family="Microsoft YaHei UI", size=9)

        with self.data_lock:
            data = list(self.data)
        ts = getattr(self, "_last_update_ts", None)
        ts_txt = time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "--:--:--"
        auto_on = self._auto_refresh_enabled()
        style = self.cfg.get("details_style", "list")
        if style not in ("list", "ring"):
            style = "list"
        hover = self._details_hover

        def batt_col(lvl):
            if lvl is not None and lvl <= 20:
                return hp["red"]
            return hp["green"]

        # 卡片高度计算
        top_y = 72
        if style == "ring":
            per_row = 4
            rows = max(1, (len(data) + per_row - 1) // per_row) if data else 1
            body_h = (rows * 138) if data else 76
            card_h = 56 + body_h + 6
        else:
            row_h = 58
            card_h = (12 + len(data) * row_h) if data else 108
        fy = top_y + card_h + 14
        H = fy + 52
        win._req_w, win._req_h = W, H
        cv.configure(bg=hp["win_bg"], width=W, height=H)
        cv.delete("all")
        self._details_hot = []
        refs = self._details_img_refs

        # ---------- 顶部标题栏（可拖动） ----------
        cv.create_image(20, 16, image=self._hw_badge_photo(28), anchor="nw")
        cv.create_text(56, 30, text="电量助手", anchor="w", fill=hp["fg"], font=f_title)
        cv.create_text(22, 56, text=f"最近更新 {ts_txt}" + (" · 自动刷新中" if auto_on else " · 已暂停自动刷新"),
                       anchor="w", fill=hp["sub"], font=f_sub)

        # 华为“服务/我的”式分段胶囊：[列表 | 圆环]
        seg_w, seg_h, seg_y = 126, 28, 16
        seg_x0 = W - 232
        cv.create_image(seg_x0, seg_y, image=self._round_photo(seg_w, seg_h, hp["seg_track"], None, 14), anchor="nw")
        half = seg_w / 2.0
        for idx_s, (label, act, key_s) in enumerate((("列表", "seg_list", "list"), ("圆环", "seg_ring", "ring"))):
            on = (style == key_s)
            sx = seg_x0 + idx_s * half
            if on:
                cv.create_image(sx + 3, seg_y + 3, image=self._round_photo(half - 6, seg_h - 6, "#FFFFFF", None, 11), anchor="nw")
            elif hover == act:
                cv.create_image(sx + 3, seg_y + 3, image=self._round_photo(half - 6, seg_h - 6, "#ECEEF2", None, 11), anchor="nw")
            cv.create_text(sx + half / 2.0, seg_y + seg_h / 2.0, text=label,
                           fill=hp["fg"] if on else hp["sub"], font=f_seg_on if on else f_seg)
            self._details_hot.append((sx, seg_y, sx + half, seg_y + seg_h, act))

        # 右上角刷新图标按钮（自绘圆弧线 + 小箭头，清晰锐利）
        r_cx, r_cy = W - 76, 30
        if hover == "refresh":
            cv.create_image(r_cx - 14, r_cy - 14, image=self._round_photo(28, 28, hp["icon_hover_bg"], None, 14), anchor="nw")
        rc = hp["green_dark"] if (self._details_refreshing or hover == "refresh") else "#4E535C"
        from PIL import ImageTk
        key_r = ("hw_refresh", rc)
        if key_r not in self._bg_img_cache:
            self._bg_img_cache[key_r] = ImageTk.PhotoImage(_render_refresh_icon(20, rc))
        cv.create_image(r_cx, r_cy, image=self._bg_img_cache[key_r], anchor="center")
        self._details_hot.append((r_cx - 15, r_cy - 15, r_cx + 15, r_cy + 15, "refresh"))

        # 右上角关闭图标按钮（浅灰圆底 + 自绘细线叉）
        c_cx, c_cy = W - 32, 30
        if hover == "close":
            cv.create_image(c_cx - 14, c_cy - 14, image=self._round_photo(28, 28, hp["icon_hover_bg"], None, 14), anchor="nw")
        xc = "#3A3E45" if hover == "close" else "#7A808A"
        cv.create_line(c_cx - 4.5, c_cy - 4.5, c_cx + 4.5, c_cy + 4.5, fill=xc, width=1.6, capstyle="round")
        cv.create_line(c_cx - 4.5, c_cy + 4.5, c_cx + 4.5, c_cy - 4.5, fill=xc, width=1.6, capstyle="round")
        self._details_hot.append((c_cx - 15, c_cy - 15, c_cx + 15, c_cy + 15, "close"))

        # ---------- 主体纯白大圆角卡片 ----------
        card_w = W - 32
        cv.create_image(16, top_y, image=self._round_photo(card_w, card_h, hp["card"], None, 22), anchor="nw")
        refs.clear()

        if not data:
            cv.create_text(W // 2, top_y + (card_h / 2 - 16), text="暂未读取到设备电量",
                           fill=hp["fg"], font=f_sec)
            cv.create_text(W // 2, top_y + (card_h / 2 + 14),
                           text="确认耳机/鼠标已开机连接；鼠标休眠时轻动一下即可恢复读数",
                           fill=hp["sub"], font=f_sub)
        elif style == "ring":
            # 卡片内小标题（与截图下方“设备电量”卡片一致）
            cv.create_image(32, top_y + 16, image=self._hw_badge_photo(22), anchor="nw")
            cv.create_text(62, top_y + 27, text="设备电量", anchor="w", fill=hp["fg"], font=f_sec)
            if len(data) > 4:
                cv.create_text(W - 32, top_y + 27, text=f"共 {len(data)} 台", anchor="e", fill=hp["sub"], font=f_sub)

            cols = max(1, min(4, len(data)))
            slot_w = (card_w - 28) / cols  # 1~4 台在卡片内均匀铺开
            grid_x0 = 16 + 14
            ring_d = 78
            ring_s = 7
            for idx, it in enumerate(data):
                r_i, c_i = divmod(idx, 4)
                row_cx = grid_x0 + slot_w * (c_i + 0.5)
                ring_cy = top_y + 56 + 52 + r_i * 138
                lvl = it.get("level")
                col = batt_col(lvl)
                cv.create_image(row_cx, ring_cy,
                                image=self._ring_photo_cached(ring_d, ring_s, lvl, col, hp["track"]),
                                anchor="center")
                # 圆环中心简洁深色设备图标（不套方盒，干净通透）
                cv.create_image(row_cx, ring_cy,
                                image=self._icon_photo(it.get("kind", "device"), 26, hp["icon_dark"]),
                                anchor="center")
                # 圆环正下方百分比 + 设备名
                pct_txt = f"{'~' if it.get('approx') else ''}{lvl}%" if lvl is not None else "--"
                py = ring_cy + ring_d / 2 + 20
                cv.create_text(row_cx, py, text=pct_txt, fill=hp["fg"], font=f_ring_pct)
                name_short = self._fit_text(str(it.get("name", "")), f_sub, slot_w - 8)
                cv.create_text(row_cx, py + 21, text=name_short, fill=hp["sub"], font=f_sub)
                # 充电中的小闪电放在圆环右上角
                if it.get("charging"):
                    cv.create_image(row_cx + ring_d / 2 - 5, ring_cy - ring_d / 2 + 5,
                                    image=self._icon_photo("bolt", 14, hp["green_dark"]), anchor="center")
        else:
            # 华为悬浮卡片列表：左深色设备图标 + 名称 | 右百分比 + 绿色小电池图标 + 细分隔线
            row_h = 58
            x_left_icon = 44
            x_text = 72
            for idx, it in enumerate(data):
                r_top = top_y + 6 + idx * row_h
                cy = r_top + row_h / 2
                lvl = it.get("level")
                # 简洁深色设备剪影（与华为悬浮卡片一致）
                cv.create_image(x_left_icon, cy,
                                image=self._icon_photo(it.get("kind", "device"), 24, hp["icon_dark"]),
                                anchor="center")
                # 设备名称（右侧给百分比与小电池留足空间）
                right_reserved = 122 if it.get("charging") else 108
                name_max_w = (W - 16 - right_reserved) - x_text
                name_txt = self._fit_text(str(it.get("name", "")), f_name, max(60, name_max_w))
                cv.create_text(x_text, cy, text=name_txt, anchor="w", fill=hp["fg"], font=f_name)
                # 未在任务栏显示的小提示（弱化灰字跟在后面）
                hidden_set = set(self.cfg.get("hidden_names") or [])
                if it["name"] in hidden_set:
                    nx = x_text + f_name.measure(name_txt) + 8
                    cv.create_text(nx, cy + 1, text="未显示", anchor="w", fill=hp["sub"], font=f_sub)

                # 右侧小电池图标（右对齐到卡片内边距）
                batt_cx = W - 16 - 44  # 电池中心 x
                pct_right = batt_cx - 24
                approx = "~" if it.get("approx") else ""
                pct_txt = f"{approx}{lvl}%" if lvl is not None else "--"
                cv.create_text(pct_right, cy, text=pct_txt, anchor="e", fill=hp["fg"], font=f_pct)
                cv.create_image(batt_cx, cy, image=self._hw_batt_photo(lvl, batt_col(lvl)), anchor="center")
                if it.get("charging"):
                    # 充电闪电紧贴电池右侧
                    cv.create_image(W - 16 - 20, cy,
                                    image=self._icon_photo("bolt", 13, hp["green_dark"]), anchor="center")

                # 细分隔线（从设备名左侧对齐处延伸到右侧内边距）
                if idx < len(data) - 1:
                    y_div = r_top + row_h
                    cv.create_line(x_text - 4, y_div, W - 16 - 22, y_div, fill=hp["divider"], width=1)

        # ---------- 底部：自动刷新开关 + 胶囊按钮 ----------
        cv.create_image(22, fy + 13, image=self._switch_photo(38, 22, hp["green"], "#CFD3DB", auto_on), anchor="nw")
        cv.create_text(68, fy + 24, text="自动刷新", anchor="w", fill=hp["fg"], font=f_btn)
        sub_hint = f"每 {self.cfg.get('refresh_sec', 20)} 秒" if auto_on else "已暂停"
        cv.create_text(130, fy + 24, text=sub_hint, anchor="w", fill=hp["sub"], font=f_sub)
        self._details_hot.append((18, fy + 6, 226, fy + 42, "switch"))

        # 立即刷新胶囊按钮（华为绿实心）
        rb_x1, rb_x0 = W - 100, W - 198
        r_hover = hover == "refresh"
        r_fill = hp["green_hover"] if r_hover else hp["green"]
        cv.create_image(rb_x0, fy + 8, image=self._round_photo(rb_x1 - rb_x0, 32, r_fill, None, 16), anchor="nw")
        cv.create_text((rb_x0 + rb_x1) / 2, fy + 24,
                       text="读取中…" if self._details_refreshing else "立即刷新",
                       fill="#FFFFFF", font=f_btn)
        self._details_hot.append((rb_x0, fy + 6, rb_x1, fy + 42, "refresh"))

        # 关闭胶囊按钮（浅灰）
        cb_x0, cb_x1 = W - 92, W - 20
        cb_fill = hp["btn_gray_hover"] if hover == "closebtn" else hp["btn_gray"]
        cv.create_image(cb_x0, fy + 8, image=self._round_photo(cb_x1 - cb_x0, 32, cb_fill, None, 16), anchor="nw")
        cv.create_text((cb_x0 + cb_x1) / 2, fy + 24, text="关闭", fill=hp["fg"], font=f_btn)
        self._details_hot.append((cb_x0, fy + 6, cb_x1, fy + 42, "closebtn"))

        win.geometry(f"{W}x{H}")
        self._position_details_window(win)

    # ----- Threads -----
    def _reader_loop(self):
        while not self.stop_event.is_set():
            manual = self.manual_refresh_req.is_set()
            if manual:
                self.manual_refresh_req.clear()
                self.force_refresh.clear()
            elif not self._auto_refresh_enabled():
                # 自动刷新关闭：暂停一切后台硬件读取，每 0.5s 检查一次开关
                self.force_refresh.wait(0.5)
                if self.force_refresh.is_set() and not self.manual_refresh_req.is_set():
                    self.force_refresh.clear()
                continue
            t0 = time.time()
            try:
                items = collect_all(self.reader)
                self.ui_queue.put(("data", (items, time.time())))
            except Exception as _e:
                diag_log("reader_loop collect error: %r" % (_e,))
            interval = self.cfg.get("refresh_sec", 20)
            if not self.reader.hidpp_cache:
                # 尚未锁定 HID++ 设备（如鼠标首轮未响应）时缩短重试间隔到 8 秒
                interval = min(interval, 8)
            waited = time.time() - t0
            while waited < interval:
                if self.stop_event.is_set():
                    return
                if not self._auto_refresh_enabled() and not self.manual_refresh_req.is_set():
                    break
                if self.force_refresh.is_set():
                    self.force_refresh.clear()
                    break
                time.sleep(0.2)
                waited += 0.2

    def _poll_ui_queue(self):
        got_data = False
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "data":
                    items, ts = payload
                    self._last_update_ts = ts
                    self._details_refreshing = False
                    with self.data_lock:
                        self.data = items
                    self.draw()
                    if self._details_win is not None:
                        self._render_details_body()
                    got_data = True
        except queue.Empty:
            pass
        if got_data:
            # 每轮硬件扫描+重绘后回收一次：清掉临时 PIL 图/GDI 缓冲并把冷页还给系统
            trim_working_set()
        if not self.stop_event.is_set():
            self.root.after(120, self._poll_ui_queue)

    # ----- System Tray -----
    def _start_tray_icon(self):
        try:
            import pystray
            from PIL import Image, ImageDraw

            icon_path = resource_path("app.png")
            if os.path.exists(icon_path):
                img = Image.open(icon_path).convert("RGBA").resize((64, 64), Image.LANCZOS)
            else:
                img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
                d = ImageDraw.Draw(img)
                d.rounded_rectangle([4, 14, 52, 50], radius=8, outline=(120, 120, 120), width=4)
                d.rectangle([53, 24, 60, 40], fill=(120, 120, 120))
                d.rectangle([12, 22, 38, 42], fill=(76, 195, 138))

            menu = pystray.Menu(
                pystray.MenuItem("打开电量详情", lambda icon, item: self.root.after(0, lambda: self.open_details(refresh=True)), default=True),
                pystray.MenuItem("立即刷新", lambda icon, item: self.trigger_refresh()),
                pystray.MenuItem("吸附到托盘左侧", lambda icon, item: self.root.after(0, self.snap_to_tray)),
                pystray.MenuItem("切换外观主题", lambda icon, item: self.root.after(0, self.toggle_theme)),
                pystray.MenuItem("退出", lambda icon, item: self.root.after(0, self.quit)),
            )
            self.tray_icon = pystray.Icon("BatteryWidget", img, "电量助手", menu)
            self.tray_icon.run_detached()
        except Exception:
            self.tray_icon = None

    def _on_root_close_request(self):
        # 主挂件无传统关闭按钮；拦截外部 WM_CLOSE，避免静默退出主循环
        diag_log("root WM_DELETE_WINDOW intercepted (ignored)", stack=True)
        try:
            self.open_details(refresh=False)
        except Exception:
            pass

    def _on_tk_callback_error(self, exc, val, tb):
        try:
            msg = "".join(_traceback.format_exception(exc, val, tb))
        except Exception:
            msg = repr(val)
        diag_log("TK CALLBACK EXCEPTION: %r" % (val,), )
        try:
            with open(DIAG_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except Exception:
            pass

    def _on_any_destroy(self, event):
        try:
            if event.widget == self.root:
                diag_log("ROOT <Destroy> EVENT - mainloop will end!", stack=True)
        except Exception:
            pass

    def quit(self):
        diag_log("quit() CALLED - explicit exit requested", stack=True)
        self.stop_event.set()
        try:
            if self.tray_icon is not None:
                self.tray_icon.stop()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        try:
            self.root.mainloop()
            diag_log("root.mainloop() returned normally")
        except Exception:
            diag_log("root.mainloop() raised exception", exc_info=True)
            raise


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        out = os.path.join(os.environ.get("TEMP", DATA_DIR), "bw_selftest.json")
        try:
            eng = LogitechEngine()
            items = collect_all(eng)
            payload = {"ok": True, "count": len(items), "frozen": getattr(sys, "frozen", False), "items": items}
        except Exception as exc:
            payload = {"ok": False, "error": repr(exc)}
        with open(out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        raise SystemExit(0)
    kernel32.CreateMutexW.argtypes = [c_void_p, w.BOOL, w.LPCWSTR]
    kernel32.CreateMutexW.restype = c_void_p
    _mutex = kernel32.CreateMutexW(None, False, "Local\\BatteryWidgetSingleton")
    if ctypes.get_last_error() == 183:
        signal_show_details()
        raise SystemExit(0)

    # 无窗打包时确保 stdout/stderr 非 None；开启 faulthandler 捕获 C 层崩溃
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    _fh_bin = open(CRASH_LOG_PATH, "ab")
    faulthandler.enable(file=_fh_bin)
    diag_log("=== PROCESS START === frozen=%s python=%s argv=%r" % (getattr(sys, "frozen", False), sys.version.split()[0], sys.argv))
    atexit.register(lambda: diag_log("atexit: Python process exiting"))
    _orig_excepthook = sys.excepthook
    def _excepthook(exc, val, tb):
        diag_log("UNHANDLED SYS EXCEPTION: %r" % (val,))
        try:
            with open(DIAG_LOG_PATH, "a", encoding="utf-8") as f:
                f.write("".join(_traceback.format_exception(exc, val, tb)) + "\n")
        except Exception:
            pass
        _orig_excepthook(exc, val, tb)
    sys.excepthook = _excepthook
    _orig_thread_excepthook = threading.excepthook
    def _thread_excepthook(args):
        diag_log("UNHANDLED THREAD EXCEPTION in %s" % getattr(args.thread, "name", "?"))
        try:
            with open(DIAG_LOG_PATH, "a", encoding="utf-8") as f:
                f.write("".join(_traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)) + "\n")
        except Exception:
            pass
        _orig_thread_excepthook(args)
    threading.excepthook = _thread_excepthook

    app = BatteryWidget()
    app.run()
