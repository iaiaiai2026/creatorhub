"""弹幕任务(DanmakuTask)草稿生成、审阅与发送接口。

与 api/danmaku.py(采集侧:DanmakuWatch/DanmakuRecord)分工:
这里管「自己要发的弹幕」——手动批生成/审阅/发送,以及 danmaku.html
页面依赖的 /api/bilibili/video 解析与 /api/danmaku/send 单发。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlmodel import select

from app import runtime as app_runtime
from app.ai_copywriting import resolve_runtime_ai
from app.browser.douyin_danmaku import plan_timeline, post_danmaku_browser
from app.db import get_session
from app.engine import compose
from app.models import AccountWork, ContentRecord, DanmakuTask, DouyinAccount
from app.platforms.bilibili import BilibiliClient

router = APIRouter()


class DanmakuSendIn(BaseModel):
    account_id: int
    aweme_id: str
    texts: list[str] = []
    gap_min_seconds: float = 20.0
    gap_max_seconds: float = 60.0
    spread_over_duration: bool = True   # 按视频时长均匀铺开
    auto_review: bool = False           # 按规则直接发,不建草稿


class DanmakuDraftIn(BaseModel):
    account_id: int
    aweme_id: str
    count: int = 10
    use_ai: bool = True
    topic: str = ""                     # 给 AI 的侧重提示(可选)
    spread_over_duration: bool = True
    platform: str = "douyin"            # douyin | bilibili


class DanmakuTaskPatchIn(BaseModel):
    text: str | None = None
    video_time_ms: int | None = None
    status: str | None = None


class DanmakuBatchRunIn(BaseModel):
    account_id: int
    batch_id: str = ""
    task_ids: list[int] = []
    gap_min_seconds: float = 20.0
    gap_max_seconds: float = 60.0
    kind: str = "danmaku"              # 仅 B 站生效: danmaku | comment


class DanmakuBatchDeleteIn(BaseModel):
    account_id: int
    batch_id: str = ""                 # 空 = 该账号全部草稿
    aweme_id: str = ""                 # 可选:batch_id 为空时再按作品缩小


class BiliVideoIn(BaseModel):
    bvid: str = ""
    aid: int = 0


def _danmaku_task_dict(row) -> dict:
    return {
        "id": row.id, "batch_id": row.batch_id,
        "account_id": row.account_id, "platform": row.platform,
        "aweme_id": row.aweme_id, "work_desc": row.work_desc,
        "text": row.text, "video_time_ms": row.video_time_ms,
        "scheduled_at": (row.scheduled_at.isoformat() + "Z") if row.scheduled_at else None,
        "source": row.source, "status": row.status,
        "danmaku_id": row.danmaku_id, "error": row.error,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "done_at": row.done_at.isoformat() if row.done_at else None,
    }


@router.post("/api/danmaku/tasks/generate")
async def generate_danmaku_tasks(body: DanmakuDraftIn):
    """生成一批弹幕草稿(可交给 AI 写),按视频时长均匀分配时间点。

    只落草稿,不发送。用户可在列表里审阅/修改/删除后再统一发送。
    """
    plat = body.platform if body.platform in ("douyin", "bilibili") else "douyin"
    browser = app_runtime.browser
    if plat == "douyin" and browser is None:
        raise HTTPException(503, "浏览器未就绪")
    if body.count < 1 or body.count > 50:
        raise HTTPException(422, "数量需在 1-50 之间")
    aweme_id = str(body.aweme_id or "").strip()
    if not aweme_id:
        raise HTTPException(422, "缺少作品 ID")
    with get_session() as s:
        acc = s.get(DouyinAccount, body.account_id)
        if not acc:
            raise HTTPException(404, "账号不存在")
        if acc.platform != plat:
            raise HTTPException(400, f"该账号不是 {plat} 账号")
        works = s.exec(select(AccountWork).where(
            AccountWork.account_id == body.account_id,
            AccountWork.item_id == aweme_id)).all()
        work_desc = works[0].desc if works else ""

    duration = 0
    if plat == "bilibili":
        # B 站时长走公开接口,不用开浏览器
        client = BilibiliClient("", app_runtime.cfg.engine.user_agent, timeout=20)
        async with client.session_scope():
            v, _verr = await client.fetch_video_detail(aweme_id)
        duration = int(float((v or {}).get("duration") or 0))
        if not work_desc:
            work_desc = ((v or {}).get("title") or "") or ""
    else:
        with get_session() as s:
            rec = s.exec(select(ContentRecord).where(
                ContentRecord.aweme_id == aweme_id)).all()
            duration = int(rec[0].duration or 0) if rec else 0

    # 时长未知时先尝试从播放页取,失败则按 60 秒估算
    if duration <= 0 and plat == "douyin":
        try:
            with get_session() as s:
                acc = s.get(DouyinAccount, body.account_id)
                identity = browser.identity_for(acc) if acc else None
            page = await browser.new_page(identity, block_media=True)
            try:
                await page.goto(f"https://www.douyin.com/video/{aweme_id}",
                                wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_timeout(2500)
                d = await page.evaluate(
                    "()=>{const v=document.querySelector('video');return v?Math.round(v.duration):0}")
                duration = int(d or 0)
            finally:
                await page.close()
        except Exception:
            duration = 0
    duration = duration or 60

    ai = resolve_runtime_ai(require_enabled=True) if body.use_ai else None
    texts: list[str] = []
    sources: list[str] = []
    ai_errors: list[str] = []
    for i in range(body.count):
        text = ""
        if ai:
            try:
                # focus 是"写作侧重",必须与关键词区分开,否则模型会把它
                # 当成搜索词而不是写作要求。
                ctx = {"source_text": work_desc, "platform": plat,
                       "mode": "auto_comment",
                       "focus": body.topic or ""}
                text = await compose.generate(ctx, ai)
            except Exception as exc:
                ai_errors.append(f"{type(exc).__name__}: {exc}")
                text = ""
        if not text:
            text = compose.fallback_danmaku(i)
            sources.append("template")
        else:
            sources.append("ai")
        texts.append(text.strip()[:50])
    times = plan_timeline(duration, len(texts)) if body.spread_over_duration else [0] * len(texts)

    batch_id = uuid.uuid4().hex
    now = datetime.utcnow()
    with get_session() as s:
        created = []
        for text, t_ms, src in zip(texts, times, sources):
            row = DanmakuTask(
                platform=plat, batch_id=batch_id, account_id=body.account_id,
                aweme_id=aweme_id, work_desc=work_desc, text=text,
                video_time_ms=t_ms, source=src, status="draft",
            )
            s.add(row)
            s.commit()
            s.refresh(row)
            created.append(_danmaku_task_dict(row))
    ai_used = sources.count("ai")
    resp = {"ok": True, "batch_id": batch_id, "duration": duration,
            "count": len(created), "ai_count": ai_used,
            "template_count": len(created) - ai_used,
            "tasks": created}
    if ai_errors and ai_used == 0:
        # 全部走了兜底:把原因告诉用户,别让人以为 AI 生成了这些内容。
        resp["warning"] = "AI 生成失败，已用模板兜底：" + ai_errors[0][:160]
    return resp


@router.get("/api/danmaku/tasks")
async def list_danmaku_tasks(account_id: Optional[int] = None,
                             batch_id: str = "", status: str = "",
                             aweme_id: str = "", limit: int = 200):
    with get_session() as s:
        q = select(DanmakuTask)
        if account_id is not None:
            q = q.where(DanmakuTask.account_id == account_id)
        if batch_id:
            q = q.where(DanmakuTask.batch_id == batch_id)
        if status:
            q = q.where(DanmakuTask.status == status)
        if aweme_id:
            q = q.where(DanmakuTask.aweme_id == aweme_id)
        rows = s.exec(q.order_by(DanmakuTask.id.desc()).limit(limit)).all()
        return [_danmaku_task_dict(r) for r in rows]


@router.patch("/api/danmaku/tasks/{tid}")
async def patch_danmaku_task(tid: int, body: DanmakuTaskPatchIn):
    with get_session() as s:
        row = s.get(DanmakuTask, tid)
        if not row:
            raise HTTPException(404, "任务不存在")
        if body.text is not None:
            row.text = body.text.strip()[:50]
        if body.video_time_ms is not None:
            row.video_time_ms = max(0, int(body.video_time_ms))
        if body.status is not None and body.status in {
                "draft", "pending", "canceled"}:
            row.status = body.status
        s.add(row); s.commit(); s.refresh(row)
        return _danmaku_task_dict(row)


@router.delete("/api/danmaku/tasks/batch")
async def delete_danmaku_batch(body: DanmakuBatchDeleteIn):
    """按批删除草稿(旧页 danmaku.html「清空草稿」按钮的一体化替代)。

    语义与旧页 clearDrafts 一致:**只删 draft 态**的条目——
    已发送(done)的留在历史里;pending/failed 还可重发,不该被「清空」
    顺手删掉。指定 batch_id 时只删该批;batch_id 为空时删该账号全部
    草稿(可再用 aweme_id 缩小到单个作品)。
    注意:本路由必须注册在 /api/danmaku/tasks/{tid} 之前,
    否则 "batch" 会进 int 路径参数校验直接 422。
    """
    q = select(DanmakuTask).where(
        DanmakuTask.account_id == body.account_id,
        DanmakuTask.status == "draft")
    if body.batch_id:
        q = q.where(DanmakuTask.batch_id == body.batch_id)
    elif body.aweme_id:
        q = q.where(DanmakuTask.aweme_id == body.aweme_id)
    with get_session() as s:
        rows = s.exec(q).all()
        for row in rows:
            s.delete(row)
        s.commit()
    return {"ok": True, "deleted": len(rows)}


@router.delete("/api/danmaku/tasks/{tid}")
async def delete_danmaku_task(tid: int):
    with get_session() as s:
        row = s.get(DanmakuTask, tid)
        if row:
            s.delete(row); s.commit()
    return {"ok": True}


def _mark_abandoned(entries, reason: str) -> None:
    """把一批里还没落终态的条目标成 failed,避免永久停在 pending。"""
    try:
        with get_session() as s:
            for tid, _text, _ms in entries:
                row = s.get(DanmakuTask, tid)
                if row and row.status in ("pending", "draft"):
                    row.status = "failed"
                    row.error = reason
                    s.add(row)
            s.commit()
    except Exception:
        pass


@router.post("/api/danmaku/tasks/run")
async def run_danmaku_tasks(body: DanmakuBatchRunIn):
    """发送一批已生成的弹幕草稿。按每条记录的视频时间点定位发送。

    抖音走浏览器播放页;B 站走 HTTP 接口。两者的草稿、状态、历史完全同一套。
    """
    browser = app_runtime.browser
    engine = app_runtime.engine
    with get_session() as s:
        acc = s.get(DouyinAccount, body.account_id)
        if not acc:
            raise HTTPException(404, "账号不存在")
        if acc.platform not in ("douyin", "bilibili"):
            raise HTTPException(400, "弹幕目前仅支持抖音和 B 站")
        if acc.status == "invalid":
            raise HTTPException(400, "账号登录态已失效,请重新登录")
        plat = acc.platform
        if plat == "douyin" and browser is None:
            raise HTTPException(503, "浏览器未就绪")
        # failed 也要能重发:用户重试失败的条目是常见操作。
        q = select(DanmakuTask).where(
            DanmakuTask.account_id == body.account_id,
            DanmakuTask.status.in_(["draft", "pending", "failed"]))
        if body.task_ids:
            q = q.where(DanmakuTask.id.in_(body.task_ids))
        elif body.batch_id:
            q = q.where(DanmakuTask.batch_id == body.batch_id)
        else:
            raise HTTPException(422, "请指定 batch_id 或 task_ids")
        rows = sorted(s.exec(q).all(), key=lambda r: r.video_time_ms)
        if not rows:
            raise HTTPException(400, "没有可发送的弹幕")
        aweme_id = rows[0].aweme_id
        if any(r.aweme_id != aweme_id for r in rows):
            raise HTTPException(422, "同一批弹幕必须属于同一个作品")
        # identity 必须在 session 内建好:acc 离开 session 后属性会失效
        identity = browser.identity_for(acc) if plat == "douyin" else None
        bili_state = (acc.storage_state or "") if plat == "bilibili" else ""
        # 重发前清掉上一轮的失败痕迹,否则界面会一直显示旧的报错
        for r in rows:
            if r.status == "failed":
                r.status = "pending"
                r.error = ""
                r.danmaku_id = ""
                s.add(r)
        s.commit()
        id_text_time = [(r.id, r.text, int(r.video_time_ms or 0)) for r in rows]

    gap_min = max(5.0, float(body.gap_min_seconds or 20.0))
    gap_max = max(gap_min, float(body.gap_max_seconds or gap_min))

    async def on_result(item):
        with get_session() as s:
            row = s.get(DanmakuTask, item.get("_id"))
            if not row:
                return
            row.status = "done" if item.get("ok") else "failed"
            row.danmaku_id = item.get("danmaku_id") or ""
            row.error = item.get("error") or ""
            if item.get("ok"):
                row.done_at = datetime.utcnow()
            s.add(row); s.commit()

    texts = [t for _i, t, _m in id_text_time]

    async def relay(item):
        # 把 task id 带给落库回调(patchright 回调签名只给 item)
        item["_id"] = next((i for i, t, _m in id_text_time if t == item["text"]), None)
        await on_result(item)

    if plat == "bilibili":
        # kind=comment 时逐条发评论(BilibiliClient.post_comment),
        # 其余一律走弹幕;旧页 biliKind 下拉一直没接上,这里补通路。
        return await engine.run_bilibili_danmaku_tasks(
            bili_state, aweme_id, id_text_time,
            gap_min, gap_max, on_result,
            kind="comment" if body.kind == "comment" else "danmaku")

    try:
        results = await post_danmaku_browser(
            browser, identity, aweme_id, texts,
            headed=True, gap_range=(gap_min, gap_max), on_result=relay)
    except Exception as exc:
        # 中途异常不能让剩下的停在 pending:那会让它们永远卡住、又不在
        # 「可重发」范围内。统一回落成 failed,用户可以再点重发。
        _mark_abandoned(id_text_time, f"发送中断: {exc!r}"[:200])
        raise
    for r in results:
        r.pop("_id", None)
    ok_count = sum(1 for r in results if r.get("ok"))
    return {"ok": ok_count > 0, "sent": ok_count,
            "total": len(results), "results": results}


@router.post("/api/danmaku/send")
async def send_danmaku(body: DanmakuSendIn):
    """在抖音播放页发送一条或多条弹幕(复用同一页面)。

    弹幕只有页面路径可用:直连 API 需要真实浏览器生成的 DTrait 签名。
    按视频时长均匀分配时间点;平台明确拒绝时立即中止。
    """
    browser = app_runtime.browser
    if browser is None:
        raise HTTPException(503, "浏览器未就绪")
    texts = [t.strip() for t in (body.texts or []) if t and t.strip()]
    if not texts:
        raise HTTPException(422, "至少填写一条弹幕内容")
    if len(texts) > 50:
        raise HTTPException(422, "单次最多发送 50 条弹幕")
    aweme_id = str(body.aweme_id or "").strip()
    if not aweme_id:
        raise HTTPException(422, "缺少作品 ID")
    gap_min = max(5.0, float(body.gap_min_seconds or 20.0))
    gap_max = max(gap_min, float(body.gap_max_seconds or gap_min))
    with get_session() as s:
        acc = s.get(DouyinAccount, body.account_id)
        if not acc:
            raise HTTPException(404, "账号不存在")
        if acc.platform != "douyin":
            raise HTTPException(400, "弹幕发送目前仅支持抖音")
        if acc.status == "invalid":
            raise HTTPException(400, "账号登录态已失效,请重新登录")
        identity = browser.identity_for(acc)
    results = await post_danmaku_browser(
        browser, identity, aweme_id, texts,
        headed=True, gap_range=(gap_min, gap_max))
    ok_count = sum(1 for r in results if r.get("ok"))
    return {"ok": ok_count > 0, "sent": ok_count,
            "total": len(results), "results": results}


@router.post("/api/bilibili/video")
async def bilibili_video(body: BiliVideoIn):
    """解析 B 站视频:BV 号/AV 号 -> aid、cid、标题、UP 主、统计数据。"""
    work_id = body.bvid.strip() or (str(body.aid) if body.aid else "")
    if not work_id:
        raise HTTPException(422, "请提供 bvid 或 aid")
    client = BilibiliClient("", app_runtime.cfg.engine.user_agent,
                            timeout=app_runtime.cfg.engine.request_timeout_seconds)
    async with client.session_scope():
        v, err = await client.fetch_video_detail(work_id)
    if not v:
        raise HTTPException(400, f"解析失败: {client.last_error or err or '视频不存在'}")
    stat = v.get("stat") or {}
    return {
        "ok": True, "bvid": v.get("bvid"), "aid": v.get("aid"), "cid": v.get("cid"),
        "title": v.get("title"), "desc": v.get("desc"), "duration": v.get("duration"),
        "cover": v.get("pic"), "owner": (v.get("owner") or {}).get("name"),
        "owner_mid": (v.get("owner") or {}).get("mid"),
        "stat": {"view": stat.get("view"), "danmaku": stat.get("danmaku"),
                 "reply": stat.get("reply"), "like": stat.get("like"),
                 "coin": stat.get("coin"), "favorite": stat.get("favorite"),
                 "share": stat.get("share")},
    }