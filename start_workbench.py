#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
个人工作台启动器（v2 · 2026-12-11）
- 服务已在跑：直接打开页面
- 没在跑：以独立后台进程启动 server.py，等它就绪后再打开页面
- 起不来：把错误打出来并停留，不再静默失败
- 【唤醒链路 · 2026-12-11 二次修复】启动器不再拉 --persist 常驻守夜：
  只写 wake_status.json=pending_session_wake，由会话侧武装非 persist 守夜，
  命中即退出并用「进程退出事件」唤起主会话。

用法：python start_workbench.py [--no-open]
端口与 server.py 一致，取环境变量 WORKBENCH_PORT（默认 8765）。
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get('WORKBENCH_PORT', '8765'))
URL = 'http://127.0.0.1:%d/' % PORT
PING = URL + 'api/ping'
LOG = os.path.join(ROOT, 'server_run.log')
WAKE = os.path.join(ROOT, 'wake_watch.py')
HEARTBEAT = os.path.join(ROOT, 'wake_heartbeat.json')
WAKE_LOG = os.path.join(ROOT, 'wake_watch.log')
WAKE_STATUS = os.path.join(ROOT, 'wake_status.json')
HEARTBEAT_STALE_SEC = 10.0


def is_up():
    try:
        with urllib.request.urlopen(PING, timeout=1.5) as r:
            body = r.read().decode('utf-8', 'ignore')
        return '"ok": true' in body or '"ok":true' in body
    except Exception:
        return False


def pid_alive(pid):
    """PID 是否真的还活着（守夜被强杀会残留心跳文件，只看时间戳会误判）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == 'nt':
        try:
            import ctypes
            STILL_ACTIVE = 259
            k = ctypes.windll.kernel32
            h = k.OpenProcess(0x1000, False, pid)
            if not h:
                return False
            try:
                code = ctypes.c_ulong()
                ok = k.GetExitCodeProcess(h, ctypes.byref(code))
                return bool(ok) and code.value == STILL_ACTIVE
            finally:
                k.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def wake_state():
    """返回 (是否活着, 心跳信息)。心跳新鲜 + 进程存活，两个条件都满足才算活着。"""
    try:
        with open(HEARTBEAT, 'r', encoding='utf-8') as f:
            hb = json.load(f)
        age = time.time() - float(hb.get('ts') or 0)
        return (age < HEARTBEAT_STALE_SEC and pid_alive(hb.get('pid'))), hb
    except Exception:
        return False, None


def ensure_wake(task_id=None):
    """只登记「待会话唤醒」，绝不自行 Popen --persist 常驻守夜。

    与 server.py 的 ensure_wake() 保持一致：
    --persist 守夜命中后不退出，无法用进程退出事件唤起主会话，还会占住心跳，
    让会话侧的非 persist 守夜因 already_running 起不来。
    这里最多写 wake_status.json=pending_session_wake；真正的非 persist 守夜
    由会话侧用后台任务武装，命中即退出并唤起会话。

    返回语义保持不变：already / started / failed:...（report_wake 依赖返回值）。
    """
    try:
        payload = {
            'state': 'pending_session_wake',
            'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
            'taskId': task_id,
            'note': '等待会话用后台任务武装非 persist 守夜（python wake_watch.py --max-hours 8）',
        }
        tmp = WAKE_STATUS + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        os.replace(tmp, WAKE_STATUS)
    except Exception as e:
        return 'failed:%s' % e
    return 'already'


def open_page():
    if '--no-open' in sys.argv:
        print('服务已就绪（按参数未打开浏览器）: %s' % URL)
        return
    try:
        if os.name == 'nt':
            os.startfile(URL)          # Windows：交给默认浏览器
        else:
            import webbrowser
            webbrowser.open(URL)
    except Exception as e:
        print('打不开浏览器，请手动访问: %s (%s)' % (URL, e))


def report_wake(result):
    if result == 'started':
        print('唤醒监听：已启动（守夜进程在后台运行，点击⚡立即执行可秒级响应）')
    elif result == 'already':
        print('唤醒监听：待会话武装（已登记 pending_session_wake，启动器不再拉常驻守夜）')
    else:
        print('唤醒监听：启动失败 —— %s' % result)


def main():
    if is_up():
        print('服务已在运行。')
        report_wake(ensure_wake())
        open_page()
        return 0

    # 以独立进程启动，脱离本窗口，窗口关掉也不影响
    flags = 0
    if os.name == 'nt':
        flags = 0x00000008 | 0x00000200   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

    logf = open(LOG, 'a', encoding='utf-8', errors='ignore')
    logf.write('\n===== start %s =====\n' % time.strftime('%Y-%m-%d %H:%M:%S'))
    logf.flush()

    try:
        subprocess.Popen(
            [sys.executable, os.path.join(ROOT, 'server.py')],
            cwd=ROOT, stdout=logf, stderr=logf,
            stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True,
        )
    except Exception as e:
        print('启动失败：%s' % e)
        print('请检查 Python 是否可用：%s' % sys.executable)
        return 1

    # 等它就绪，最多 20 秒
    for _ in range(40):
        time.sleep(0.5)
        if is_up():
            print('服务已就绪，打开页面…')
            report_wake(ensure_wake())
            open_page()
            return 0

    print('服务没有在 20 秒内起来，请看日志：%s' % LOG)
    try:
        with open(LOG, 'r', encoding='utf-8', errors='ignore') as f:
            tail = f.read()[-1500:]
        if tail.strip():
            print('---- 日志尾部 ----')
            print(tail)
    except Exception:
        pass
    return 1


if __name__ == '__main__':
    code = main()
    if code != 0:
        try:
            input('\n按回车关闭…')
        except Exception:
            pass
    sys.exit(code)
