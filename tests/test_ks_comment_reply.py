import asyncio
import pathlib
import re
import tempfile
import time

"""快手自动评论回复链路测试(任务卡 6809fc94)。

覆盖:
1. 选择器常量非退化 + @E 表情归一(ks_fetcher);
2. parse_ks_comment/flatten_ks_comments 双字段契约;
3. 候选生成:_discover_targets(kuaishou auto_reply) 打桩浏览器抓取;
4. run_comment_rule 生成任务(去重/字段全带);
5. execute_comment_task 把 reply_to_text/reply_to_nick/on_submit 传下去。

不启动浏览器:BrowserManager 真构造但不打开页面,快手抓取函数全部打桩,
数据库走临时 SQLite(init_db 是全局引擎,测试串行重建)。
"""

from app.config import Config
from app.db import get_session, init_db
from app.models import CommentRule, CommentTask, DouyinAccount
from app.risk import RiskDecision
# 先导 app.browser 打破循环导入(hub_works 依赖 platforms.kuaishou,
# 而 platforms.kuaishou 的包初始化又经 douyin 包引回 browser)。
from app.browser import ks_fetcher as ksf
from app.platforms.kuaishou import flatten_ks_comments, parse_ks_comment
from app.engine.monitor import MonitorEngine
from sqlmodel import select


def _make_engine() -> MonitorEngine:
    """临时 DB + 关风控/关有头/屏蔽媒体的引擎实例。"""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ch-ks-test-"))
    init_db(str(tmp / "test.db"))
    cfg = Config()
    cfg.engine.media_dir = str(tmp / "media")
    cfg.engine.profiles_dir = str(tmp / "profiles")
    cfg.risk_control.enabled = False
    cfg.engine.comment_browser_headed = False
    cfg.engine.block_media_resources = True
    browser = ksf.BrowserManager(cfg.engine.user_agent, cfg.engine.profiles_dir)
    return MonitorEngine(cfg, browser)


def _seed(account_id: int = 17) -> None:
    acc = DouyinAccount(
        id=account_id, platform="kuaishou", nickname="Ai训练师",
        sec_uid="3xdkexevwqk7cnm", uid="ks-uid-17", status="active",
        storage_state="{}",
    )
    with get_session() as s:
        s.add(acc)
        s.commit()


def _rule(**overrides) -> CommentRule:
    kwargs = dict(
        platform="kuaishou", name="快手自动回复", mode="auto_reply",
        account_id=17, target_kind="self",
        templates='["感谢{nick}支持"]', use_ai=False, compose_mode="template_only",
        daily_cap=20, min_gap_seconds=90, max_per_run=5, interval_seconds=1800,
        require_review=False, comment_scope="all", enabled=True,
    )
    kwargs.update(overrides)
    return CommentRule(**kwargs)


# ─────────────────── 1. 选择器常量 + @E 归一 ───────────────────


def test_comment_selector_constants_not_degenerate():
    assert len(ksf._COMMENT_ITEMS) >= 3
    assert len(set(ksf._COMMENT_ITEMS)) == len(ksf._COMMENT_ITEMS)
    assert all(s.strip() for s in ksf._COMMENT_ITEMS)
    assert ksf._REPLY_TEXT and all(t.strip() for t in ksf._REPLY_TEXT)
    assert len(ksf._REPLY_EXPAND_RE) >= 2
    for rx in ksf._REPLY_EXPAND_RE:
        assert rx.pattern.strip()
    assert ksf._COMMENT_INPUT and ksf._COMMENT_SUBMIT
    # 回复模式首选创作服务平台(cp.kuaishou.com)评论管理页选择器
    assert "article/comment" in ksf.CP_COMMENT_URL
    assert "{pid}" in ksf.CP_COMMENT_URL
    for group in (ksf._COMMENT_CP_ITEMS, ksf._COMMENT_CP_NICK,
                  ksf._COMMENT_CP_REPLY, ksf._COMMENT_CP_EDITOR,
                  ksf._COMMENT_CP_SUBMIT):
        assert len(group) >= 1
        assert all(s.strip() for s in group)
    # 作品页回退选择器里容器条目必须排在子元素通配之前
    assert ksf._COMMENT_ITEMS[0] == "div.comment-item"


