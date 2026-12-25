#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
需求进度管理 · 内网共享服务端

功能:
    ① 托管 需求进度管理.html（其他人直接访问 http://内网IP:端口/）
    ② GET/POST /api/state   多人共享同一份数据（SQLite 落盘 rpm_data.db）
    ③ POST /api/ai           统一转发 AI 解析请求，API Key 只配在服务器上
    ④ 钉钉群机器人：配置/测试/手动推送 + 服务器端每周定时推送周报

零第三方依赖（Python 3.8+），用法:
    python server.py            # 默认端口 8080
    python server.py 9000       # 指定端口

AI 配置（可选）:
    在同目录创建 ai_config.json:
        {"endpoint": "https://api.deepseek.com/v1/chat/completions",
         "key": "sk-你的key", "model": "deepseek-chat"}
    配置后所有客户端的「AI 建任务」直接可用，无需各自填 Key。

钉钉配置（可选）:
    在页面「钉钉配置」弹窗里填写并保存到服务器，落在同目录 dingtalk_config.json。
    支持群自定义机器人 Webhook + 加签 Secret / 自定义关键词，内置每周定时推送。

nginx 反代（可选）:
    location / { proxy_pass http://127.0.0.1:8080; }
"""
import base64
import datetime
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, 'rpm_data.db')
HTML = os.path.join(BASE, '需求进度管理.html')
AICFG = os.path.join(BASE, 'ai_config.json')
DINGCFG = os.path.join(BASE, 'dingtalk_config.json')
DING_LOCK = threading.Lock()

EMPTY_STATE = '{"members":[],"requirements":[],"settings":{}}'
DING_DEFAULT = {
    'webhook': '', 'secret': '', 'keyword': '', 'enabled': True,
    'schedule': {'enabled': True, 'weekday': 0, 'time': '09:00'},
    'report': {'range': 'week', 'start': '', 'end': '',
               'includeArchived': False, 'includeCancelled': False},
    'lastSent': ''
}
STATUS_ORDER = ['待开始', '进行中', '待提测', '已提测', '已上线', '已完成', '已取消']


def db_get():
    con = sqlite3.connect(DB)
    try:
        con.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK (id=1), data TEXT NOT NULL)')
        row = con.execute('SELECT data FROM state WHERE id=1').fetchone()
        return row[0] if row else None
    finally:
        con.close()


def db_put(data):
    con = sqlite3.connect(DB)
    try:
        con.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK (id=1), data TEXT NOT NULL)')
        con.execute('INSERT INTO state(id, data) VALUES(1, ?) '
                    'ON CONFLICT(id) DO UPDATE SET data=excluded.data', (data,))
        con.commit()
    finally:
        con.close()


def ai_conf():
    try:
        with open(AICFG, encoding='utf-8') as f:
            c = json.load(f)
        return {k: str(c.get(k, '')).strip() for k in ('endpoint', 'key', 'model')}
    except Exception:
        return {'endpoint': '', 'key': '', 'model': ''}


def ding_conf():
    conf = json.loads(json.dumps(DING_DEFAULT))
    try:
        with open(DINGCFG, encoding='utf-8') as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            for k in DING_DEFAULT:
                if k in ('schedule', 'report') and isinstance(saved.get(k), dict):
                    conf[k].update(saved[k])
                elif k in saved:
                    conf[k] = saved[k]
    except Exception:
        pass
    return conf


def ding_save(conf):
    with DING_LOCK:
        with open(DINGCFG, 'w', encoding='utf-8') as f:
            json.dump(conf, f, ensure_ascii=False, indent=2)


def _clean_ding_id(v):
    """还原被复制污染的用户标识：去 / \\ @ 与空白，避免 content 里出现 @//xxx/ 导致钉钉无法识别。"""
    s = str(v or '')
    s = s.replace('\\', '')
    s = s.lstrip().lstrip('@')
    s = s.strip('/')
    s = s.lstrip('@')
    s = ''.join(s.split())
    if s.lower() in ('at', 'all'):
        return ''
    return s


def _clean_at(values):
    """规范化 @ 标识列表：清洗污染符号、去空、去重、限 20 个。"""
    out = []
    seen = set()
    for v in values or []:
        s = _clean_ding_id(v)
        if s and s not in seen:
            seen.add(s)
            out.append(s)
        if len(out) >= 20:
            break
    return out


def ding_send(text, conf=None, at_mobiles=None, at_userids=None):
    """发送到钉钉群自定义机器人，支持加签、自定义关键词与 @ 成员。"""
    conf = conf or ding_conf()
    webhook = str(conf.get('webhook') or '').strip()
    if not webhook:
        raise ValueError('未配置钉钉 Webhook')
    content = (text or '').strip()
    if not content:
        raise ValueError('消息内容为空')
    keyword = str(conf.get('keyword') or '').strip()
    if keyword and keyword not in content:
        content = keyword + '\n' + content
    mobiles = _clean_at(at_mobiles)
    userids = _clean_at(at_userids)
    # 钉钉要求 content 里也出现 @手机号 / @userId，配合 at 参数才真正 @
    mentions = ['@' + v for v in mobiles + userids]
    mention_line = ' '.join(mentions)
    if mention_line and mention_line not in content:
        content = content + '\n' + mention_line
    url = webhook
    secret = str(conf.get('secret') or '').strip()
    if secret:
        ts = str(int(time.time() * 1000))
        sign = base64.b64encode(
            hmac.new(secret.encode('utf-8'), (ts + '\n' + secret).encode('utf-8'),
                     hashlib.sha256).digest()).decode('utf-8')
        url += ('&' if '?' in url else '?') + 'timestamp=' + ts + '&sign=' + urllib.parse.quote_plus(sign)
    payload = {'msgtype': 'text', 'text': {'content': content[:5000]}}
    if mobiles or userids:
        payload['at'] = {'atMobiles': mobiles, 'atUserIds': userids, 'isAtAll': False}
    req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'), method='POST')
    req.add_header('Content-Type', 'application/json; charset=utf-8')
    with urlopen(req, timeout=20) as resp:
        ret = json.loads(resp.read().decode('utf-8'))
    if isinstance(ret, dict) and ret.get('errcode') not in (0, None):
        raise ValueError('钉钉返回错误: %s' % json.dumps(ret, ensure_ascii=False))
    return ret if isinstance(ret, dict) else {'ok': True}


def derive_status(r, today):
    """与页面 effStatus 保持一致：已取消/手动优先，否则按时间推导。"""
    if r.get('status') == '已取消':
        return '已取消'
    if r.get('auto') is False:
        return r.get('status') or '待开始'
    ds = r.get('devStart') or ''
    if not ds:
        return r.get('status') or '待开始'
    if today < ds:
        return '待开始'
    de = r.get('devEnd') or r.get('testTime') or ''
    if not de or today < de:
        return '进行中'
    tt = r.get('testTime') or ''
    if tt:
        if today < tt:
            return '待提测'
        if r.get('acceptTime') and today >= r['acceptTime']:
            return '已上线'
        return '已提测'
    if r.get('acceptTime') and today >= r['acceptTime']:
        return '已完成'
    return '待提测'


def in_view(r, vs, ve):
    for p in ('submitTime', 'devStart', 'devEnd', 'testTime', 'acceptTime'):
        v = r.get(p)
        if v and vs <= v <= ve:
            return True
    ds = r.get('devStart')
    de = r.get('devEnd') or r.get('testTime')
    return bool(ds and de and ds <= ve and de >= vs)


def week_bounds(today=None):
    d = today or datetime.date.today()
    mon = d - datetime.timedelta(days=d.weekday())
    return mon.isoformat(), (mon + datetime.timedelta(days=6)).isoformat()


def report_bounds(opts, today):
    """周报统计区间：本周 / 近两周 / 自定义；与页面 rpRange 一致。"""
    rng = opts.get('range') or 'week'
    if rng == 'custom':
        s = str(opts.get('start') or '')
        e = str(opts.get('end') or '')
        if s and e and s <= e:
            return s, e
    if rng == '2week':
        mon = today - datetime.timedelta(days=today.weekday())
        return mon.isoformat(), (mon + datetime.timedelta(days=13)).isoformat()
    return week_bounds(today)


def build_report(conf=None, today=None):
    """生成 Markdown 周报：按负责人分组，条目为「需求号 任务名 状态」。"""
    conf = conf or ding_conf()
    today = today or datetime.date.today()
    today_s = today.isoformat()
    opts = conf.get('report') or {}
    s, e = report_bounds(opts, today)
    try:
        state = json.loads(db_get() or EMPTY_STATE)
    except Exception:
        state = {}
    reqs = state.get('requirements') or []
    members = state.get('members') or []
    member_order = {m.get('id'): i for i, m in enumerate(members) if isinstance(m, dict)}
    mname = {m.get('id'): m.get('name') or '未分配' for m in members if isinstance(m, dict)}
    rows = []
    for r in reqs:
        if not isinstance(r, dict):
            continue
        if r.get('archived') and not opts.get('includeArchived'):
            continue
        if derive_status(r, today_s) == '已取消' and not opts.get('includeCancelled'):
            continue
        if not in_view(r, s, e):
            continue
        rows.append(r)
    rows.sort(key=lambda r: (member_order.get(r.get('owner'), 999),
                             str(r.get('reqId') or '')))
    groups = {}
    for r in rows:
        owner = mname.get(r.get('owner'), '未分配') or '未分配'
        groups.setdefault(owner, []).append(r)
    if not groups:
        return '（该时间段暂无需求）'
    out = []
    for owner, items in groups.items():
        out.append(owner + '：')
        for i, r in enumerate(items, 1):
            out.append('%d.%s %s %s' % (i, str(r.get('reqId') or '—'),
                                        str(r.get('name') or ''),
                                        derive_status(r, today_s)))
        out.append('')
    return '\n'.join(out).rstrip('\n')


def run_scheduled(conf=None, now=None):
    """到点且本周未推送过则发送；返回 'sent' / 'skipped'。"""
    conf = conf or ding_conf()
    now = now or datetime.datetime.now()
    sched = conf.get('schedule') or {}
    if not conf.get('enabled') or not sched.get('enabled'):
        return 'skipped'
    try:
        wd = int(sched.get('weekday', 0))
        target = str(sched.get('time') or '09:00')
    except (TypeError, ValueError):
        return 'skipped'
    hhmm = '%02d:%02d' % (now.hour, now.minute)
    week_key = now.strftime('%G-W%V')
    if now.weekday() != wd or hhmm < target or conf.get('lastSent') == week_key:
        return 'skipped'
    text = build_report(conf, now.date())
    ding_send(text, conf)
    conf['lastSent'] = week_key
    ding_save(conf)
    return 'sent'


def scheduler_loop():
    while True:
        try:
            run_scheduled()
        except Exception as ex:
            print('[钉钉] 定时推送失败: %s' % ex, flush=True)
        time.sleep(30)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # 安静运行，内网服务不需要访问日志

    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')

    def _send(self, code, body=b'', ctype='application/json; charset=utf-8'):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self._cors()
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(204)

    def do_GET(self):
        if self.path in ('/', '/index.html'):
            try:
                with open(HTML, 'rb') as f:
                    self._send(200, f.read(), 'text/html; charset=utf-8')
            except FileNotFoundError:
                self._send(404, json.dumps({'error': '需求进度管理.html 不在 server.py 同目录'},
                                           ensure_ascii=False))
        elif self.path == '/api/state':
            self._send(200, db_get() or EMPTY_STATE)
        elif self.path == '/api/dingtalk/config':
            self._send(200, json.dumps(ding_conf(), ensure_ascii=False))
        else:
            self._send(404, '{"error":"not found"}')

    def do_POST(self):
        if self.path == '/api/state':
            try:
                length = int(self.headers.get('Content-Length', 0))
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict) \
                        or not isinstance(data.get('members'), list) \
                        or not isinstance(data.get('requirements'), list):
                    raise ValueError('body 需为 {members:[], requirements:[]}')
                settings = data.get('settings', {})
                if not isinstance(settings, dict):
                    settings = {}
                db_put(json.dumps({'members': data['members'],
                                   'requirements': data['requirements'],
                                   'settings': settings},
                                  ensure_ascii=False))
                self._send(200, '{"ok":true}')
            except Exception as e:
                self._send(400, json.dumps({'error': '数据格式错误: %s' % e},
                                           ensure_ascii=False))
        elif self.path == '/api/dingtalk/config':
            try:
                length = int(self.headers.get('Content-Length', 0))
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('配置需为 JSON 对象')
                conf = ding_conf()
                old = conf.get('lastSent', '')
                for k in ('webhook', 'secret', 'keyword', 'enabled'):
                    if k in data:
                        conf[k] = data[k]
                if isinstance(data.get('schedule'), dict):
                    conf['schedule'].update(data['schedule'])
                    try:
                        wd = int(conf['schedule'].get('weekday', 0))
                        if not 0 <= wd <= 6:
                            raise ValueError
                        conf['schedule']['weekday'] = wd
                    except (TypeError, ValueError):
                        conf['schedule']['weekday'] = 0
                    tm = str(conf['schedule'].get('time') or '09:00')
                    try:
                        datetime.datetime.strptime(tm, '%H:%M')
                    except ValueError:
                        tm = '09:00'
                    conf['schedule']['time'] = tm
                if isinstance(data.get('report'), dict):
                    conf['report'].update(data['report'])
                conf['lastSent'] = old
                ding_save(conf)
                self._send(200, json.dumps({'ok': True, 'config': conf}, ensure_ascii=False))
            except Exception as e:
                self._send(400, json.dumps({'error': '配置保存失败: %s' % e}, ensure_ascii=False))
        elif self.path == '/api/dingtalk/test':
            try:
                result = ding_send('需求进度管理 · 钉钉机器人测试 ' +
                                   datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
                self._send(200, json.dumps({'ok': True, 'result': result}, ensure_ascii=False))
            except Exception as e:
                self._send(400, json.dumps({'error': str(e)}, ensure_ascii=False))
        elif self.path == '/api/dingtalk/send':
            try:
                length = int(self.headers.get('Content-Length', 0))
                data = json.loads(self.rfile.read(length) or b'{}')
                text = data.get('text') if isinstance(data, dict) else ''
                if not isinstance(text, str) or not text.strip():
                    raise ValueError('消息内容不能为空')
                result = ding_send(text)
                self._send(200, json.dumps({'ok': True, 'result': result}, ensure_ascii=False))
            except Exception as e:
                self._send(400, json.dumps({'error': str(e)}, ensure_ascii=False))
        elif self.path == '/api/dingtalk/notify':
            # 创建需求后通知负责人：text + atMobiles + atUserIds
            try:
                length = int(self.headers.get('Content-Length', 0))
                data = json.loads(self.rfile.read(length) or b'{}')
                if not isinstance(data, dict):
                    raise ValueError('请求体需为 JSON 对象')
                text = data.get('text')
                if not isinstance(text, str) or not text.strip():
                    raise ValueError('消息内容不能为空')
                mobiles = data.get('atMobiles') or []
                userids = data.get('atUserIds') or []
                if not isinstance(mobiles, list) or not isinstance(userids, list):
                    raise ValueError('atMobiles / atUserIds 需为数组')
                result = ding_send(text, at_mobiles=mobiles, at_userids=userids)
                self._send(200, json.dumps({'ok': True, 'result': result}, ensure_ascii=False))
            except Exception as e:
                self._send(400, json.dumps({'error': str(e)}, ensure_ascii=False))
        elif self.path == '/api/ai':
            conf = ai_conf()
            if not (conf['endpoint'] and conf['key']):
                self._send(400, json.dumps(
                    {'error': '服务器未配置 AI：在 %s 写入 endpoint/key/model 后重启服务'
                              % os.path.basename(AICFG)}, ensure_ascii=False))
                return
            try:
                length = int(self.headers.get('Content-Length', 0))
                payload = json.loads(self.rfile.read(length))
                payload['model'] = conf['model'] or payload.get('model', '')
                payload.setdefault('temperature', 0)
                req = Request(conf['endpoint'],
                              data=json.dumps(payload).encode('utf-8'), method='POST')
                req.add_header('Content-Type', 'application/json')
                req.add_header('Authorization', 'Bearer ' + conf['key'])
                with urlopen(req, timeout=120) as resp:
                    self._send(resp.status, resp.read())
            except HTTPError as e:
                self._send(e.code, e.read())
            except URLError as e:
                self._send(502, json.dumps({'error': '无法连接 AI 接口: %s' % e.reason},
                                           ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({'error': 'AI 转发失败: %s' % e},
                                           ensure_ascii=False))
        else:
            self._send(404, '{"error":"not found"}')


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get('PORT', '8080'))
    print('需求进度管理服务已启动: http://0.0.0.0:%d/' % port)
    print('  - 数据文件: %s' % DB)
    print('  - AI 配置: %s %s' % (AICFG, '（已配置）' if ai_conf()['key'] else '（未配置，AI 建任务不可用）'))
    ding = ding_conf()
    print('  - 钉钉配置: %s %s，定时=%s %s'
          % (DINGCFG, '（已配置）' if ding['webhook'] else '（未配置）',
             '开' if ding['schedule']['enabled'] else '关', ding['schedule']['time']))
    threading.Thread(target=scheduler_loop, daemon=True).start()
    print('按 Ctrl+C 停止')
    try:
        ThreadingHTTPServer(('0.0.0.0', port), Handler).serve_forever()
    except KeyboardInterrupt:
        print('\n已停止')
