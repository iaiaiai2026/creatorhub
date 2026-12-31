"""交互式浏览器登录统一门面，各平台实现拆分至 login_* 子模块。"""
from __future__ import annotations

from app.browser.login_xhs import (
    XhsSecurityVerificationRequired,
    interactive_xhs_creator_login,
    interactive_xhs_login,
)
from app.browser.login_platforms import (
    interactive_bilibili_creator_login,
    interactive_bilibili_login,
    interactive_channels_creator_login,
    interactive_channels_login,
    interactive_creator_login,
    interactive_instagram_creator_login,
    interactive_instagram_login,
    interactive_ks_creator_login,
    interactive_ks_login,
    interactive_login,
    interactive_tiktok_login,
    interactive_twitter_creator_login,
    interactive_twitter_login,
    interactive_facebook_creator_login,
    interactive_facebook_login,
    interactive_youtube_creator_login,
    interactive_youtube_login,
)
from app.browser.login_rednote import (
    RednoteSecurityVerificationRequired,
    interactive_rednote_creator_login,
    interactive_rednote_login,
)

from app.browser.login_common import _read_nickname, _reuse_or_create_login_page  # noqa: F401
from app.browser.login_platforms import (  # noqa: F401
    _KS_HOME_URL,
    _channels_auth_response_ok,
    _channels_login_ready,
    _click_ks_login_button,
    _ks_web_login_ready,
)
from app.browser.login_xhs import (  # noqa: F401
    _is_xhs_security_verification_url,
    _xhs_page_identity,
)

__all__ = ['RednoteSecurityVerificationRequired', 'XhsSecurityVerificationRequired', 'interactive_bilibili_creator_login', 'interactive_bilibili_login', 'interactive_channels_creator_login', 'interactive_channels_login', 'interactive_creator_login', 'interactive_facebook_creator_login', 'interactive_facebook_login', 'interactive_instagram_creator_login', 'interactive_instagram_login', 'interactive_ks_creator_login', 'interactive_ks_login', 'interactive_login', 'interactive_rednote_creator_login', 'interactive_rednote_login', 'interactive_tiktok_login', 'interactive_twitter_creator_login', 'interactive_twitter_login', 'interactive_xhs_creator_login', 'interactive_xhs_login', 'interactive_youtube_creator_login', 'interactive_youtube_login']
