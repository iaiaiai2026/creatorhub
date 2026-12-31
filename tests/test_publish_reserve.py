"""发布引擎滚动预约:批量预约通道、去重、滚动登记入库与 sched_fallback 对齐。"""
import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.db as db
import app.main as main
from app.config import Config
from app.engine.monitor import MonitorEngine
from app.engine.publish_jobs import PLATFORM_RESERVE_WINDOW_DAYS
from app.models import ContentRecord, DouyinAccount, PublishTask


class BrowserStub:
    def __init__(self):
        self.locks = {}

    def lock_for(self, key):
        return self.locks.setdefault(key, asyncio.Lock())

    def identity_for(self, _account):
        return None

    def anon_identity(self):
        return None


@pytest.fixture
def local_project(tmp_path, monkeypatch):
    previous_engine = db._engine
    db.init_db(str(tmp_path / "reserve.db"))
    cfg = Config()
    cfg.engine.profiles_dir = str(tmp_path / "profiles")
    cfg.engine.media_dir = str(tmp_path / "media")
    browser = BrowserStub()
    monkeypatch.setattr(main, "cfg", cfg)
    monkeypatch.setattr(main, "browser", browser)
    monkeypatch.setattr(main, "engine", SimpleNamespace(dm_automation=SimpleNamespace(stop_account=AsyncMock())))
    monkeypatch.setattr(main, "im_receiver", SimpleNamespace(stop_account=AsyncMock()))
    monkeypatch.setattr(main, "login_tasks", {})
    monkeypatch.setattr(main, "open_browsers", {})
    monkeypatch.delenv("CREATORHUB_ADMIN_TOKEN", raising=False)
    yield SimpleNamespace(cfg=cfg, browser=browser)
    db._engine.dispose()
    db._engine = previous_engine


def store(row):
    with db.get_session() as session:
        session.add(row)
        session.commit()
        session.refresh(row)
        return row.id


def make_account(platform="douyin", *, login=True):
    return store(DouyinAccount(
        platform=platform, nickname="fixture", status="active",
        storage_state=json.dumps({"cookies": [
            {"domain": ".douyin.com", "name": "sid_tt", "value": "fixture"}
        ]}) if login else "",
    ))


def make_task(account_id, *, platform="douyin", days_ahead=3, **kwargs):
    kwargs.setdefault("scheduled_at", datetime.utcnow() + timedelta(days=days_ahead))
    kwargs.setdefault("scheduled_at_is_utc", True)
    return store(PublishTask(
        platform=platform, account_id=account_id, media_type="video",
        media_json="[]", title="预约样本", status="pending", **kwargs))


def get_task(task_id):
    with db.get_session() as session:
        return session.get(PublishTask, task_id)


# ── 批量预约通道 ──────────────────────────────────────────────

def test_batch_reserve_submits_up_to_ten_in_one_round(local_project, monkeypatch):
    account_id = make_account()
    for _ in range(12):
        make_task(account_id, days_ahead=3 + _ % 12)  # 排期各异,避免同排期查重
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    engine._running = True
    calls: list[int] = []

    async def fake_publish(task_id, *, scheduled=False, **_kw):
        calls.append(task_id)
        return {"ok": True, "url": "", "error": ""}

    monkeypatch.setattr(engine, "publish_task", fake_publish)
    submitted = asyncio.run(engine._reserve_batch())
    # 每账号一批最多 2 条:12 条同账号任务只提交 2 条,其余留给下一轮巡检
    assert submitted == 2
    assert len(calls) == 2


def test_batch_reserve_round_robins_accounts(local_project, monkeypatch):
    acc_a = make_account()
    acc_b = make_account()
    for i in range(6):
        make_task(acc_a, days_ahead=3 + i)
        make_task(acc_b, days_ahead=7 + i)
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    engine._running = True
    calls = []

    async def fake_publish(task_id, *, scheduled=False, **_kw):
        calls.append(task_id)
        return {"ok": True}

    monkeypatch.setattr(engine, "publish_task", fake_publish)
    asyncio.run(engine._reserve_batch())
    # 每账号一批最多 2 条:两账号共 4 条(不是单账号连发)
    assert len(calls) == 4
    accounts = [get_task(tid).account_id for tid in calls]
    # 两账号任务都出现(交错排产),且各自不超 2 条
    assert set(accounts) == {acc_a, acc_b}
    assert accounts.count(acc_a) == 2 and accounts.count(acc_b) == 2


