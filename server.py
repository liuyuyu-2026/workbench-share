#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
个人工作台 · 本地服务
- 提供工作台页面（http://127.0.0.1:8765/）
- 提供任务状态读写 API，状态落在同目录 state.json
- AI 侧（WorkBuddy）直接读写 state.json 即可参与任务流转

状态机：idea(灵感) --启动--> todo(待办) --AI领取--> doing(执行中)
        --AI提交--> review(待审核) --通过--> done(已完成)
                                   --退回--> doing(继续执行)
"""
import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(ROOT, 'state.json')
BOOKMARKS = os.path.join(ROOT, 'bookmarks.json')
INSIGHTS = os.path.join(ROOT, 'insights.json')
PORT = int(os.environ.get('WORKBENCH_PORT', '8765'))
LOCK = threading.RLock()

# 热榜数据：内存缓存，避免频繁请求被平台风控
HOT_CACHE_TTL = 300
HOT_CACHE = {'at': 0, 'data': None}
HOT_LOCK = threading.RLock()
HOT_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
          '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36')
HOT_ZHIHU_URL = 'https://api.zhihu.com/topstory/hot-list?limit=20'
HOT_WEIBO_URL = 'https://weibo.com/ajax/side/hotSearch'


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def now_iso():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def empty_state():
    return {"version": 3, "updated": now(), "ideas": []}


def read_state():
    try:
        with open(STATE, 'r', encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get('ideas'), list):
            return d
    except Exception:
        pass
    return empty_state()


def write_state(d):
    d['version'] = 3
    d['updated'] = now()
    tmp = STATE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def find(ideas, iid):
    for x in ideas:
        if x.get('id') == iid:
            return x
    return None


# ——————————————————————————————
# 唤醒链路（2026-12-11 二次修复）：服务端只登记「待会话唤醒」，不再拉常驻守夜
# 背景：--persist 守夜命中后不退出，无法用「进程退出事件」唤起主会话，
#       还会占住心跳，让会话侧的非 persist 守夜因 already_running 起不来。
# 现在：runnow/reject 只写 wake_status.json=pending_session_wake；
#       真正的非 persist 守夜由主会话用后台任务武装，命中即退出并唤起会话。
# ——————————————————————————————
WAKE_SCRIPT = os.path.join(ROOT, 'wake_watch.py')
WAKE_HEARTBEAT = os.path.join(ROOT, 'wake_heartbeat.json')
WAKE_STATUS = os.path.join(ROOT, 'wake_status.json')
WAKE_RESULT = os.path.join(ROOT, 'wake_result.json')
WAKE_LOG = os.path.join(ROOT, 'wake_watch.log')
WAKE_STALE_SEC = 10.0
WAKE_LOCK = threading.RLock()


def _read_json_soft(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def pid_alive(pid):
    """PID 是否真的还活着。守夜被强杀时会残留心跳文件，只看时间戳会误判"还在守"。"""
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


def wake_snapshot():
    """守夜现状：是否活着、上岗时间、上次探测结果、当前是否有待执行标记。"""
    hb = _read_json_soft(WAKE_HEARTBEAT) or {}
    try:
        age = time.time() - float(hb.get('ts') or 0)
    except (TypeError, ValueError):
        age = 1e9
    alive = age < WAKE_STALE_SEC and pid_alive(hb.get('pid'))
    st = _read_json_soft(WAKE_STATUS) or {}
    res = _read_json_soft(WAKE_RESULT) or {}
    s = read_state()
    pending = []
    for x in (s.get('ideas') or []):
        if not x.get('urgent'):
            continue
        if x.get('status') == 'todo' or (x.get('status') == 'doing' and x.get('resumePending')):
            pending.append({'id': x.get('id'), 'title': x.get('title') or '',
                            'runRequestedAt': x.get('runRequestedAt')})
    return {
        'ok': True,
        'alive': alive,
        'heartbeatAgeSec': None if age > 1e8 else round(age, 1),
        'pid': hb.get('pid'),
        'armedAt': hb.get('at'),
        'taskId': hb.get('taskId'),
        'state': st.get('state'),
        'statusAt': st.get('at'),
        'lastWake': res or None,
        'pending': pending,
        'now': now(),
    }


def ensure_wake(task_id=None):
    """登记「待会话唤醒」，绝不自行 Popen 守夜进程。

    返回语义保持不变：already（已有守夜在跑）/ started（已登记）/ failed:...（写失败）。
    「started」现在表示已写好 pending_session_wake 提示，而不是起了一个进程；
    会话侧收到提示后用 run_in_background 武装非 persist 守夜，靠退出事件接手。
    """
    with WAKE_LOCK:
        hb = _read_json_soft(WAKE_HEARTBEAT) or {}
        try:
            age = time.time() - float(hb.get('ts') or 0)
        except (TypeError, ValueError):
            age = 1e9
        if age < WAKE_STALE_SEC and pid_alive(hb.get('pid')):
            return 'already'
        try:
            payload = {
                'state': 'pending_session_wake',
                'at': now(),
                'taskId': task_id,
                'note': '等待会话用后台任务武装非 persist 守夜（python wake_watch.py --max-hours 8）',
            }
            tmp = WAKE_STATUS + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            os.replace(tmp, WAKE_STATUS)
        except Exception as e:
            return 'failed:%s' % e
        return 'started'


def read_bookmarks():
    """新闻收藏独立存储，文件不存在或损坏时视为空"""
    try:
        with open(BOOKMARKS, 'r', encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get('items'), list):
            return d
    except Exception:
        pass
    return {"version": 1, "items": []}


def write_bookmarks(d):
    d['version'] = 1
    tmp = BOOKMARKS + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, BOOKMARKS)


def find_bookmark(items, link):
    for x in items:
        if x.get('link') == link:
            return x
    return None


def read_insights():
    """新闻启发独立存储，文件不存在或损坏时视为空"""
    try:
        with open(INSIGHTS, 'r', encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get('items'), list):
            return d
    except Exception:
        pass
    return {"version": 1, "items": []}


def write_insights(d):
    d['version'] = 1
    tmp = INSIGHTS + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, INSIGHTS)


def find_insight(items, link):
    for x in items:
        if x.get('link') == link:
            return x
    return None


def apply_op(s, body):
    """面板的所有写操作都走这里，服务端原子更新，避免并发覆盖"""
    op = body.get('op')
    iid = body.get('id')
    ideas = s.setdefault('ideas', [])
    it = find(ideas, iid)

    # ---- 新闻收藏：只读写 bookmarks.json，不改 state.json 的任务数据 ----
    if op in ('bookmark_add', 'bookmark_remove', 'bookmark_list'):
        b = read_bookmarks()
        items = b['items']
        link = body.get('link') or ''
        if op == 'bookmark_list':
            return {'ok': True, 'items': items}
        if not link:
            return {'ok': False, 'error': '缺少 link'}
        if op == 'bookmark_add':
            if find_bookmark(items, link):
                return {'ok': True, 'already': True, 'link': link}
            item = {
                'link': link,
                'title': body.get('title') or '',
                'source': body.get('source') or '',
                'summary': body.get('summary') or '',
                'published': body.get('published') or '',
                'collectedAt': now(),
            }
            items.append(item)
            write_bookmarks(b)
            return {'ok': True, 'item': item}
        old = find_bookmark(items, link)
        if not old:
            return {'ok': True, 'already': False, 'link': link}
        items.remove(old)
        write_bookmarks(b)
        return {'ok': True, 'deleted': link}

    # ---- 新闻启发：只读写 insights.json，与收藏(state/bookmarks)完全独立 ----
    if op in ('insight_add', 'insight_remove', 'insight_list'):
        b = read_insights()
        items = b['items']
        link = body.get('link') or ''
        if op == 'insight_list':
            return {'ok': True, 'items': items}
        if not link:
            return {'ok': False, 'error': '缺少 link'}
        if op == 'insight_add':
            text = body.get('text') or ''
            old = find_insight(items, link)
            if old:
                old['text'] = text
                old['updatedAt'] = now()
                write_insights(b)
                return {'ok': True, 'item': old, 'updated': True}
            item = {
                'link': link,
                'title': body.get('title') or '',
                'source': body.get('source') or '',
                'published': body.get('published') or '',
                'newsSummary': body.get('newsSummary') or '',
                'text': text,
                'createdAt': now(),
                'updatedAt': now(),
            }
            items.append(item)
            write_insights(b)
            return {'ok': True, 'item': item}
        old = find_insight(items, link)
        if not old:
            return {'ok': True, 'already': False, 'link': link}
        items.remove(old)
        write_insights(b)
        return {'ok': True, 'deleted': link}

    if op == 'runnow':                             # 立即执行：只把指定的这一条置顶（不传 id 时退回队首那条）
        want = body.get('id')
        if want:
            target = it
            if not target:
                return {'ok': False, 'error': '任务不存在'}
            runnable = (target.get('status') == 'todo') or (
                target.get('status') == 'doing' and target.get('resumePending'))
            if not runnable:
                return {'ok': False, 'error': '这条不在待执行状态'}
            target['urgent'] = True
            target['runRequestedAt'] = now()
            target.setdefault('log', []).append({'at': now(), 'msg': '用户点击「立即执行」，本条置顶'})
            s['runRequest'] = {'id': target['id'], 'at': now()}
            # 关键：点击后立刻确保有守夜进程在盯着（没有就拉起，有就不重复起）
            wake = ensure_wake(target['id'])
            return {'ok': True, 'wake': wake, 'item': {
                'id': target.get('id'), 'status': target.get('status'),
                'title': target.get('title') or '', 'content': target.get('content') or '',
                'attempts': target.get('attempts') or 0,
            }}
        cands = [x for x in ideas if x.get('status') == 'doing' and x.get('resumePending')]
        if not cands:
            cands = [x for x in ideas if x.get('status') == 'todo']
        if not cands:
            return {'ok': False, 'error': '队列里没有待执行的任务'}
        cands.sort(key=lambda x: (x.get('startedAt') or x.get('createdAt') or ''))
        target = cands[0]
        target['urgent'] = True
        target['runRequestedAt'] = now()
        target.setdefault('log', []).append({'at': now(), 'msg': '用户点击「立即执行」，已置顶'})
        s['runRequest'] = {'id': target['id'], 'at': now()}
        ensure_wake(target['id'])   # 只登记待会话唤醒，不拉常驻守夜
        return {'ok': True, 'item': {
            'id': target.get('id'), 'status': target.get('status'),
            'title': target.get('title') or '', 'content': target.get('content') or '',
            'attempts': target.get('attempts') or 0,
        }}

    if op == 'add':
        content = (body.get('content') or '').strip()
        nid = body.get('id') or ('i' + str(int(time.time() * 1000)))
        it = {
            "id": nid, "title": body.get('title') or '', "content": content,
            "status": "idea", "createdAt": now(), "attempts": 0,
            "result": None, "feedback": [], "log": [],
        }
        ideas.append(it)
        return {'ok': True, 'item': it}

    if op == 'update' and it:
        for k in ('title', 'content'):
            if k in body:
                it[k] = body[k]
        return {'ok': True, 'item': it}

    if op == 'delete' and it:
        ideas.remove(it)
        # 顺手清掉指向已删任务的「立即执行」标记，避免留下指向空气的 runRequest
        if isinstance(s.get('runRequest'), dict) and s['runRequest'].get('id') == iid:
            s.pop('runRequest', None)
        return {'ok': True, 'deleted': iid}

    if op == 'start' and it:                       # 灵感 -> 待办
        it['status'] = 'todo'
        it['startedAt'] = now()
        it.setdefault('log', []).append({'at': now(), 'msg': '已启动，进入待办队列'})
        return {'ok': True, 'item': it}

    if op == 'claim' and it:                       # 待办/退回 -> 执行中（AI 领取或继续）
        it['status'] = 'doing'
        it['claimedAt'] = now()
        it['resumePending'] = False                # 已按反馈继续，清掉待继续标记
        it['urgent'] = False                       # 已领取，清掉「立即执行」置顶标记
        it['attempts'] = int(it.get('attempts') or 0) + 1
        if isinstance(s.get('runRequest'), dict) and s['runRequest'].get('id') == iid:
            s.pop('runRequest', None)
        it.setdefault('log', []).append({'at': now(), 'msg': 'AI 已领取，开始执行'})
        return {'ok': True, 'item': it}

    if op == 'submit' and it:                      # 执行中 -> 待审核（AI 提交）
        it['status'] = 'review'
        it['submittedAt'] = now()
        if body.get('result') is not None:
            it['result'] = body['result']
        it.setdefault('log', []).append({'at': now(), 'msg': '已提交，等待审核'})
        return {'ok': True, 'item': it}

    if op == 'approve' and it:                     # 待审核 -> 已完成
        it['status'] = 'done'
        it['reviewedAt'] = now()
        it.setdefault('log', []).append({'at': now(), 'msg': '审核通过，已完成'})
        return {'ok': True, 'item': it}

    if op == 'reject' and it:                      # 待审核 -> 执行中（带反馈）
        it['status'] = 'doing'
        it['resumePending'] = True                 # 标记：等 AI 按反馈继续
        it['urgent'] = True                        # 退回即可执行：与点⚡一致，交给守夜进程立刻唤醒
        it['runRequestedAt'] = now()
        s['runRequest'] = {'id': iid, 'at': now()}
        ensure_wake(iid)            # 退回即可执行：同样只登记待会话唤醒
        it['reviewedAt'] = now()
        fb = (body.get('feedback') or '').strip()
        it.setdefault('feedback', []).append({'at': now(), 'text': fb})
        it.setdefault('log', []).append({'at': now(), 'msg': '审核退回：' + (fb or '继续执行')})
        return {'ok': True, 'item': it}

    if op == 'rework' and it:                      # 成果 -> 待办（带新要求，保留原需求/上次成果/历史反馈作为上下文）
        it['status'] = 'todo'
        it['startedAt'] = now()
        it['resumePending'] = False
        fb = (body.get('feedback') or '').strip()
        if fb:
            it.setdefault('feedback', []).append({'at': now(), 'text': fb})
        it.setdefault('log', []).append({'at': now(), 'msg': '成果提出新要求，重新排队：' + (fb or '重新执行')})
        return {'ok': True, 'item': it}

    if op == 'reopen' and it:                      # 已完成 -> 待办（重新来一遍）
        it['status'] = 'todo'
        it.setdefault('log', []).append({'at': now(), 'msg': '重新启动'})
        return {'ok': True, 'item': it}

    return {'ok': False, 'error': 'unknown op or item: %s / %s' % (op, iid)}


def hot_http_json(url, headers=None):
    """GET 一个 JSON 接口，走标准库，不引入额外依赖"""
    h = {'User-Agent': HOT_UA, 'Accept': 'application/json, text/plain, */*'}
    if headers:
        h.update(headers)
    req = Request(url, headers=h)
    with urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode('utf-8'))


def hot_wan(num):
    """把热度数值格式化成「123万」"""
    try:
        n = float(num)
    except (TypeError, ValueError):
        return ''
    if n >= 10000:
        v = n / 10000.0
        s = ('%.1f' % v).rstrip('0').rstrip('.')
        return s + '万'
    return str(int(n))


def fetch_zhihu_hot():
    """知乎热榜：app 端公开接口，返回前 20 条"""
    d = hot_http_json(HOT_ZHIHU_URL)
    items = d.get('data') if isinstance(d, dict) else None
    if not isinstance(items, list) or not items:
        raise ValueError('知乎热榜返回为空')
    out = []
    for i, x in enumerate(items[:20], 1):
        t = x.get('target') or {}
        title = t.get('title') or ''
        url = t.get('url') or ''
        # app 接口给的是 api.zhihu.com/questions/{id}，换成可直接在浏览器打开的网页地址
        url = url.replace('https://api.zhihu.com/questions/', 'https://www.zhihu.com/question/')
        url = url.replace('https://api.zhihu.com/p/', 'https://zhuanlan.zhihu.com/p/')
        out.append({
            'rank': i,
            'title': title,
            'hot': x.get('detail_text') or '',
            'url': url,
        })
    if not out or not out[0]['title']:
        raise ValueError('知乎热榜解析失败')
    return out


def fetch_weibo_hot():
    """微博热搜：官网侧栏公开接口，返回前 20 条"""
    d = hot_http_json(HOT_WEIBO_URL, {'Referer': 'https://weibo.com/'})
    items = ((d.get('data') or {}).get('realtime')) if isinstance(d, dict) else None
    if not isinstance(items, list) or not items:
        raise ValueError('微博热搜返回为空')
    out = []
    for i, x in enumerate(items[:20], 1):
        word = x.get('word') or x.get('note') or ''
        scheme = x.get('word_scheme') or word
        out.append({
            'rank': i,
            'title': word,
            'hot': hot_wan(x.get('num')),
            'url': 'https://s.weibo.com/weibo?q=' + quote(scheme, safe=''),
        })
    if not out or not out[0]['title']:
        raise ValueError('微博热搜解析失败')
    return out


def get_hot():
    """两源独立容错；单源失败不影响另一源，接口始终可返回 200"""
    with HOT_LOCK:
        cached = HOT_CACHE.get('data')
        if cached and time.time() - HOT_CACHE.get('at', 0) < HOT_CACHE_TTL:
            return cached

        result = {'zhihu': [], 'weibo': [], 'updatedAt': now_iso(), 'error': None}
        errors = []
        try:
            result['zhihu'] = fetch_zhihu_hot()
        except Exception as e:
            errors.append('知乎热榜：%s' % (str(e) or type(e).__name__))
        try:
            result['weibo'] = fetch_weibo_hot()
        except Exception as e:
            errors.append('微博热搜：%s' % (str(e) or type(e).__name__))
        result['error'] = '; '.join(errors) if errors else None

        # 至少一源成功才缓存 5 分钟；全失败时只缓存 30 秒，便于尽快恢复
        HOT_CACHE['data'] = result
        HOT_CACHE['at'] = time.time()
        if errors and not (result['zhihu'] or result['weibo']):
            HOT_CACHE['at'] = time.time() - (HOT_CACHE_TTL - 30)
        return result


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET,POST,OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if not path.startswith('/api/'):
            with LOCK:
                try:
                    with open(os.path.join(ROOT, 'access.log'), 'a', encoding='utf-8') as f:
                        f.write('%s %s\n' % (now(), path))
                except Exception:
                    pass
        if path in ('/api/ping', '/api/ping/'):
            with LOCK:
                try:
                    with open(os.path.join(ROOT, 'access.log'), 'r', encoding='utf-8') as f:
                        hits = len(f.readlines())
                except Exception:
                    hits = 0
            return self._json({'ok': True, 'time': now(), 'root': ROOT, 'hits': hits})
        if path in ('/api/hot', '/api/hot/'):
            try:
                return self._json(get_hot())
            except Exception as e:
                return self._json({'zhihu': [], 'weibo': [], 'updatedAt': now_iso(),
                                   'error': '热榜服务异常：%s' % e})
        if path in ('/api/state', '/api/state/'):
            with LOCK:
                s = read_state()
            return self._json(s)
        if path in ('/api/wake', '/api/wake/'):          # 守夜/唤醒状态（面板状态灯用）
            with LOCK:
                return self._json(wake_snapshot())
        if path in ('/api/bookmarks', '/api/bookmarks/'):
            with LOCK:
                return self._json(read_bookmarks())
        if path in ('/api/insights', '/api/insights/'):
            with LOCK:
                return self._json(read_insights())
        if path == '/':
            self.path = '/index.html'
        return super().do_GET()

    def end_headers(self):
        if not urlparse(self.path).path.startswith('/api/'):
            self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            n = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(n) if n else b'{}'
            body = json.loads(raw.decode('utf-8') or '{}')
        except Exception as e:
            return self._json({'ok': False, 'error': 'bad json: %s' % e}, 400)

        if path in ('/api/state', '/api/state/'):
            if not isinstance(body, dict) or not isinstance(body.get('ideas'), list):
                return self._json({'ok': False, 'error': 'bad shape'}, 400)
            with LOCK:
                write_state(body)
            return self._json({'ok': True, 'updated': body.get('updated')})

        if path in ('/api/op', '/api/op/'):
            with LOCK:
                s = read_state()
                r = apply_op(s, body)
                write_state(s)
            return self._json(r)

        return self._json({'ok': False, 'error': 'not found'}, 404)


def main():
    open_browser = '--open' in sys.argv
    url = 'http://127.0.0.1:%d/' % PORT
    # 先探测已有实例：Windows 允许多个 socket 绑同一端口，必须先查再起，避免重复进程
    try:
        import urllib.request
        with urllib.request.urlopen(url + 'api/ping', timeout=1.5) as r:
            if json.loads(r.read().decode('utf-8')).get('ok'):
                if open_browser:
                    webbrowser.open(url)
                print('already running on %d' % PORT)
                return
    except Exception:
        pass
    try:
        srv = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    except OSError:
        if open_browser:
            webbrowser.open(url)
        print('already running on %d' % PORT)
        return
    if not os.path.exists(STATE):
        write_state(empty_state())
    url = 'http://127.0.0.1:%d/' % PORT
    print('workbench server: %s' % url)
    # 服务起来就问一句"守夜在不在"，不在就拉起来——不依赖用户是否点了启动器
    try:
        print('wake watcher: %s' % ensure_wake())
    except Exception as e:
        print('wake watcher failed: %s' % e)
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
