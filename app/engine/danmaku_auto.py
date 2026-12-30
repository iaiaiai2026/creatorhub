"""自动补弹幕(每日)与 B 站批发送引擎。

抖音/B站共用同一套 DanmakuTask:草稿落库、按视频时间轴铺开发送、
发送结果即时回写状态。抖音走播放页有头浏览器, B 站走 HTTP 接口。
"""
from __future__ import annotations

import asyncio
import random
import time
import uuid
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlmodel import select

from app.ai_copywriting import resolve_runtime_ai
from app.browser.douyin_danmaku import plan_timeline, post_danmaku_browser
from app.db import get_session
from app.engine import compose
from app.engine.monitor_helpers import log
from app.models import (
    AccountWork,
    ContentRecord,
    DanmakuRecord,
    DanmakuTask,
    DouyinAccount,
)
from app.platforms.bilibili import BilibiliClient
from app.risk import OperationKind


class DanmakuAutoMixin:
    # ── 自动补弹幕(每日):抖音/B站当日发布的作品,弹幕太少就 AI 生成一批补发 ──
    async def _auto_danmaku_topup(self):
        """维护循环入口。每账号按 auto_danmaku_interval_seconds 节流。

        只看「今天(UTC+8)发布、还没补过(AccountWork.auto_danmaku_at 为空)」
        且现有弹幕数低于 auto_danmaku_min_count 的作品:随机生成
        auto_danmaku_batch_min~max 条 AI 弹幕(失败用模板兜底),按视频
        时间轴铺开发送。抖音走播放页浏览器, B 站走 HTTP 接口。
        同一作品只补一次;整批全部发送失败时不打标记,下一轮自动重试。
        """
        eng = self.cfg.engine
        if not getattr(eng, "auto_danmaku_enabled", True):
            return
        now = time.time()
        interval = float(getattr(eng, "auto_danmaku_interval_seconds", 1800) or 1800)
        with get_session() as s:
            due = []
            for a in s.exec(select(DouyinAccount).where(
                    DouyinAccount.platform.in_(["douyin", "bilibili"]))).all():
                if a.status == "invalid":
                    continue
                if not (a.storage_state or a.creator_storage_state):
                    continue
                if now - self._auto_danmaku_last.get(a.id or 0, 0.0) < interval:
                    continue
                due.append((a.id, a.platform))
        for aid, platform in due:
            self._auto_danmaku_last[aid or 0] = time.time()
            if (aid or 0) in self._auto_danmaku_running:
                continue    # 上一批还在发(抖音一批要半小时),不重叠

            async def _run(_aid=aid or 0, _plat=platform):
                try:
                    await self._auto_danmaku_account(_aid, _plat)
                except Exception as e:
                    log.warning("自动补弹幕:账号 %s(%s) 异常 %s", _aid, _plat, e)
                finally:
                    self._auto_danmaku_running.discard(_aid)

            self._auto_danmaku_running.add(aid or 0)
            # 后台执行:一批弹幕要发 20-50 分钟,不能挡住维护循环里的
            # 发布/评论/采集等其他任务。
            asyncio.get_running_loop().create_task(_run())

    async def _auto_danmaku_account(self, account_id: int, platform: str):
        """扫描单账号今天未补过的作品,逐条补弹幕。"""
        pause_error = self._write_pause_error(account_id)
        if pause_error:
            print(f"[auto-danmaku] 账号 {account_id}({platform}) 跳过 — "
                  f"{pause_error}", flush=True)
            return
        # 今天(UTC+8)零点 -> unix 秒
        local_midnight = (datetime.utcnow() + timedelta(hours=8)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        day_start_ts = int((local_midnight - timedelta(hours=8)).timestamp())
        with get_session() as s:
            works = s.exec(select(AccountWork).where(
                AccountWork.account_id == account_id,
                AccountWork.platform == platform,
                AccountWork.create_time >= day_start_ts,
                AccountWork.auto_danmaku_at == None,  # noqa: E711
            ).order_by(AccountWork.create_time.asc())).all()
            targets = [(w.id, w.item_id, w.desc or "") for w in works if w.item_id]
        if not targets:
            return
        for work_pk, item_id, desc in targets:
            try:
                sent = await self._auto_danmaku_work(
                    account_id, platform, work_pk, item_id, desc)
            except Exception as e:
                log.warning("自动补弹幕:账号 %s 作品 %s 失败 %s",
                            account_id, item_id, e)
                sent = 0
            if sent:
                print(f"[auto-danmaku] 账号 {account_id}({platform}) "
                      f"「{(desc or item_id)[:20]}」补发 {sent} 条弹幕", flush=True)

    async def _auto_danmaku_work(self, account_id: int, platform: str,
                                 work_pk: int, item_id: str, desc: str) -> int:
        """给一条作品补弹幕:计数 -> 低于阈值 -> AI 生成 -> 铺时间轴 -> 发送。

        返回成功发送条数。发送计入 SOCIAL 写操作配额(受活跃时段/写暂停约束)。
        """
        eng = self.cfg.engine
        decision = self.risk.preflight(account_id, OperationKind.SOCIAL)
        if not decision.allowed:
            print(f"[auto-danmaku] 账号 {account_id}({platform}) 作品 {item_id} "
                  f"跳过 — {decision.reason}", flush=True)
            return 0
        duration = 0
        bili_state = ""
        if platform == "bilibili":
            with get_session() as s:
                acc = s.get(DouyinAccount, account_id)
                bili_state = (acc.storage_state or "") if acc else ""
                ua = (acc.ua or eng.user_agent) if acc else eng.user_agent
            client = BilibiliClient(bili_state, ua,
                                    timeout=eng.request_timeout_seconds)
            async with client.session_scope():
                v, verr = await client.fetch_video_detail(item_id)
            if not v:
                log.warning("自动补弹幕:B 站作品查不到 %s(%s)", item_id, verr)
                return 0
            # 弹幕总数以 view 的 stat 为准(比 DB 计数全);aid/cid/时长顺手取到
            count = int((v.get("stat") or {}).get("danmaku") or 0)
            duration = int(float(v.get("duration") or 0))
            if not desc:
                desc = (v.get("title") or "").strip()
        else:
            # 抖音:复用现有抓取链路(API/浏览器/混合自动降级),再按入库记录计数
            res = await self.sync_work_danmaku(account_id, platform, item_id)
            if res.get("skipped") or not res.get("ok"):
                return 0   # 风控挡住或抓取失败:计数不可靠,等下一轮
            with get_session() as s:
                count = int(s.exec(select(func.count())
                                   .select_from(DanmakuRecord)
                                   .where(DanmakuRecord.watch_id == 0,
                                          DanmakuRecord.aweme_id == item_id)).one())
                rec = s.exec(select(ContentRecord).where(
                    ContentRecord.aweme_id == item_id)).first()
            duration = int(rec.duration or 0) if rec else 0
        if count >= int(getattr(eng, "auto_danmaku_min_count", 5)):
            return 0
        lo = max(1, int(getattr(eng, "auto_danmaku_batch_min", 40)))
        hi = max(lo, int(getattr(eng, "auto_danmaku_batch_max", 50)))
        n = random.randint(lo, hi)
        ai = resolve_runtime_ai(require_enabled=True)
        texts: list[str] = []
        sources: list[str] = []
        for i in range(n):
            text = ""
            if ai:
                try:
                    text = await compose.generate(
                        {"source_text": desc, "platform": platform,
                         "mode": "auto_comment", "focus": ""}, ai)
                except Exception as exc:
                    log.warning("自动补弹幕 AI 生成失败 %s/%s: %s", item_id, i, exc)
                    text = ""
            if text:
                sources.append("ai")
            else:
                text = compose.fallback_danmaku(i)
                sources.append("template")
            texts.append(text.strip()[:50])
        duration = duration or 60
        times = plan_timeline(duration, len(texts))
        batch_id = uuid.uuid4().hex
        now = datetime.utcnow()
        identity = None
        with get_session() as s:
            rows = []
            for text, t_ms, src in zip(texts, times, sources):
                row = DanmakuTask(
                    platform=platform, batch_id=batch_id, account_id=account_id,
                    aweme_id=item_id, work_desc=desc, text=text,
                    video_time_ms=int(t_ms), source=src, status="pending",
                    created_at=now)
                s.add(row); s.commit(); s.refresh(row)
                rows.append((row.id, row.text, int(row.video_time_ms)))
            acc = s.get(DouyinAccount, account_id)
            if platform == "douyin" and acc:
                identity = self.browser.identity_for(acc)

        # on_result:每发完一条即时落库。按文本匹配、按序消费,兼容重复文案。
        used: set[int] = set()

        async def on_result(item):
            with get_session() as s:
                for tid, t, _ms in rows:
                    if tid in used or t != item.get("text"):
                        continue
                    used.add(tid)
                    row = s.get(DanmakuTask, tid)
                    if not row:
                        break
                    row.status = "done" if item.get("ok") else "failed"
                    row.danmaku_id = item.get("danmaku_id") or ""
                    row.error = (item.get("error") or "")[:200]
                    if item.get("ok"):
                        row.done_at = datetime.utcnow()
                    s.add(row); s.commit()
                    break

        try:
            if platform == "bilibili":
                await self.run_bilibili_danmaku_tasks(
                    bili_state, item_id, rows, 20.0, 60.0, on_result)
            else:
                await post_danmaku_browser(
                    self.browser, identity, item_id, texts,
                    headed=True, gap_range=(20.0, 60.0), on_result=on_result)
        except Exception as exc:
            log.warning("自动补弹幕发送中断 %s/%s: %s", platform, item_id, exc)
        # 没收到回调的(中断/频控止损)统一标 failed,UI 里可重发
        done_ids: set[int] = set()
        with get_session() as s:
            for tid, _t, _ms in rows:
                row = s.get(DanmakuTask, tid)
                if not row:
                    continue
                if row.status == "done":
                    done_ids.add(tid)
                elif row.status in ("pending", "doing"):
                    row.status = "failed"
                    row.error = row.error or "发送中断或未达到发送时点"
                    s.add(row)
            s.commit()
        if done_ids:
            # 至少发出去一条才打标记;全部失败则不打,下一轮自动重试
            with get_session() as s:
                w = s.get(AccountWork, work_pk)
                if w:
                    w.auto_danmaku_at = datetime.utcnow()
                    s.add(w); s.commit()
            self.risk.record_success(account_id, OperationKind.SOCIAL)
        return len(done_ids)

    async def run_bilibili_danmaku_tasks(self, storage_state, bvid: str,
                                         id_text_time, gap_min: float,
                                         gap_max: float, on_result,
                                         kind: str = "danmaku") -> dict:
        """B 站批发送:逐条走 HTTP 接口,状态与抖音共用同一套 DanmakuTask 字段。

        每日自动补弹幕与手动发送接口共用这一份。
        kind="comment" 时改发评论(post_comment,弹幕时间点无意义,忽略),
        danmaku_id 字段回填 rpid;默认 "danmaku" 行为不变。
        """
        client = BilibiliClient(
            storage_state, self.cfg.engine.user_agent,
            timeout=self.cfg.engine.request_timeout_seconds)

        results = []
        async with client.session_scope():
            v, verr = await client.fetch_video_detail(bvid)
            if not v:
                err = client.last_error or verr or "视频不存在"
                for tid, t, _m in id_text_time:
                    item = {"_id": tid, "ok": False, "error": err, "text": t}
                    await on_result(item)
                    results.append(item)
                for r in results:
                    r.pop("_id", None)
                return {"ok": False, "sent": 0,
                        "total": len(results), "results": results}
            aid, cid = int(v.get("aid") or 0), int(v.get("cid") or 0)
            dur_ms = int(float(v.get("duration") or 0) * 1000)
            for idx, (tid, text, t_ms) in enumerate(id_text_time):
                if kind == "comment":
                    ok, err, cdata = await client.post_comment(bvid, text)
                    dmid = str((cdata or {}).get("rpid") or "")
                else:
                    progress = max(0, int(t_ms or 0))
                    if dur_ms > 0:
                        progress = min(progress, int(dur_ms * 0.95))
                    ok, dmid, err = await client.post_danmaku(
                        aid, cid, text, progress_ms=progress, mode=1)
                item = {"_id": tid, "ok": ok, "danmaku_id": dmid,
                        "error": err, "text": text}
                await on_result(item)
                results.append(item)
                if not ok and ("登录" in err or "csrf" in err):
                    # 登录态坏了,剩下的直接标失败,别继续撞
                    for tid2, t2, _m2 in id_text_time[idx + 1:]:
                        item2 = {"_id": tid2, "ok": False,
                                 "error": "登录态失效,已跳过", "text": t2}
                        await on_result(item2)
                        results.append(item2)
                    break
                if idx < len(id_text_time) - 1:
                    await asyncio.sleep(random.uniform(gap_min, gap_max))
        for r in results:
            r.pop("_id", None)
        ok_count = sum(1 for r in results if r.get("ok"))
        return {"ok": ok_count > 0, "sent": ok_count,
                "total": len(results), "results": results}