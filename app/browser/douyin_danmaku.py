"""抖音弹幕发送(网页播放页面板)。

网页端播放页的弹幕输入框藏在「弹幕设置」面板里:
  [data-e2e="danmaku-container"]  32x32 小按钮,点开才出现面板
  input[placeholder="发一条弹幕吧"] 输入框
  文字「发送」                     提交按钮

直连 API(/aweme/v1/web/danmaku/post_v2/) 不可用:抖音要求真实浏览器
生成的 DTrait 签名,脚本伪造只会拿到 HTTP 200 + 空 body。因此只能走页面。

批量场景的核心是**复用同一个页面**:每条都重新打开播放页会慢一个数量级,
也更容易被判定为异常。send_many() 因此接收同一 aweme_id 的多条文案。
"""
from __future__ import annotations

import asyncio
import random
import re
from typing import Iterable, Sequence, Tuple

from .identity import Identity
from .manager import BrowserManager

# 权威成功判据:拦截发表接口,看 status_code 是否为 0
_POST_API = "danmaku/post"

_PANEL_TRIGGER = '[data-e2e="danmaku-container"]'
_INPUT_SELECTORS = [
    'input[placeholder="发一条弹幕吧"]',
    'input[placeholder*="弹幕"]',
]
_SUBMIT_TEXTS = ["发送", "发布"]

# 抖音对弹幕正文有限制(过长会被页面截断或直接拒绝)
_MAX_LEN = 50


def plan_timeline(duration_seconds: float, count: int,
                  *, tail_ratio: float = 0.06) -> list[int]:
    """把 count 条弹幕均匀铺满整条视频,返回每条对应的 video_time_ms。

    均匀而非等分首条:把整段切成 count 份,取每份中点。这样第一条不会卡在 0 秒,
    末条也不会贴在结尾(那里弹幕往往已经没人看)。结尾留 tail_ratio 的余量。
    """
    if count <= 0:
        return []
    dur_ms = max(0, int(float(duration_seconds or 0) * 1000))
    if dur_ms <= 0:
        # 时长未知:退化成按 15 秒间隔排,避免全部堆在 0
        return [i * 15000 for i in range(count)]
    usable = max(1, int(dur_ms * (1.0 - max(0.0, min(tail_ratio, 0.5)))))
    step = usable / count
    return [int(step * (i + 0.5)) for i in range(count)]


def _clean(text: str) -> str:
    text = (text or "").strip()
    text = re.sub(r"\s+", " ", text)
    return text[:_MAX_LEN]


async def _dismiss_blockers(page) -> None:
    """关掉会抢焦点的遮挡层。

    抖音播放页可能弹出「要打开 xdg-open 吗?」这类外部协议对话框,
    它会盖住页面并使后续 click 全部落空。这里在每次操作前主动清理。
    """
    # Chrome 的「要打开 xdg-open 吗」是浏览器级模态框,页面 DOM 里看不见,
    # 但它会抢走焦点。Esc 通常可以直接关掉;关不掉时后续 click 自带超时,
    # 不会静默成功。
    for sel in ('button:has-text("取消")', 'button:has-text("关闭")',
                '[aria-label="关闭"]'):
        try:
            btn = page.locator(sel).first
            if await btn.count() and await btn.is_visible():
                await btn.click(timeout=1500)
                await page.wait_for_timeout(200)
        except Exception:
            continue
    try:
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(150)
    except Exception:
        pass


_BLOCKER_MARK = "creatorhub_no_external_protocol"


