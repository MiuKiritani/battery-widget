"""一键打包电量助手：依次构建主程序(onedir)、安装器(onefile)和便携版(onefile)。

用法：
    python build.py

产物输出到 release/ 目录：
    BatteryWidget-Setup-1.0.0.exe     安装包
    BatteryWidget-Portable-1.0.0.exe  便携版
"""
import os
import shutil
import subprocess
import sys
import zipfile

BASE = os.path.dirname(os.path.abspath(__file__))
RELEASE = os.path.join(BASE, "release")
BUILD_ROOT = os.path.join(BASE, "build_release")


def pyinstaller(extra_args, script):
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--icon", os.path.join(BASE, "app.ico"),
        "--add-data", os.path.join(BASE, "app.ico") + ";.",
        "--add-data", os.path.join(BASE, "app.png") + ";.",
        "--collect-submodules", "winrt",
        "--hidden-import", "pystray._win32",
        "--version-file", os.path.join(BASE, "version_info.txt"),
        "--distpath", os.path.join(BUILD_ROOT, "dist"),
        "--workpath", os.path.join(BUILD_ROOT, "work"),
        "--specpath", os.path.join(BUILD_ROOT, "spec"),
    ] + extra_args + [script]
    subprocess.run(cmd, cwd=BASE, check=True)


def main():
    os.makedirs(RELEASE, exist_ok=True)
    # 1. 主程序 onedir
    pyinstaller(["--windowed", "--name", "BatteryWidget"], os.path.join(BASE, "battery_widget.pyw"))
    onedir = os.path.join(BUILD_ROOT, "dist", "BatteryWidget")
    assert os.path.isfile(os.path.join(onedir, "BatteryWidget.exe")), "onedir build missing"

    # 2. 安装器（内嵌 onedir 作为 payload_app）
    pyinstaller(
        [
            "--onefile", "--windowed", "--name", "BatteryWidgetSetup",
            "--add-data", onedir + ";payload_app",
            "--hidden-import", "win32com.client",
        ],
        os.path.join(BASE, "installer_app.py"),
    )

    # 3. 便携版 onefile
    pyinstaller(
        ["--onefile", "--windowed", "--name", "BatteryWidgetPortable"],
        os.path.join(BASE, "battery_widget.pyw"),
    )

    dist_dir = os.path.join(BUILD_ROOT, "dist")
    setup_dst = os.path.join(RELEASE, "BatteryWidget-Setup-1.0.0.exe")
    port_dst = os.path.join(RELEASE, "BatteryWidget-Portable-1.0.0.exe")
    shutil.copy2(os.path.join(dist_dir, "BatteryWidgetSetup.exe"), setup_dst)
    shutil.copy2(os.path.join(dist_dir, "BatteryWidgetPortable.exe"), port_dst)

    zip_path = os.path.join(RELEASE, "BatteryWidget-v1.0.0.zip")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.write(setup_dst, arcname=os.path.basename(setup_dst))
        z.write(port_dst, arcname=os.path.basename(port_dst))
        readme = os.path.join(RELEASE, "使用说明.txt")
        if os.path.isfile(readme):
            z.write(readme, arcname="使用说明.txt")

    shutil.rmtree(BUILD_ROOT, ignore_errors=True)
    print("Build complete:")
    print(" ", setup_dst)
    print(" ", port_dst)
    print(" ", zip_path)


if __name__ == "__main__":
    main()