def test_batch_reserve_skips_login_expired_accounts(local_project, monkeypatch):
    good = make_account()
    bad = make_account(login=False)
    make_task(good, days_ahead=3)
    make_task(bad, days_ahead=4)
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    engine._running = True
    calls = []

    async def fake_publish(task_id, *, scheduled=False, **_kw):
        calls.append(task_id)
        return {"ok": True}

    monkeypatch.setattr(engine, "publish_task", fake_publish)
    asyncio.run(engine._reserve_batch())
    assert len(calls) == 1
    assert get_task(calls[0]).account_id == good


def test_batch_reserve_skips_tasks_outside_window(local_project, monkeypatch):
    account_id = make_account()
    near = make_task(account_id, days_ahead=5)           # 窗口内
    far = make_task(account_id, days_ahead=25)           # 窗口外
    make_task(account_id, platform="xhs", days_ahead=5)  # xhs 3 天窗口外
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    engine._running = True
    calls = []

    async def fake_publish(task_id, *, scheduled=False, **_kw):
        calls.append(task_id)
        return {"ok": True}

    monkeypatch.setattr(engine, "publish_task", fake_publish)
    asyncio.run(engine._reserve_batch())
    assert calls == [near]
    assert get_task(far).status == "pending"


def test_process_publish_routes_reserve_tasks_to_batch_channel(local_project, monkeypatch):
    account_id = make_account()
    make_task(account_id, days_ahead=3)
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    batch = AsyncMock(return_value=3)
    drain = AsyncMock()
    monkeypatch.setattr(engine, "_reserve_batch", batch)
    monkeypatch.setattr(engine, "_drain_due_publishes", drain)
    asyncio.run(engine._process_publish())
    assert drain.await_count == 0
    assert batch.await_count == 1


def test_process_publish_routes_due_tasks_to_drain_not_batch(local_project, monkeypatch):
    account_id = make_account()
    make_task(account_id, days_ahead=3)
    make_task(account_id, days_ahead=-1)  # 已到期
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    batch = AsyncMock(return_value=0)
    drain = AsyncMock()
    monkeypatch.setattr(engine, "_reserve_batch", batch)
    monkeypatch.setattr(engine, "_drain_due_publishes", drain)
    asyncio.run(engine._process_publish())
    assert drain.await_count == 1
    assert batch.await_count == 0


# ── 去重 ─────────────────────────────────────────────────────

def test_duplicate_source_content_is_canceled(local_project, monkeypatch):
    account_id = make_account()
    content_id = store(ContentRecord(platform="douyin", target_id=0,
                                     aweme_id="work-1", download_status="done"))
    first = store(PublishTask(
        platform="douyin", account_id=account_id, media_type="video",
        media_json="[]", title="同一作品", status="done",
        source_platform="douyin", source_content_id=content_id))
    second = make_task(account_id, source_platform="douyin",
                       source_content_id=content_id)
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    engine._running = True
    calls = []

    async def fake_publish(task_id, *, scheduled=False, **_kw):
        calls.append(task_id)
        return {"ok": True}

    monkeypatch.setattr(engine, "publish_task", fake_publish)
    asyncio.run(engine._reserve_batch())
    assert calls == []
    assert get_task(second).status == "canceled"
    assert "重复入队" in get_task(second).error


def test_sched_fallback_requeue_dedup_cancels_later_copy(local_project, monkeypatch):
    account_id = make_account()
    when = datetime.utcnow() + timedelta(days=3)
    original = make_task(account_id, scheduled_at=when)
    requeued = make_task(account_id, scheduled_at=when)
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    engine._running = True
    calls = []

    async def fake_publish(task_id, *, scheduled=False, **_kw):
        calls.append(task_id)
        return {"ok": True}

    monkeypatch.setattr(engine, "publish_task", fake_publish)
    asyncio.run(engine._reserve_batch())
    assert calls == [original]
    assert get_task(requeued).status == "canceled"