def _norm(text: str) -> str:
    # 与 post_ks_comment 内嵌 _norm 相同规则(表情归一 + 去空白 + 截断)
    t = re.sub(r"\[[^\[\]]{1,12}\]", "@E", text or "")
    t = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]", "@E", t)
    return re.sub(r"\s+", "", t)[:40]


def test_norm_emoji_bracket_and_unicode():
    assert _norm("政法大学[赞]") == "政法大学@E"
    assert _norm("是不是真的") == "是不是真的"
    assert _norm("宋芽芽^-^") == "宋芽芽^-^"
    assert _norm("  骗你\n你是小狗\U0001F436 ") == "骗你你是小狗@E"
    assert len(_norm("长" * 100)) == 40


# ─────────────────── 2. parse/flatten 双字段契约 ───────────────────


def test_parse_ks_comment_rest_and_graphql_fields():
    rest = parse_ks_comment({
        "comment_id": "c1", "content": "是不是真的",
        "author_name": "宋芽芽^-^", "timestamp": 1798700000000,
    })
    assert rest == {
        "comment_id": "c1", "text": "是不是真的",
        "user_nickname": "宋芽芽^-^", "like_count": 0,
        "create_time": 1798700000, "reply_to": "",
    }
    gql = parse_ks_comment({
        "commentId": "c2", "text": "政法大学[赞]",
        "authorName": "MC三勇哥", "createTime": 1700000000,
        "replyToCommentId": "c1", "likedCount": "3",
    })
    assert gql["comment_id"] == "c2"
    assert gql["reply_to"] == "c1"
    assert gql["like_count"] == 3
    assert parse_ks_comment({"content": "无 id"}) is None
    assert parse_ks_comment(None) is None


def test_flatten_ks_comments_sub_comment_variants():
    raw = [
        {"comment_id": "r1", "content": "顶层",
         "subCommentsV2": [{"comment_id": "s1", "content": "子1"}]},
        {"comment_id": "r2", "content": "顶层2",
         "subComments": [{"comment_id": "s2", "content": "子2"}]},
    ]
    flat = flatten_ks_comments(raw)
    assert [c["comment_id"] for c in flat] == ["r1", "s1", "r2", "s2"]
    assert flatten_ks_comments([]) == []
    assert flatten_ks_comments(None) == []


# ─────────────────── 3. 候选生成(打桩抓取) ───────────────────


class _StubFetch:
    def __init__(self, videos, comments_by_pid):
        self.videos = videos
        self.comments = comments_by_pid
        self.calls = []

    async def fetch_ks_videos(self, mgr, identity, user_id, known, **kw):
        self.calls.append(("fetch_ks_videos", (user_id,)))
        return self.videos, {"nickname": "Ai训练师"}, ""

    async def fetch_ks_comments(self, mgr, identity, photo_id, known, **kw):
        self.calls.append(("fetch_ks_comments", (photo_id,)))
        return self.comments.get(photo_id, []), ""


def test_discover_targets_kuaishou_auto_reply(monkeypatch):
    engine = _make_engine()
    _seed()
    # parse_ks_feed 契约:photo{id, caption, timestamp},且必须有媒体才返回 Aweme
    videos = [{"photo": {"id": "p1", "caption": "作品一",
                         "timestamp": int(time.time()) * 1000,
                         "photoUrl": "https://example.com/p1.mp4"}}]
    comments = {
        "p1": [
            {"comment_id": "c1", "content": "政法大学[赞]",
             "author_name": "MC三勇哥", "create_time": 1700000000},
            {"comment_id": "c2", "content": "是不是真的",
             "author_name": "宋芽芽^-^", "create_time": 1700000001,
             "subCommentsV2": [{"comment_id": "c2r", "content": "真的",
                                 "author_name": "Ai训练师"}]},
        ]
    }
    stub = _StubFetch(videos, comments)
    import app.engine.comment_rules_runner as cr
    monkeypatch.setattr(cr, "fetch_ks_videos", stub.fetch_ks_videos)
    monkeypatch.setattr(cr, "fetch_ks_comments", stub.fetch_ks_comments)
    rf = {
        "platform": "kuaishou", "mode": "auto_reply", "target_kind": "self",
        "aweme_id": "", "xsec_token": "", "sec_uid": "",
        "account_uid": "ks-uid-17", "keyword": "",
        "recent_works": 5, "recent_days": 7,
    }
    cands, err = asyncio.run(engine._discover_targets(
        rf, "{}", "", "3xdkexevwqk7cnm", "Ai训练师", None))
    assert err == ""
    assert len(cands) == 2, f"应排除自己的子评论(c2r): {cands}"
    by_id = {c["target_comment_id"]: c for c in cands}
    assert by_id["c1"]["target_nick"] == "MC三勇哥"
    assert "政法大学" in by_id["c1"]["source_text"]
    assert by_id["c2"]["target_nick"] == "宋芽芽^-^"
    assert by_id["c1"]["aweme_id"] == "p1"
    assert by_id["c1"]["ctx"]["nick"] == "MC三勇哥"
    assert by_id["c1"]["is_reply"] is False


