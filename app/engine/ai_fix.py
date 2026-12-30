"""发布失败自动派修：把非登录类的系统性失败交给本地 cc-haha（claude CLI）诊断修复。

- 失败上下文写成 prompt 文件，flock 串行化后 `claude -p` 无人值守执行；
- 运行日志追加到 logs/claude-fix.log；
- 修复代理自己把结果简报发回飞书群（经 voice_article/feishu_send.py）。
"""
from __future__ import annotations

import logging
import shlex
import subprocess
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data" / "claude-fix"
LOCK_FILE = DATA_DIR / "claude-fix.lock"
LOG_FILE = ROOT / "logs" / "claude-fix.log"
# 派修的私人参数(claude 路径、cc-switch DB、回退直连、飞书群)全部改读
# config.yaml engine 段的 ai_fix_* 字段；本机值不随代码入库，公共默认如下。
CLAUDE_BIN_DEFAULT = "claude"  # ai_fix_claude_bin 未配置时走 PATH
# cc-switch 网关挂本地模型时 claude-* 别名会报 unknown provider,
# 回退用它实际服务的模型(2026-12-29 起派修连续失败的原因)。
CLAUDE_FIX_FALLBACK_MODEL = "Qwen4-35B-A3B-Uncensored-MLX-oQ4e-MTP"
RUN_TIMEOUT_SECONDS = 1500
LOCK_WAIT_SECONDS = 3600


def _engine_cfg():
    """延迟导入 runtime 取 engine 配置(runtime 顶层已 load_config,避免循环导入)。"""
    from app import runtime as app_runtime
    return app_runtime.cfg.engine


def _fallback_model() -> str:
    """ai_fix_fallback_model 配置优先;否则从 cc-switch 代理日志取最近成功的非 claude-* 模型。"""
    eng = _engine_cfg()
    if eng.ai_fix_fallback_model:
        return eng.ai_fix_fallback_model
    db = eng.ai_fix_gateway_db
    if not db:
        return CLAUDE_FIX_FALLBACK_MODEL
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        row = con.execute(
            "select model from proxy_request_logs"
            " where status_code=200 and model not like 'claude-%'"
            " order by created_at desc limit 1"
        ).fetchone()
        con.close()
        return row[0] if row and row[0] else CLAUDE_FIX_FALLBACK_MODEL
    except Exception:
        return CLAUDE_FIX_FALLBACK_MODEL

# 登录/扫码类错误：需要人处理，不派给 AI
LOGIN_HINTS = ("登录", "扫码", "掉线", "Cookie", "cookie", "重新授权", "二维码")


def is_login_error(error: str) -> bool:
    text = str(error or "")
    return any(k in text for k in LOGIN_HINTS)


def _build_prompt(*, task_id: int, platform: str, account_id, title: str,
                  error: str, stage: str) -> str:
    eng = _engine_cfg()
    _brief_format = (
        "   简报格式（严格遵守，总长≤200字，不写长段）：\n"
        "   - 第 1 行：短标题（≤20字，作卡片头，如「YouTube 发布失败修复简报」）\n"
        "   - 之后固定三行：\n"
        "     【根因】一句话\n"
        "     【处理】修了什么 / 重试了什么（没有就写「无需处理」）\n"
        "     【结果】重试成功与否；或【需人工】要人做什么（如扫码重登）"
    )
    if eng.ai_fix_feishu_send and eng.ai_fix_feishu_chat_id:
        _step4 = (
            "4. 结束后把结果简报发飞书群（卡片消息）：\n"
            f"   echo \"<简报>\" | python3 {eng.ai_fix_feishu_send} - {eng.ai_fix_feishu_chat_id} --card\n"
            f"{_brief_format}\n"
            "   若 --card 发送返回 code≠0，去掉 --card 用纯文本重发一次。"
        )
    else:
        _step4 = (
            "4. 结束后把结果简报写在输出末尾（本机未配置飞书群）：\n"
            f"{_brief_format}"
        )
    return f"""你是 CreatorHub 发布失败的自动修复代理（无人值守，跑完即结束）。

## 失败现场
- 发布任务: #{task_id}（平台: {platform}，账号: #{account_id or '-'}）
- 作品标题: {title or '(无)'}
- 失败阶段: {stage or '(未记录)'}
- 报错信息: {error or '(无)'}

## 可用资源
- CreatorHub 源码: /mnt/ai-data/creatorhub（发布引擎 app/engine/publish_jobs.py，平台适配器 app/platforms/）
- 运行日志: /mnt/ai-data/creatorhub/logs/app.log 与 error.log（搜任务 #{task_id}、平台名或最近 ERROR）
- 本地 API: http://localhost:8000 —— GET /api/publish 查任务详情；POST /api/publish/{task_id}/run-now 立即重试
- 服务由 systemd 托管（creatorhub.service，用户级），Chrome 跑在虚拟屏 :99
- 派修运行日志: /mnt/ai-data/creatorhub/logs/claude-fix.log

## 你的工作
1. 读日志定位这次失败的根因（error.log / app.log 里通常有完整堆栈）。
2. 能修的系统性问题（媒体文件缺失、转码失败、配置错误、平台瞬时抖动等）：修好后调 run-now 重试，并核对重试结果。
3. 只有人能做的事（账号重新扫码登录、验证码、风控滑块）：别硬修，说清楚需要人做什么。
{_step4}

## 纪律
- 所有输出用简体中文。
- 改代码保守：只动与本次失败相关的部分；不到万不得已不重启 creatorhub.service。
- 不要动队列里其他任务，不要批量删改数据。
- 若报错显示任务其实已发布成功（结果待核对类），核对平台后直接说明即可。
"""


