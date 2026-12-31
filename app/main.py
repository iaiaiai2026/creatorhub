"""CreatorHub ASGI 服务入口：负责中间件、生命周期、静态资源与子路由装配。"""
from __future__ import annotations

import mimetypes
import sys

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from . import runtime
from .api import register_routes
from .local_access import LocalAccessMiddleware
from .logging_setup import RequestLoggingMiddleware
from .services.lifecycle import lifespan

# 快照测试兼容层：以下名字在重构后拆分到 api/services/browser 子模块，
# 测试仍从 app.main 导入；此处集中 re-export，不改变任何运行语义。
from app.api.comments import WatchUpdate, list_comments, update_watch  # noqa: F401
from app.api.contents import all_contents  # noqa: F401
from app.api.monitors import TargetUpdate, update_monitor  # noqa: F401
from app.api import proxies as _proxies_api  # noqa: F401
from app.api.proxies import (  # noqa: F401
    PoolProxyIn,
    ProxyImportIn,
    _detect_proxy,
    _proxy_probe_error,
    _proxy_probe_status,
    _proxy_status_from_detail,
    _proxy_status_ok,
    ProxyDetectIn,
    ProxyIn,
    add_proxy,
    detect_proxy,
    import_proxies,
    set_account_proxy,
    test_account_proxy,
    test_proxy_entry,
)
from app.api.proxies import _mask_proxy  # noqa: F401
from app.api.publishing import PublishUpdate, update_publish  # noqa: F401
from app.browser.account_hub import _norm_channels_work, _norm_tiktok_work  # noqa: F401
from app.browser.login import (  # noqa: F401
    _channels_auth_response_ok,
    _is_xhs_security_verification_url,
    _read_nickname,
)
from app.engine.collection import _content_error_after_download  # noqa: F401
from app.api.account_browser import _opened_page_login_state  # noqa: F401
from app.browser import fetch_self_profile, fetch_videos, fetch_xhs_note_detail, fetch_xhs_self_profile  # noqa: F401
from app.browser.tiktok_fetcher import fetch_tiktok_self_profile  # noqa: F401

from app.platforms.douyin import DouyinClient, resolve_sec_uid  # noqa: F401
from app.platforms.kuaishou import resolve_ks_user_id  # noqa: F401
from app.platforms.xhs import XhsApiClient  # noqa: F401
from app.platforms.xhs import resolve_user as xhs_resolve_user  # noqa: F401

from app.engine.monitor import _round_robin_by_account  # noqa: F401
from app.api.collections import (  # noqa: F401
    create_keyword_collection,
    export_keyword_collection,
    keyword_collection_content_media,
    keyword_collection_local_media,
    list_keyword_collection_comments,
    list_keyword_collections,
    update_keyword_collection,
)
from app.services.collections import (  # noqa: F401
    KeywordCollectionIn,
    _collection_content_dict,
    _collection_error_for_display,
    _collection_job_dict,
    _collection_keywords,
)
from app.services.metadata import _load_meta_tags, _meta_tags  # noqa: F401
from app.services.account_profiles import _enrich_account_profile  # noqa: F401
from app.api.accounts import refresh_account_profile  # noqa: F401
from app.api.published_notes import (  # noqa: F401
    _xhs_account_uid,
    list_published_notes,
    publish_note_comments,
    publish_note_media,
)
from app.platforms.douyin import resolve_aweme_id  # noqa: F401


WEB_DIR = runtime.WEB_DIR

# Windows 注册表常被第三方编辑器改写为非标准 Content Type（如 .css -> application/x-css、
# .js -> text/plain），配合 nosniff 会被浏览器拒载；启动时显式锁定标准 Web/媒体 MIME 映射。
_STANDARD_MIME_TYPES: tuple[tuple[str, str], ...] = (
    (".css", "text/css"),
    (".js", "text/javascript"),
    (".mjs", "text/javascript"),
    (".html", "text/html"),
    (".htm", "text/html"),
    (".json", "application/json"),
    (".svg", "image/svg+xml"),
    (".ico", "image/x-icon"),
    (".png", "image/png"),
    (".jpg", "image/jpeg"),
    (".jpeg", "image/jpeg"),
    (".gif", "image/gif"),
    (".webp", "image/webp"),
    (".avif", "image/avif"),
    (".woff", "font/woff"),
    (".woff2", "font/woff2"),
    (".ttf", "font/ttf"),
    (".wasm", "application/wasm"),
    (".txt", "text/plain"),
    (".mp4", "video/mp4"),
    (".webm", "video/webm"),
    (".mov", "video/quicktime"),
    (".mp3", "audio/mpeg"),
    (".m4a", "audio/mp4"),
)


def _ensure_standard_mime_types() -> None:
    for ext, media_type in _STANDARD_MIME_TYPES:
        mimetypes.add_type(media_type, ext, strict=True)


def create_app() -> FastAPI:
    """装配本地 FastAPI 应用实例（导入阶段不启动浏览器或后台协程）。"""
    _ensure_standard_mime_types()
    application = FastAPI(title="CreatorHub", lifespan=lifespan)
    application.add_middleware(LocalAccessMiddleware,
                               cfg_getter=lambda: runtime.cfg)
    application.add_middleware(RequestLoggingMiddleware, cfg_getter=lambda: runtime.cfg)
    register_routes(application)
    application.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")
    return application


app = create_app()


class _AliasModule(type(sys.modules[__name__])):
    """模块子类：把快照测试兼容的 main.* 名字动态转发到目标模块。

    app.main 重构后进程级状态（cfg/browser/engine/im_receiver/login_tasks/
    open_browsers）迁移到 app.runtime；_probe_proxy/_proxy_geo 解析在
    app.api.proxies。快照测试仍读写 main.cfg、patch main._probe_proxy 等，
    通过 __getattr__/__setattr__ 让 main 与目标模块共享同一引用/绑定。
    """

    _STATE_NAMES = frozenset(("cfg", "browser", "engine", "im_receiver",
                              "login_tasks", "open_browsers"))
    _PROXY_NAMES = frozenset(("_probe_proxy", "_proxy_geo"))

    def _target(self, name):
        return _proxies_api if name in self._PROXY_NAMES else runtime

    def _alias(self, name):
        return name in self._STATE_NAMES or name in self._PROXY_NAMES

    def __getattr__(self, name):
        if self._alias(name):
            target = self._target(name)
            return target.__dict__[name] if name in target.__dict__ \
                else getattr(target, name)
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if self._alias(name):
            setattr(self._target(name), name, value)
        else:
            super().__setattr__(name, value)

    def __delattr__(self, name):
        # monkeypatch.undo() 对 patch 过的名字执行 delattr；转发目标里删掉
        # 会让后续读取失败，因此别名上的 delattr 是 no-op（目标保留原值）。
        if not self._alias(name):
            super().__delattr__(name)


sys.modules[__name__].__class__ = _AliasModule
