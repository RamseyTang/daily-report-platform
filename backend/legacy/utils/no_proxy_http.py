"""
统一的"无代理"HTTP 工具，用于国内 API 调用（akshare / eastmoney / sina / tencent / 10jqka 等）。

背景问题
━━━━━━━━
用户本机常开 Clash/V2Ray 等境外代理，HTTP_PROXY/HTTPS_PROXY 被设到代理端口，或
macOS System Preferences → Network → Proxies 里配了系统级代理。
但国内财经 API 走代理反而不通，典型报错：
    ProxyError: HTTPSConnectionPool(host='push2.eastmoney.com', port=443):
    Max retries exceeded ...

仅 pop 环境变量不够，因为：
  - requests 默认 trust_env=True，会调 urllib.request.getproxies()
  - urllib.request.getproxies() 在 macOS 上会从 System Configuration 读系统级代理
  - 部分库（akshare/某些老爬虫）直接用 requests.get(url) 而非自定义 session

两个入口
━━━━━━━━
  no_proxy_session()  —— 新建 trust_env=False + 显式空 proxies 的 requests.Session
                          （用于本仓库自己写的 HTTP 直连代码）

  no_proxy_call(fn)   —— 在 fn 执行期间 monkey-patch：
                            1. pop 全部代理环境变量
                            2. urllib.request.getproxies → {}
                            3. requests.utils.getproxies → {}（早期绑定需单独 patch）
                          fn 结束后全部还原。
                          （用于 akshare 等无法直接传 session 的三方库）
"""

from __future__ import annotations

import os
import threading
import time

_PROXY_ENV_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
    "ALL_PROXY", "all_proxy",
)

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

_NO_PROXY_CALL_LOCK = threading.RLock()


def no_proxy_session():
    """创建一个 trust_env=False + 显式空 proxies 的 requests.Session。"""
    import requests
    s = requests.Session()
    s.trust_env = False
    s.proxies = {}
    s.headers.update({
        "User-Agent": _UA,
        "Accept": "application/json,text/plain,*/*",
    })
    return s


def no_proxy_call(
    fn,
    *args,
    timeout: float | None = None,
    retries: int = 1,
    retry_delay: float = 0.5,
    **kwargs,
):
    """
    执行 fn 期间彻底屏蔽代理：
      - pop 代理环境变量（HTTP_PROXY / HTTPS_PROXY / ALL_PROXY 及小写变体）
      - monkey-patch urllib.request.getproxies → {}
      - monkey-patch requests.utils.getproxies → {}（因 "from ... import getproxies" 早期绑定）
      - monkey-patch requests.Session，使三方库内部新建 session 也 trust_env=False
      - 对东财这类偶发 RemoteDisconnected 的接口做轻量重试
    执行完 finally 段全部还原。
    """
    with _NO_PROXY_CALL_LOCK:
        import urllib.request as _ur
        try:
            import requests.sessions as _rs
            import requests.utils as _ru
        except Exception:  # requests 未装时不挂
            _rs = None
            _ru = None

        saved_env = {k: os.environ.pop(k) for k in _PROXY_ENV_KEYS if k in os.environ}
        orig_ur_getproxies = _ur.getproxies
        orig_ru_getproxies = getattr(_ru, "getproxies", None) if _ru else None
        orig_ru_get_environ_proxies = getattr(_ru, "get_environ_proxies", None) if _ru else None
        orig_session_init = getattr(_rs.Session, "__init__", None) if _rs else None
        orig_session_request = getattr(_rs.Session, "request", None) if _rs else None
        orig_session_merge_env = (
            getattr(_rs.Session, "merge_environment_settings", None) if _rs else None
        )

        _ur.getproxies = lambda: {}
        if _ru and orig_ru_getproxies is not None:
            _ru.getproxies = lambda: {}
        if _ru and orig_ru_get_environ_proxies is not None:
            _ru.get_environ_proxies = lambda *a, **k: {}
        if _rs and orig_session_init:
            def _session_init_no_proxy(self, *init_args, **init_kwargs):
                orig_session_init(self, *init_args, **init_kwargs)
                self.trust_env = False
                self.proxies = {}
                self.headers.update({
                    "User-Agent": _UA,
                    "Accept": "application/json,text/plain,*/*",
                })

            _rs.Session.__init__ = _session_init_no_proxy
        if _rs and orig_session_merge_env:
            def _merge_environment_no_proxy(self, url, proxies, stream, verify, cert):
                settings = orig_session_merge_env(self, url, {}, stream, verify, cert)
                settings["proxies"] = {}
                return settings

            _rs.Session.merge_environment_settings = _merge_environment_no_proxy
        if _rs and orig_session_request:
            def _request_no_proxy(self, method, url, **request_kwargs):
                self.trust_env = False
                self.proxies = {}
                if timeout:
                    request_kwargs.setdefault("timeout", timeout)
                headers = request_kwargs.get("headers")
                if headers is None:
                    request_kwargs["headers"] = {"User-Agent": _UA}
                else:
                    headers.setdefault("User-Agent", _UA)
                request_kwargs["proxies"] = {}
                return orig_session_request(self, method, url, **request_kwargs)

            _rs.Session.request = _request_no_proxy

        try:
            attempts = max(1, int(retries or 0) + 1)
            last_exc = None
            for attempt in range(attempts):
                try:
                    return fn(*args, **kwargs)
                except Exception as e:
                    last_exc = e
                    if attempt >= attempts - 1:
                        raise
                    time.sleep(max(0.0, float(retry_delay or 0)) * (attempt + 1))
            raise last_exc  # pragma: no cover
        finally:
            _ur.getproxies = orig_ur_getproxies
            if _ru and orig_ru_getproxies is not None:
                _ru.getproxies = orig_ru_getproxies
            if _ru and orig_ru_get_environ_proxies is not None:
                _ru.get_environ_proxies = orig_ru_get_environ_proxies
            if _rs and orig_session_init:
                _rs.Session.__init__ = orig_session_init
            if _rs and orig_session_request:
                _rs.Session.request = orig_session_request
            if _rs and orig_session_merge_env:
                _rs.Session.merge_environment_settings = orig_session_merge_env
            os.environ.update(saved_env)


def decode_response(r) -> str:
    """同花顺/新浪页面编码可能是 GBK，做个兜底解码。"""
    raw = r.content
    for enc in ("utf-8", "gbk", "gb2312", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")