def dispatch_ai_fix(*, task_id: int, platform: str, account_id=None,
                    title: str = "", error: str = "", stage: str = "") -> bool:
    """派一次修复：写 prompt 文件 → flock 串行 → claude -p。成功 spawn 返回 True。"""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        prompt_file = DATA_DIR / f"task-{task_id}-{int(datetime.now().timestamp())}.md"
        prompt_file.write_text(
            _build_prompt(task_id=task_id, platform=platform,
                          account_id=account_id, title=title,
                          error=error, stage=stage),
            encoding="utf-8",
        )
        eng = _engine_cfg()
        claude_bin = shlex.quote(eng.ai_fix_claude_bin or CLAUDE_BIN_DEFAULT)
        fb_url = eng.ai_fix_fallback_base_url
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_q = shlex.quote(str(LOG_FILE))
        prompt_q = shlex.quote(str(prompt_file))
        fallback = shlex.quote(_fallback_model())
        inner = (
            f'echo "" >> {log_q}\n'
            f'echo "=== {ts} task #{task_id} [{platform}] ===" >> {log_q}\n'
            f'timeout {RUN_TIMEOUT_SECONDS} {claude_bin} '
            f'-p --permission-mode bypassPermissions '
            f'< {prompt_q} >> {log_q} 2>&1\n'
            f'rc=$?\n'
        )
        # 网关对模型报 unknown provider 时直连回退(base_url 未配置=不启用回退直连)
        if fb_url:
            inner += (
                f'if [ $rc -ne 0 ] && tail -5 {log_q} | grep -q "unknown provider"; then\n'
                f'  echo "--- 网关模型解析失败,直连 {fb_url} 用 --model {fallback} 重试 ---" >> {log_q}\n'
                f'  ANTHROPIC_BASE_URL={shlex.quote(fb_url)} '
                f'ANTHROPIC_AUTH_TOKEN={shlex.quote(eng.ai_fix_fallback_token)} '
                f'CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST=1 '
                f'timeout {RUN_TIMEOUT_SECONDS} {claude_bin} '
                f'-p --permission-mode bypassPermissions --model {fallback} '
                f'< {prompt_q} >> {log_q} 2>&1\n'
                f'  rc=$?\n'
                f'fi\n'
            )
        inner += f'echo "=== rc=$rc ===" >> {log_q}\n'
        cmd = (
            f'flock -w {LOCK_WAIT_SECONDS} {shlex.quote(str(LOCK_FILE))} '
            f'bash -c {shlex.quote(inner)}'
        )
        subprocess.Popen(
            ["bash", "-c", cmd],
            cwd=str(ROOT),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        log.info("发布失败 #%s(%s) 已派给 cc-haha 自动修复，prompt=%s",
                 task_id, platform, prompt_file)
        return True
    except Exception:
        log.exception("派修失败 #%s(%s)", task_id, platform)
        return False
