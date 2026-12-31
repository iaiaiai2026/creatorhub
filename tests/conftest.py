"""全局 pytest fixture。

发布引擎失败路径会调 dispatch_ai_fix 派真实的 `claude -p` 修复代理；
测试库是 tmp 临时库（任务 #1「预约样本」等 fixture 任务），派出去的代理
对测试毫无意义，还会写真实 data/claude-fix/ 与 claude-fix.log、发飞书卡片
（2026-12-31 一天泄漏了约 30 次）。这里整体封掉，测试如需验证派修行为
可自行重新绑定 app.engine.publish_jobs.dispatch_ai_fix。
"""
import pytest


@pytest.fixture(autouse=True)
def _no_ai_fix_dispatch(monkeypatch):
    import app.engine.publish_jobs as publish_jobs

    def _noop_dispatch(**_kwargs):
        return True

    monkeypatch.setattr(publish_jobs, "dispatch_ai_fix", _noop_dispatch)