async def install_blocker_guard(page) -> None:
    """在页面里注入拦截:抖音一旦尝试打开外部协议(xdg-open),直接拦掉。

    那个「要打开 xdg-open 吗?」是浏览器级对话框,DOM 抓不到、Esc 也不一定管用,
    所以从源头拦:重写 window.open / location 赋值,并对 a[href^=xxx://] 失效。
    这是幂等的,重复注入无副作用。
    """
    script = r"""
    (() => {
      if (window.__creatorhub_blocker__) return;
      window.__creatorhub_blocker__ = true;
      const isExternal = (u) => {
        try {
          const s = new URL(u, location.href).protocol;
          return !['http:', 'https:', 'about:', 'blob:', 'data:', 'chrome:'].includes(s);
        } catch (e) { return false; }
      };
      const origOpen = window.open;
      window.open = function(u, ...rest) {
        if (u && isExternal(u)) return null;
        return origOpen.apply(this, [u, ...rest]);
      };
      // 捕获阶段拦掉外部协议的点击
      document.addEventListener('click', (ev) => {
        const a = ev.target && ev.target.closest ? ev.target.closest('a[href]') : null;
        if (a && isExternal(a.href)) { ev.preventDefault(); ev.stopPropagation(); }
      }, true);
    })();
    """
    try:
        await page.add_init_script(script)
        await page.evaluate(script)
    except Exception:
        pass


async def _open_panel(page) -> bool:
    """点开弹幕设置面板;已打开则直接返回。"""
    try:
        if await page.locator(_INPUT_SELECTORS[0]).first.count():
            return True
    except Exception:
        pass
    try:
        await page.locator(_PANEL_TRIGGER).first.click(timeout=8000)
        await page.wait_for_timeout(900)
        return True
    except Exception:
        return False


async def _find_input(page):
    for sel in _INPUT_SELECTORS:
        try:
            loc = page.locator(sel).first
            if await loc.count():
                return loc
        except Exception:
            continue
    return None


async def _submit(page) -> bool:
    for text in _SUBMIT_TEXTS:
        try:
            btn = page.get_by_text(text, exact=True).first
            if await btn.count():
                await btn.click(timeout=4000)
                return True
        except Exception:
            continue
    try:
        await page.keyboard.press("Enter")
        return True
    except Exception:
        return False


async def _send_one(page, state: dict, text: str, timeout_ms: int = 12000
                    ) -> Tuple[bool, str, str]:
    """在当前已打开的页面发一条。返回 (ok, danmaku_id, error)。

    弹幕落点跟随当前播放进度,不做 seek:视频本身在循环播放,顺其自然即可。
    seek 会打断播放器状态,反而让面板/输入框失效。
    """
    text = _clean(text)
    if not text:
        return False, "", "空弹幕"

    await _dismiss_blockers(page)
    if not await _open_panel(page):
        return False, "", "未找到弹幕面板入口(页面改版或被遮挡)"

    editor = await _find_input(page)
    if editor is None:
        return False, "", "未找到弹幕输入框(面板未打开/页面改版)"

    state["seen"] = False
    state["code"] = None
    state["msg"] = ""
    state["id"] = ""

    try:
        await editor.click(timeout=timeout_ms)
        await page.wait_for_timeout(250)
        # 清空可能残留的上一条
        try:
            await editor.fill("")
        except Exception:
            await page.keyboard.press("Control+A")
            await page.keyboard.press("Backspace")
        await page.wait_for_timeout(150)
        await page.keyboard.type(text, delay=random.randint(40, 90))
        await page.wait_for_timeout(450)
    except Exception as exc:
        return False, "", f"输入失败: {exc!r}"

    if not await _submit(page):
        return False, "", "未找到发送按钮且回车提交失败"

    for _ in range(40):
        if state["seen"]:
            break
        await page.wait_for_timeout(250)

    if state["seen"]:
        if state["code"] == 0:
            return True, state["id"], ""
        return False, "", (f"抖音拒绝弹幕(status_code={state['code']}"
                           f"{' ' + state['msg'] if state['msg'] else ''})")
    return False, "", "未捕获到弹幕发表接口响应,无法确认是否成功"


