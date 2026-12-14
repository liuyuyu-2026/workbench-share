#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""个人工作台 · 守夜进程（点「⚡立即执行」后立刻叫醒 AI）

原理：AI 只能被"事件"叫醒，长驻进程自己不会说话。
所以这里用"短命进程 + 退出即通知"：盯 state.json 的「⚡立即执行」标记，
一出现就把结果落盘并立刻退出；WorkBuddy 会话/调度器收到进程结束事件后马上接手。

v2 新增（2026-12-11，针对"点了按钮没人响应"的修复）：
1. 心跳文件 wake_heartbeat.json：每 2 秒写一次。服务端与启动器据此判断守夜是否活着，
   避免重复拉起多个守夜进程（单实例去重），也能识别"进程已死但没人知道"。
2. 状态文件 wake_status.json：armed / woke / timeout / stopped，面板状态灯直接读它。
3. 结果文件 wake_result.json：探测到点击后落盘（含 id、点击时间、探测耗时），
   即使唤醒通道没接通，面板也能显示"已检测到，等待 AI 接手"。
4. --task-id：只盯指定任务，避免误唤醒其他条目（用户强调"逐条加速"）。
5. --once：只检查一次即退出，便于自动化测试与自检。
6. --persist：常驻模式。探测到点击后只落盘、不退出，继续守着（状态灯不会变灰）。
   本交付包的服务端/启动器不会拉这个模式；WorkBuddy 会话里用来"叫醒自己"的后台任务
   也不加 --persist（靠"进程退出"这个事件唤醒）。

用法：
  python wake_watch.py                      # 默认守夜 8 小时
  python wake_watch.py --max-hours 12
  python wake_watch.py --task-id <任务id>   # 只盯这一条
  python wake_watch.py --once               # 只检查一次

stdout 输出一行 JSON：
  {"wake": true, "id": "...", "title": "...", "detectMs": 1234}
  {"wake": false, "reason": "timeout" | "idle" | "already_running"}