def test_discover_targets_specific_work_skips_feed(monkeypatch):
    engine = _make_engine()
    _seed()
    stub = _StubFetch([], {"pw": [{"comment_id": "cw", "content": "姐姐",
                                 "author_name": "芙宁娜", "create_time": 1}]})
    import app.engine.comment_rules_runner as cr
    monkeypatch.setattr(cr, "fetch_ks_videos", stub.fetch_ks_videos)
    monkeypatch.setattr(cr, "fetch_ks_comments", stub.fetch_ks_comments)
    rf = {
        "platform": "kuaishou", "mode": "auto_reply", "target_kind": "work",
        "aweme_id": "pw", "xsec_token": "", "sec_uid": "",
        "account_uid": "ks-uid-17", "keyword": "",
        "recent_works": 5, "recent_days": 0,
    }
    cands, err = asyncio.run(engine._discover_targets(
        rf, "{}", "", "3xdkexevwqk7cnm", "Ai训练师", None))
    assert err == ""
    names = [n for n, _ in stub.calls]
    assert "fetch_ks_videos" not in names
    assert ("fetch_ks_comments", ("pw",)) in stub.calls
    assert len(cands) == 1 and cands[0]["target_comment_id"] == "cw"
    assert cands[0]["work_desc"] == ""


# ─────────────────── 4. run_comment_rule 生成任务 ───────────────────


_POLICY = {
    "xhs_manual_only": False, "effective_review_required": False,
    "effective_min_gap_seconds": 0, "account_daily_cap": 0,
    "account_hourly_cap": 0, "jitter_enabled": False, "comment_jitter": 0,
}


def _patch_rule_run(engine, monkeypatch, stub):
    import app.engine.comment_rules_runner as cr
    monkeypatch.setattr(cr, "fetch_ks_videos", stub.fetch_ks_videos)
    monkeypatch.setattr(cr, "fetch_ks_comments", stub.fetch_ks_comments)
    monkeypatch.setattr(engine, "_resolve_rule_ai", lambda rf: (None, "AI 未启用"))
    monkeypatch.setattr(engine, "effective_comment_policy", lambda **kw: dict(_POLICY))
    monkeypatch.setattr(engine.risk, "preflight",
                        lambda *a, **kw: RiskDecision(True))


def test_run_comment_rule_creates_reply_tasks(monkeypatch):
    engine = _make_engine()
    _seed()
    videos = [{"photo": {"id": "p1", "caption": "作品一",
                         "timestamp": int(time.time()) * 1000,
                         "photoUrl": "https://example.com/p1.mp4"}}]
    comments = {"p1": [{"comment_id": "c1", "content": "姐姐",
                       "author_name": "芙宁娜", "create_time": 1700000000}]}
    stub = _StubFetch(videos, comments)
    _patch_rule_run(engine, monkeypatch, stub)
    with get_session() as s:
        rule = _rule()
        s.add(rule)
        s.commit()
        rid = rule.id
    res = asyncio.run(engine.run_comment_rule(rid))
    assert res["ok"], res
    assert res["created"] == 1, res
    with get_session() as s:
        tasks = s.exec(select(CommentTask)).all()
    assert len(tasks) == 1
    task = tasks[0]
    assert task.platform == "kuaishou"
    assert task.target_comment_id == "c1"
    assert task.target_nick == "芙宁娜"
    assert task.target_text == "姐姐"
    assert task.content == "感谢芙宁娜支持"
    assert task.content_source == "template"
    assert task.status == "pending"
    assert task.account_id == 17 and task.rule_id == rid