async def post_danmaku_browser(mgr: BrowserManager, identity: Identity,
                               aweme_id: str, texts: Sequence[str], *,
                               headed: bool = True,
                               gap_range: Tuple[float, float] = (20.0, 60.0),
                               settle_ms: int = 2500,
                               stop_on_risk: bool = True,
                               on_result=None
                               ) -> list[dict]:
    """在同一个视频页里依次发送多条弹幕。

    不控制弹幕落点:视频在循环播放,发出去就在当前进度附近,顺其自然。
    返回每条的结果:[{text, ok, danmaku_id, error}]
    gap_range 是相邻两条之间的随机等待秒数,用于降低机器特征。
    on_result 每发完一条回调一次,供调用方即时落库。
    """
    texts = [_clean(t) for t in texts if _clean(t)]
    if not texts:
        return []
    if not str(aweme_id or "").strip():
        return [{"text": t, "ok": False, "danmaku_id": "", "error": "缺少 aweme_id"}
                for t in texts]

    results: list[dict] = []
    ctx = None
    page = None
    state: dict = {}
    # 发送弹幕时有头运行(风控特征不变)。上游进程全局 DISPLAY=:99(systemd
    # drop-in + start-server.sh),有头窗口天然开在虚拟屏上,不打断用户桌面。
    try:
        if headed:
            ctx = await mgr.open_headed(identity)
            page = await ctx.new_page()
        else:
            page = await mgr.new_page(identity, block_media=False)

        async def on_response(resp):
            if _POST_API in resp.url and not state.get("seen"):
                try:
                    data = await resp.json()
                except Exception:
                    return
                state["seen"] = True
                state["code"] = data.get("status_code")
                state["msg"] = data.get("status_msg") or ""
                state["id"] = str(data.get("danmaku_id") or "")

        page.on("response", on_response)

        await install_blocker_guard(page)
        await page.goto(f"https://www.douyin.com/video/{aweme_id}",
                        wait_until="domcontentloaded", timeout=40000)
        await page.wait_for_timeout(settle_ms)
        await install_blocker_guard(page)
        await _dismiss_blockers(page)
        if "passport" in page.url or "/login" in page.url:
            return [{"text": t, "ok": False, "danmaku_id": "",
                     "error": "logged_out:账号未登录"} for t in texts]

        for idx, text in enumerate(texts):
            # 每条前都再清一次:弹窗可能在任意时刻重新出现
            await _dismiss_blockers(page)
            await install_blocker_guard(page)
            ok, did, err = await _send_one(page, state, text)
            item = {"text": text, "ok": ok, "danmaku_id": did, "error": err}
            results.append(item)
            if on_result is not None:
                try:
                    await on_result(item)
                except Exception:
                    pass
            if not ok and stop_on_risk and (
                    "status_code" in err or "logged_out" in err
                    or "验证" in err or "频控" in err):
                # 明确的平台拒绝:后续不再重试,避免放大风控
                for rest in texts[idx + 1:]:
                    skipped = {"text": rest, "ok": False, "danmaku_id": "",
                               "error": "已中止:上一条被平台拒绝", "video_time_ms": 0}
                    results.append(skipped)
                    if on_result is not None:
                        try:
                            await on_result(skipped)
                        except Exception:
                            pass
                break
            if idx < len(texts) - 1:
                await page.wait_for_timeout(
                    int(random.uniform(*gap_range) * 1000))
    except Exception as exc:
        if not results:
            results = [{"text": t, "ok": False, "danmaku_id": "",
                        "error": f"发弹幕异常: {exc!r}"} for t in texts]
    finally:
        # 一定要走管理器的关闭入口:它同时清理"这个 profile 被谁占着"的登记,
        # 否则下一次启动会误判成用户的窗口在占用,进而报冲突。
        try:
            if ctx is not None:
                await mgr.close_context(identity.key)
            elif page is not None:
                await page.close()
        except Exception:
            # 管理器路径失败时退回到直接关闭,至少把浏览器进程收掉
            try:
                if ctx is not None:
                    await ctx.close()
            except Exception:
                pass
    return results
