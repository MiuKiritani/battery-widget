# -*- coding: utf-8 -*-
"""
电量助手 - 图形化安装/卸载程序（独立 exe，无需管理员权限）
支持：
  双击运行              打开图形安装向导
  /S 或 --silent        静默安装（创建桌面快捷方式，不自启）
  --uninstall [/S]      卸载（/S 表示静默）
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import winreg

INSTALL_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Programs", "BatteryWidget")
APP_EXE_NAME = "BatteryWidget.exe"
APP_CN_NAME = "电量助手"
VERSION = "1.1.4"
RUN_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
UNINST_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\BatteryWidget"


def resource_path(name):
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, name)


def installed_exe():
    return os.path.join(INSTALL_DIR, APP_EXE_NAME)


def is_installed():
    return os.path.exists(installed_exe())


def stop_running_app():
    # 关闭正在运行的电量助手主程序
    try:
        subprocess.run(
            ["taskkill", "/F", "/IM", APP_EXE_NAME],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
        )
    except Exception:
        pass


def make_shortcut(lnk_path, target, work_dir, icon_path):
    import win32com.client
    shell = win32com.client.Dispatch("WScript.Shell")
    sc = shell.CreateShortCut(lnk_path)
    sc.TargetPath = target
    sc.WorkingDirectory = work_dir
    sc.IconLocation = icon_path
    sc.Description = "电量助手 - 实时显示耳机/鼠标等外设电量"
    sc.save()


def desktop_dir():
    import winreg as _wr
    try:
        with _wr.OpenKey(_wr.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
            v, _ = _wr.QueryValueEx(k, "Desktop")
            return os.path.expandvars(v)
    except Exception:
        return os.path.join(os.path.expanduser("~"), "Desktop")


def start_menu_dir():
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs")


def is_autostart_currently_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY, 0, winreg.KEY_QUERY_VALUE) as k:
            val, _ = winreg.QueryValueEx(k, "BatteryWidget")
            return bool(val)
    except Exception:
        return False


def set_autostart(enable):
    target_cmd = f'"{installed_exe()}"'
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY, 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as k:
        if enable:
            winreg.SetValueEx(k, "BatteryWidget", 0, winreg.REG_SZ, target_cmd)
        else:
            try:
                val, _ = winreg.QueryValueEx(k, "BatteryWidget")
                if "BatteryWidget" in val:
                    winreg.DeleteValue(k, "BatteryWidget")
            except FileNotFoundError:
                pass


def register_uninstall_entry(installer_copy_path):
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINST_REG_KEY) as k:
        winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, APP_CN_NAME)
        winreg.SetValueEx(k, "DisplayVersion", 0, winreg.REG_SZ, VERSION)
        winreg.SetValueEx(k, "Publisher", 0, winreg.REG_SZ, "BatteryWidget")
        winreg.SetValueEx(k, "DisplayIcon", 0, winreg.REG_SZ, installed_exe() + ",0")
        winreg.SetValueEx(k, "InstallLocation", 0, winreg.REG_SZ, INSTALL_DIR)
        winreg.SetValueEx(k, "UninstallString", 0, winreg.REG_SZ, f'"{installer_copy_path}" --uninstall')
        winreg.SetValueEx(k, "QuietUninstallString", 0, winreg.REG_SZ, f'"{installer_copy_path}" --uninstall /S')
        winreg.SetValueEx(k, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(k, "NoRepair", 0, winreg.REG_DWORD, 1)


def perform_install(desktop_shortcut=True, autostart=False):
    stop_running_app()
    time.sleep(0.6)
    src_dir = resource_path("payload_app")
    if not os.path.isdir(src_dir):
        raise RuntimeError("安装包内未找到程序文件 payload_app")

    # 清理旧版本目录后重新复制（干净更新）
    if os.path.isdir(INSTALL_DIR):
        shutil.rmtree(INSTALL_DIR, ignore_errors=True)
    os.makedirs(INSTALL_DIR, exist_ok=True)
    shutil.copytree(src_dir, INSTALL_DIR, dirs_exist_ok=True)

    # 把自己复制为目录内的 Uninstall.exe，保证系统卸载入口长期有效
    if getattr(sys, "frozen", False):
        uninstaller_copy = os.path.join(INSTALL_DIR, "Uninstall.exe")
        shutil.copy2(sys.executable, uninstaller_copy)
    else:
        uninstaller_copy = sys.argv[0]

    if desktop_shortcut:
        make_shortcut(os.path.join(desktop_dir(), f"{APP_CN_NAME}.lnk"), installed_exe(), INSTALL_DIR, installed_exe())
    else:
        try:
            os.remove(os.path.join(desktop_dir(), f"{APP_CN_NAME}.lnk"))
        except OSError:
            pass

    try:
        make_shortcut(os.path.join(start_menu_dir(), f"{APP_CN_NAME}.lnk"), installed_exe(), INSTALL_DIR, installed_exe())
    except Exception:
        pass

    set_autostart(autostart)
    register_uninstall_entry(uninstaller_copy)
    return installed_exe()


def perform_uninstall():
    stop_running_app()
    time.sleep(0.6)
    set_autostart(False)
    for p in (os.path.join(desktop_dir(), f"{APP_CN_NAME}.lnk"), os.path.join(start_menu_dir(), f"{APP_CN_NAME}.lnk")):
        try:
            os.remove(p)
        except OSError:
            pass
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall", 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteKey(k, "BatteryWidget")
    except Exception:
        pass

    # 删除安装目录（当前运行的 Uninstall.exe 最后由延迟命令清理）
    exe_lower = os.path.abspath(sys.executable).lower()
    if exe_lower.startswith(os.path.abspath(INSTALL_DIR).lower()):
        for name in os.listdir(INSTALL_DIR):
            if name.lower() == "uninstall.exe":
                continue
            p = os.path.join(INSTALL_DIR, name)
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    os.remove(p)
            except OSError:
                pass
        # 复制自身到临时目录启动纯 Python 清理器，由它在原卸载器退出后删除整个安装目录
        tmp_cleaner = os.path.join(
            tempfile.gettempdir(), f"BWUninstallCleaner_{int(time.time() * 1000)}.exe"
        )
        try:
            shutil.copy2(sys.executable, tmp_cleaner)
            subprocess.Popen(
                [tmp_cleaner, "--cleaner", INSTALL_DIR],
                creationflags=0x08000000, close_fds=True,
            )
        except Exception:
            pass
    else:
        shutil.rmtree(INSTALL_DIR, ignore_errors=True)


def run_gui():
    import tkinter as tk
    from tkinter import messagebox
    from PIL import Image, ImageTk

    root = tk.Tk()
    root.title(f"{APP_CN_NAME} 安装程序")
    root.resizable(False, False)
    root.configure(bg="#FFFFFF")
    try:
        root.iconbitmap(resource_path("app.ico"))
    except Exception:
        pass

    W, H = 480, 380
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{W}x{H}+{(sw - W) // 2}+{(sh - H) // 2}")

    installed = is_installed()
    desktop_var = tk.BooleanVar(value=True)
    auto_var = tk.BooleanVar(value=is_autostart_currently_enabled())
    status_var = tk.StringVar(value="已安装旧版本，可直接覆盖更新。" if installed else "准备就绪（无需管理员权限）。")

    header = tk.Frame(root, bg="#FFFFFF")
    header.pack(fill="x", padx=26, pady=(24, 12))

    try:
        icon_img = Image.open(resource_path("app.png")).convert("RGBA").resize((56, 56), Image.LANCZOS)
        icon_ph = ImageTk.PhotoImage(icon_img)
        tk.Label(header, image=icon_ph, bg="#FFFFFF", bd=0).pack(side="left")
        root._icon_ph = icon_ph
    except Exception:
        pass

    title_box = tk.Frame(header, bg="#FFFFFF")
    title_box.pack(side="left", padx=14)
    tk.Label(title_box, text=f"{APP_CN_NAME}  v{VERSION}", bg="#FFFFFF", fg="#1B1F24", font=("Microsoft YaHei UI", 16, "bold")).pack(anchor="w")
    tk.Label(title_box, text="在任务栏上精致显示耳机、鼠标及其他外设电量", bg="#FFFFFF", fg="#666666", font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=(4, 0))

    body = tk.Frame(root, bg="#FFFFFF")
    body.pack(fill="x", padx=28, pady=10)

    tk.Label(body, text="安装位置", bg="#FFFFFF", fg="#444444", font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w")
    tk.Label(body, text=INSTALL_DIR, bg="#F6F7F8", fg="#555555", font=("Segoe UI", 9), anchor="w", padx=8, pady=6).pack(fill="x", pady=(4, 12))

    tk.Checkbutton(body, text="创建桌面快捷方式", variable=desktop_var, bg="#FFFFFF", activebackground="#FFFFFF", font=("Microsoft YaHei UI", 10)).pack(anchor="w")
    tk.Checkbutton(body, text="开机自动启动电量助手", variable=auto_var, bg="#FFFFFF", activebackground="#FFFFFF", font=("Microsoft YaHei UI", 10)).pack(anchor="w", pady=(4, 0))

    tk.Label(root, textvariable=status_var, bg="#FFFFFF", fg="#2E8B57", font=("Microsoft YaHei UI", 9)).pack(anchor="w", padx=28, pady=(8, 0))

    btns = tk.Frame(root, bg="#FFFFFF")
    btns.pack(side="bottom", fill="x", padx=26, pady=20)

    def do_install():
        try:
            btn_install.configure(state="disabled")
            status_var.set("正在安装...")
            root.update_idletasks()
            exe = perform_install(desktop_var.get(), auto_var.get())
            status_var.set("安装完成！已为你启动电量助手。")
            btn_install.configure(text="完成", state="normal", command=root.destroy)
            try:
                subprocess.Popen([exe], cwd=INSTALL_DIR, creationflags=0x00000008 | 0x00000200, close_fds=True)
            except Exception:
                pass
        except Exception as e:
            status_var.set("安装失败")
            messagebox.showerror("安装失败", str(e), parent=root)
            btn_install.configure(state="normal")

    def do_uninstall():
        if not messagebox.askyesno("卸载电量助手", "确定要卸载电量助手并移除桌面图标吗？", parent=root):
            return
        try:
            perform_uninstall()
            messagebox.showinfo("卸载完成", "电量助手已卸载。", parent=root)
            root.destroy()
        except Exception as e:
            messagebox.showerror("卸载失败", str(e), parent=root)

    btn_install = tk.Button(
        btns, text="更新安装" if installed else "立即安装", command=do_install,
        bg="#2EA36B", fg="white", activebackground="#268A59", activeforeground="white",
        font=("Microsoft YaHei UI", 10, "bold"), relief="flat", width=12, height=2, cursor="hand2", bd=0,
    )
    btn_install.pack(side="right")

    if installed:
        tk.Button(
            btns, text="卸载", command=do_uninstall,
            bg="#F2F3F5", fg="#444444", font=("Microsoft YaHei UI", 10), relief="flat", width=8, height=2, bd=0,
        ).pack(side="left")

    root.mainloop()


if __name__ == "__main__":
    if "--cleaner" in sys.argv:
        # 纯 Python 清理器：等待原卸载器退出后删除安装目录，并清理临时自身
        idx = sys.argv.index("--cleaner")
        target_dir = sys.argv[idx + 1]
        for _ in range(60):
            try:
                shutil.rmtree(target_dir, ignore_errors=True)
            except Exception:
                pass
            if not os.path.exists(target_dir):
                break
            time.sleep(2)
        try:
            import ctypes
            # 标记临时清理器在下次重启时删除（运行中的自身无法立即删除）
            ctypes.windll.kernel32.MoveFileExW(sys.executable, None, 0x4)
        except Exception:
            pass
        raise SystemExit(0)

    args = [a.lower() for a in sys.argv[1:]]
    silent = ("/s" in args) or ("--silent" in args)
    if "--uninstall" in args:
        perform_uninstall()
        if not silent:
            import tkinter.messagebox as mb
            mb.showinfo("电量助手", "卸载完成")
        raise SystemExit(0)
    if silent:
        perform_install(desktop_shortcut=True, autostart=is_autostart_currently_enabled())
        try:
            subprocess.Popen([installed_exe()], cwd=INSTALL_DIR, creationflags=0x00000008 | 0x00000200, close_fds=True)
        except Exception:
            pass
        raise SystemExit(0)
    run_gui()