退出码一律 0（用 JSON 区分结果），避免上游把非零当失败。
"""
import json
import os
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, 'state.json')
HEARTBEAT = os.path.join(HERE, 'wake_heartbeat.json')
STATUS = os.path.join(HERE, 'wake_status.json')
RESULT = os.path.join(HERE, 'wake_result.json')

DEFAULT_MAX_HOURS = 8.0
DEFAULT_INTERVAL = 1.0       # 轮询粒度：点击到探测的最坏延迟约 1 秒（读 17KB JSON，开销可忽略）
HEARTBEAT_STALE_SEC = 10.0   # 心跳超过这个秒数没更新 = 守夜已不在


def dump_json(path, obj):
    """原子写：先写 .tmp 再替换，避免面板读到半截 JSON。"""
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass


def read_json(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def pid_alive(pid):
    """PID 是否真的还活着。只靠心跳时间戳不够：进程被强杀时来不及删心跳，
    残留心跳会让新守夜误判"已经有人在守"而直接退出（实测踩到过）。"""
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
            h = k.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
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


def heartbeat_alive():
    """是否有另一个守夜进程还活着：心跳新鲜 + PID 存活，两个条件都要满足。"""
    h = read_json(HEARTBEAT)
    if not isinstance(h, dict):
        return False, None
    try:
        age = time.time() - float(h.get('ts') or 0)
    except (TypeError, ValueError):
        return False, None
    if age >= HEARTBEAT_STALE_SEC:
        return False, h
    return pid_alive(h.get('pid')), h


def parse_iso(s):
    if not s:
        return None
    for fmt in ('%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M:%S.%f'):
        try:
            return datetime.strptime(str(s)[:26], fmt)
        except ValueError:
            continue
    return None


def pick(task_id=None):
    """挑一条被点了「立即执行」的任务：urgent 且仍待执行。"""
    s = read_json(STATE)
    if not isinstance(s, dict):
        return None
    hits = []
    for x in (s.get('ideas') or []):
        if task_id and x.get('id') != task_id:
            continue
        if not x.get('urgent'):
            continue
        st = x.get('status')
        if st == 'todo' or (st == 'doing' and x.get('resumePending')):
            hits.append(x)
    if not hits:
        return None
    hits.sort(key=lambda x: str(x.get('runRequestedAt') or ''))
    return hits[0]


def detail(item):
    """命中任务的描述 + 从"用户点击"到"守夜探测到"的耗时。"""
    req = parse_iso((item or {}).get('runRequestedAt'))
    detect_ms = None
    if req:
        try:
            detect_ms = int((datetime.now() - req).total_seconds() * 1000)
        except Exception:
            detect_ms = None
    return {
        'wake': True,
        'id': (item or {}).get('id'),
        'title': (item or {}).get('title') or '',
        'status': (item or {}).get('status'),
        'resumePending': bool((item or {}).get('resumePending')),
        'runRequestedAt': (item or {}).get('runRequestedAt'),
        'detectedAt': time.strftime('%Y-%m-%dT%H:%M:%S'),
        'detectMs': detect_ms,
        'pid': os.getpid(),
    }


def emit(obj):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
    text = json.dumps(obj, ensure_ascii=False)
    try:
        print(text, flush=True)
    except Exception:
        try:
            sys.stdout.buffer.write((text + '\n').encode('utf-8', 'replace'))
            sys.stdout.buffer.flush()
        except Exception:
            pass


def arg_value(name, default=None):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


def main():
    once = '--once' in sys.argv
    persist = '--persist' in sys.argv
    task_id = arg_value('--task-id')
    try:
        hours = float(arg_value('--max-hours', DEFAULT_MAX_HOURS))
    except (TypeError, ValueError):
        hours = DEFAULT_MAX_HOURS
    try:
        interval = float(arg_value('--interval', DEFAULT_INTERVAL))
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL
    interval = max(0.2, interval)

    # —— 只检查一次：用于自检/测试，不写心跳，不影响正在运行的守夜 ——
    if once:
        item = pick(task_id)
        if item:
            emit(detail(item))
        else:
            emit({'wake': False, 'reason': 'idle', 'taskId': task_id})
        return 0

    alive, hb = heartbeat_alive()
    if alive and hb.get('pid') != os.getpid():
        # 已有守夜在跑，绝不重复起第二个（否则两条都会抢同一条任务）
        emit({'wake': False, 'reason': 'already_running',
              'runningPid': hb.get('pid'), 'runningTaskId': hb.get('taskId')})
        return 0

    started = time.time()
    deadline = started + max(0.1, hours) * 3600
    dump_json(STATUS, {
        'state': 'armed', 'since': time.strftime('%Y-%m-%dT%H:%M:%S'),
        'sinceTs': started, 'pid': os.getpid(),
        'taskId': task_id, 'maxHours': hours, 'interval': interval,
    })

    try:
        last_id = None
        while time.time() < deadline:
            now_ts = time.time()
            dump_json(HEARTBEAT, {
                'pid': os.getpid(), 'ts': now_ts,
                'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
                'taskId': task_id, 'uptimeSec': int(now_ts - started),
                'persist': persist,
            })
            item = pick(task_id)
            if item:
                res = detail(item)
                if (not persist) or res['id'] != last_id:
                    dump_json(RESULT, res)
                    dump_json(STATUS, {
                        'state': 'woke', 'at': res['detectedAt'], 'pid': os.getpid(),
                        'id': res['id'], 'title': res['title'],
                        'detectMs': res['detectMs'], 'armedAt': time.strftime(
                            '%Y-%m-%dT%H:%M:%S', time.localtime(started)),
                        'persist': persist,
                    })
                    emit(res)
                if not persist:
                    return 0          # 会话监听模式：退出=事件，通知 WorkBuddy 接手
                last_id = res['id']
            elif persist and last_id is not None:
                # 任务已被领走（urgent 清除），状态灯回到"监听中"
                dump_json(STATUS, {
                    'state': 'armed', 'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
                    'pid': os.getpid(), 'armedAt': time.strftime(
                        '%Y-%m-%dT%H:%M:%S', time.localtime(started)),
                    'note': '上次的立即执行已被领取', 'persist': True,
                })
                last_id = None
            time.sleep(min(interval, max(0.05, deadline - time.time())))

        dump_json(STATUS, {
            'state': 'timeout', 'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
            'pid': os.getpid(), 'maxHours': hours,
            'armedAt': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(started)),
        })
        emit({'wake': False, 'reason': 'timeout', 'maxHours': hours})
        return 0
    except KeyboardInterrupt:
        dump_json(STATUS, {'state': 'stopped', 'reason': 'interrupted',
                           'at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'pid': os.getpid()})
        emit({'wake': False, 'reason': 'interrupted'})
        return 0
    finally:
        # 退出即清心跳：让服务端/启动器立刻知道"可以重新拉起"
        try:
            os.remove(HEARTBEAT)
        except OSError:
            pass


if __name__ == '__main__':
    sys.exit(main())