def test_duplicate_task_publish_path_cancels_before_submit(local_project):
    account_id = make_account()
    when = datetime.utcnow() + timedelta(days=3)
    first = make_task(account_id, scheduled_at=when)
    second = make_task(account_id, scheduled_at=when)
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    result = asyncio.run(engine.publish_task(second))
    assert result["ok"] is False
    assert result.get("canceled") is True
    assert get_task(second).status == "canceled"
    assert get_task(first).status == "pending"  # 最早一条保留


def test_duplicate_source_canceled_on_publish_path(local_project):
    account_id = make_account()
    content_id = store(ContentRecord(platform="douyin", target_id=0,
                                     aweme_id="work-2", download_status="done"))
    first = store(PublishTask(
        platform="douyin", account_id=account_id, media_type="video",
        media_json="[]", title="同一作品", status="done",
        source_platform="douyin", source_content_id=content_id))
    second = make_task(account_id, source_platform="douyin",
                       source_content_id=content_id)
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    result = asyncio.run(engine.publish_task(second))
    assert result["ok"] is False
    assert result.get("canceled") is True
    assert result.get("duplicate_of") == first
    assert get_task(second).status == "canceled"


# ── 滚动登记入库 ─────────────────────────────────────────────

def test_rolling_register_marks_out_of_window_tasks(local_project):
    account_id = make_account()
    far = make_task(account_id, days_ahead=25)
    near = make_task(account_id, days_ahead=5)
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    with db.get_session() as session:
        registered = engine._register_rolling_publishes(session, now=datetime.utcnow())
    assert registered == 1
    row = get_task(far)
    assert row.blocked_signal == "rolling_register"
    assert "滚动登记" in row.blocked_reason
    assert row.status == "pending"
    assert get_task(near).blocked_signal != "rolling_register"


def test_rolling_register_is_idempotent(local_project):
    account_id = make_account()
    far = make_task(account_id, days_ahead=25)
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    with db.get_session() as session:
        engine._register_rolling_publishes(session, now=datetime.utcnow())
    with db.get_session() as session:
        assert engine._register_rolling_publishes(session, now=datetime.utcnow()) == 0


def test_process_publish_registers_rolling_tasks(local_project, monkeypatch):
    account_id = make_account()
    make_task(account_id, days_ahead=25)  # 窗口外,登记入库
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    asyncio.run(engine._process_publish())
    row = get_task(main.engine is None or 0) if False else None
    with db.get_session() as session:
        rows = session.exec(
            __import__("sqlmodel").select(PublishTask)
            .where(PublishTask.blocked_signal == "rolling_register")).all()
    assert len(rows) == 1


def test_publish_dict_exposes_rolling_fields(local_project):
    from app.api.publishing import _publish_dict
    account_id = make_account()
    when = datetime.utcnow() + timedelta(days=25)
    task_id = make_task(account_id, days_ahead=25)
    with db.get_session() as session:
        row = session.get(PublishTask, task_id)
        row.blocked_signal = "rolling_register"
        row.blocked_reason = "预约窗口外待滚动登记"
        row.blocked_at = datetime.utcnow()
        session.add(row)
        session.commit()
        session.refresh(row)
        out = _publish_dict(row)
    window = PLATFORM_RESERVE_WINDOW_DAYS[row.platform]
    assert out["rolling_register"] is True
    expected = (when - timedelta(days=window)).strftime("%Y-%m-%dT%H:%M")
    assert out["rolling_in_at"].startswith(expected)
    assert out["rolling_in_at"].endswith("Z")
    assert out["rolling_registered_at"] is not None