def test_run_comment_rule_dedupes_same_target(monkeypatch):
    engine = _make_engine()
    _seed()
    videos = [{"photo": {"id": "p1", "caption": "作品一",
                         "timestamp": int(time.time()) * 1000,
                         "photoUrl": "https://example.com/p1.mp4"}}]
    comments = {"p1": [{"comment_id": "c1", "content": "姐姐",
                       "author_name": "芙宁娜", "create_time": 1700000000}]}
    stub = _StubFetch(videos, comments)
    _patch_rule_run(engine, monkeypatch, stub)
    with get_session() as s:
        rule = _rule()
        s.add(rule)
        s.commit()
        rid = rule.id
    res1 = asyncio.run(engine.run_comment_rule(rid))
    assert res1["created"] == 1
    res2 = asyncio.run(engine.run_comment_rule(rid))
    assert res2["created"] == 0, res2
    assert res2["skipped"]["dup"] >= 1
    with get_session() as s:
        assert len(s.exec(select(CommentTask)).all()) == 1


def test_run_comment_rule_canceled_target_can_regenerate(monkeypatch):
    """用户取消的任务不挡住重新发现:同一条评论可再生成(修复 dup 卡死)。"""
    engine = _make_engine()
    _seed()
    videos = [{"photo": {"id": "p1", "caption": "作品一",
                         "timestamp": int(time.time()) * 1000,
                         "photoUrl": "https://example.com/p1.mp4"}}]
    comments = {"p1": [{"comment_id": "c1", "content": "姐姐",
                       "author_name": "芙宁娜", "create_time": 1700000000}]}
    stub = _StubFetch(videos, comments)
    _patch_rule_run(engine, monkeypatch, stub)
    with get_session() as s:
        rule = _rule()
        s.add(rule)
        s.commit()
        rid = rule.id
    res1 = asyncio.run(engine.run_comment_rule(rid))
    assert res1["created"] == 1
    with get_session() as s:
        task = s.exec(select(CommentTask)).all()[0]
        task.status = "canceled"
        s.add(task)
        s.commit()
    res2 = asyncio.run(engine.run_comment_rule(rid))
    assert res2["created"] == 1, f"canceled 后应能重新生成: {res2}"
    with get_session() as s:
        assert len(s.exec(select(CommentTask)).all()) == 2


# ─────────────────── 5. 任务执行参数传递 ───────────────────


def test_execute_comment_task_passes_reply_params(monkeypatch):
    engine = _make_engine()
    _seed()
    with get_session() as s:
        t = CommentTask(platform="kuaishou", account_id=17, aweme_id="p1",
                         target_comment_id="c1", target_nick="宋芽芽^-^",
                         target_text="是不是真的", content="谢谢支持",
                         status="pending", method="")
        s.add(t)
        s.commit()
        tid = t.id
    calls = {}

    async def fake_post(mgr, identity, photo_id, content, **kw):
        calls.update(photo_id=photo_id, content=content, **kw)
        if kw.get("on_submit"):
            kw["on_submit"]()
            calls["on_submit_fired"] = True
        return True, ""

    import app.engine.comment_task_runner as ctr
    monkeypatch.setattr(ctr, "post_ks_comment", fake_post)
    monkeypatch.setattr(engine, "_comment_gate_error", lambda aid: "")
    monkeypatch.setattr(engine, "_native_write_environment_error",
                        lambda acc, **kw: "")
    monkeypatch.setattr(engine.risk, "preflight",
                        lambda *a, **kw: RiskDecision(True))
    res = asyncio.run(engine.execute_comment_task(tid))
    assert res["ok"], res
    assert calls["photo_id"] == "p1"
    assert calls["reply_to_text"] == "是不是真的"
    assert calls["reply_to_nick"] == "宋芽芽^-^"
    assert callable(calls["on_submit"])
    with get_session() as s:
        task = s.get(CommentTask, tid)
    assert task.status == "done"
    assert task.method == "browser"
    # on_submit 回调确实触发过;成功路径收尾会清空 error
    assert calls.get("on_submit_fired") is True
    assert task.error == "", "成功任务应清空 error"
