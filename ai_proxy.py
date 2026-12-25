#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI 本地转发代理：解决浏览器跨域(CORS)拦截导致的 "Failed to fetch"。

用法:
    python ai_proxy.py            # 默认端口 8399
    python ai_proxy.py 9000       # 指定端口

然后在「需求进度管理.html」的 AI 弹窗里:
    1. API 地址照常填厂商真实地址(如 https://api.deepseek.com/v1/chat/completions)
    2. 勾选「通过本地代理转发」，代理地址填 http://127.0.0.1:8399/
    3. 正常使用

原理: 页面请求发给本脚本，脚本把请求体原样转发给 X-Target-URL 指定的真实地址，
并把响应带回，同时附加 Access-Control-Allow-Origin 头让浏览器放行。
Key 只经过你本机，不经过任何第三方。
"""
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8399


class Proxy(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # 安静运行

    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', '*')
        self.send_header('Access-Control-Allow-Methods', 'POST, OPTIONS')

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_POST(self):
        target = self.headers.get('X-Target-URL')
        if not target:
            self._reply(400, {'error': 'missing X-Target-URL header'})
            return
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            req = Request(target, data=body, method='POST')
            for k in ('Content-Type', 'Authorization'):
                if self.headers.get(k):
                    req.add_header(k, self.headers[k])
            with urlopen(req, timeout=120) as resp:
                self._reply(resp.status, resp.read(), raw=True)
        except HTTPError as e:
            self._reply(e.code, e.read(), raw=True)
        except URLError as e:
            self._reply(502, {'error': 'proxy 无法连接目标地址: %s' % e.reason})
        except Exception as e:
            self._reply(502, {'error': 'proxy 错误: %s' % e})

    def _reply(self, status, payload, raw=False):
        data = payload if raw else __import__('json').dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self._cors()
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.end_headers()
        self.wfile.write(data)


if __name__ == '__main__':
    print('AI 本地代理已启动: http://127.0.0.1:%d  (按 Ctrl+C 停止)' % PORT)
    try:
        HTTPServer(('127.0.0.1', PORT), Proxy).serve_forever()
    except KeyboardInterrupt:
        print('\n已停止')