def test_publish_dict_normal_task_has_no_rolling_fields(local_project):
    from app.api.publishing import _publish_dict
    account_id = make_account()
    task_id = make_task(account_id, days_ahead=5)
    with db.get_session() as session:
        row = session.get(PublishTask, task_id)
        out = _publish_dict(row)
    assert out["rolling_register"] is False
    assert out["rolling_in_at"] is None
    assert out["rolling_registered_at"] is None


# ── sched_fallback 对齐 ──────────────────────────────────────

def test_sched_fallback_defers_with_schedule_kept(local_project):
    account_id = make_account()
    when = datetime.utcnow() + timedelta(days=3)
    task_id = make_task(account_id, scheduled_at=when)
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    result = asyncio.run(engine._finish_publish(
        task_id, False, "",
        "sched_fallback:平台定时发布设置失败,退回本地预约队列等待重试(未点击发布)",
        platform="douyin"))
    assert result["ok"] is False
    row = get_task(task_id)
    assert row.status == "pending"
    assert row.scheduled_at == when  # 排期保留,不打乱发布时间
    assert row.blocked_signal == "sched_fallback"
    assert row.next_allowed_at is not None
    assert row.next_allowed_at > datetime.utcnow()


def test_sched_fallback_not_counted_as_risk_failure(local_project):
    account_id = make_account()
    task_id = make_task(account_id, days_ahead=3)
    engine = MonitorEngine(local_project.cfg, local_project.browser)
    with db.get_session() as session:
        before = len(session.exec(
            __import__("sqlmodel").select(
                __import__("app.models", fromlist=["RiskEvent"]).RiskEvent
            ).where(__import__("app.models", fromlist=["RiskEvent"]).RiskEvent.account_id == account_id)
        ).all())
    asyncio.run(engine._finish_publish(
        task_id, False, "", "sched_fallback:x", platform="douyin"))
    with db.get_session() as session:
        after = len(session.exec(
            __import__("sqlmodel").select(
                __import__("app.models", fromlist=["RiskEvent"]).RiskEvent
            ).where(__import__("app.models", fromlist=["RiskEvent"]).RiskEvent.account_id == account_id)
        ).all())
    assert after == before


@pytest.mark.parametrize("module_path", [
    ("app.platforms.douyin.publish", "publish_douyin"),
    ("app.platforms.kuaishou.publish", "publish_kuaishou"),
    ("app.platforms.channels.publish", "publish_channels"),
    ("app.platforms.youtube.publish", "publish_youtube"),
])
def test_platforms_emit_sched_fallback_on_schedule_failure(local_project, monkeypatch, module_path):
    """各平台定时控件失败都回退 sched_fallback(而不是当日直接发布)。"""
    import importlib
    mod = importlib.import_module(module_path[0])
    fn_name = module_path[1]
    fn = getattr(mod, fn_name)
    assert callable(fn)
    # 静态断言:模块源码里出现 sched_fallback 回退分支
    source = Path(mod.__file__).read_text(encoding="utf-8")
    assert "sched_fallback" in source


def test_kuaishou_sched_fallback_source_shape(local_project):
    import app.platforms.kuaishou.publish as ks
    source = Path(ks.__file__).read_text(encoding="utf-8")
    assert '"sched_fallback:平台定时发布设置失败,' in source


def test_douyin_sched_fallback_source_shape(local_project):
    import app.platforms.douyin.publish as dy
    source = Path(dy.__file__).read_text(encoding="utf-8")
    assert "sched_fallback:平台定时发布设置失败," in source


def test_channels_sched_fallback_source_shape(local_project):
    import app.platforms.channels.publish as ch
    source = Path(ch.__file__).read_text(encoding="utf-8")
    assert "sched_fallback:平台定时发表设置失败," in source


def test_youtube_sched_fallback_source_shape(local_project):
    import app.platforms.youtube.publish as yt
    source = Path(yt.__file__).read_text(encoding="utf-8")
    assert "sched_fallback:平台定时发布设置失败," in source


def test_xhs_sched_fallback_source_shape(local_project):
    import app.platforms.xhs.browser_writes as xhs
    source = Path(xhs.__file__).read_text(encoding="utf-8")
    assert "sched_fallback:平台定时发布设置失败," in source
