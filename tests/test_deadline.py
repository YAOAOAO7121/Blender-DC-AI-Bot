"""
檢查每題的總期限（P1-2）

不用開 Discord、不花 Gemini 額度（Gemini 換成「永遠不回」的假物件）：
  python -X utf8 tests/test_deadline.py

1. llm.stage_timeout／Gemini 重試不會等超過期限（需要 .env 才能 import llm）
2. 照清單的驗收方式：本地模型網址指到沒人用的 port、Gemini 卡住不回 →
   在期限內收到「這題我要查久一點」，中途有一則進度訊息，管理頻道收到通知
   （測試把期限縮成 3 秒、進度訊息 1 秒）
"""
import asyncio
import os
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

FAILED = []
DEADLINE, PROGRESS = 3.0, 1.0


def check(name, cond, detail=""):
    print(("✅ " if cond else "❌ ") + name + (f"\n   {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def test_stage_timeout(llm):
    print("── 各階段的等待時間 ──")
    check("沒有期限 → 用原本的設定", llm.stage_timeout(90) == 90)

    async def inside():
        token = llm.set_deadline(10)
        try:
            a = llm.stage_timeout(90)
            b = llm.stage_timeout(3)
            llm._deadline.set(time.monotonic() + 0.2)
            try:
                llm.stage_timeout(90)
                c = False
            except llm.DeadlineExceeded:
                c = True
        finally:
            llm.clear_deadline(token)
        return a, b, c

    a, b, c = asyncio.run(inside())
    check("有期限 → 取剩餘時間（扣掉一點餘裕）", 9 < a < 10)
    check("原本的設定比較短 → 用原本的", b == 3)
    check("剩不到 0.5 秒 → 直接放棄，不開始新的呼叫", c)
    check("期限只影響那一題（清掉後恢復）", llm.time_left() is None)

    async def busy_retry():
        calls = []

        async def always_503(model, contents, config):
            calls.append(model)
            raise RuntimeError("503 UNAVAILABLE")

        real = llm._gemini_call
        llm._gemini_call = always_503
        token = llm.set_deadline(1.5)
        start = time.monotonic()
        try:
            await llm._gemini_retry([], None)
        except RuntimeError:
            pass
        finally:
            llm.clear_deadline(token)
            llm._gemini_call = real
        return time.monotonic() - start, calls

    took, calls = asyncio.run(busy_retry())
    check("Gemini 忙線時，剩的時間不夠等重試 → 不等了直接交給備案", took < 0.5 and len(calls) == 1,
          f"花了 {took:.1f} 秒、呼叫 {len(calls)} 次")


def test_answer_deadline():
    print("── 整題的總期限 ──")
    import discord
    import bot
    import feedback
    import llm
    import monitor
    import web_research

    test_stage_timeout(llm)

    tmp = tempfile.mkdtemp()
    monitor.stats = monitor.DailyStats(os.path.join(tmp, "daily_stats.json"))
    alerts = monitor.Alerts()
    sent_alerts = []

    async def capture_alert(text):
        sent_alerts.append(text)

    alerts.sender = capture_alert
    monitor.alerts = alerts

    ASK, BOT, STUDENT = 100, 999, 3
    bot.ASK_CHANNEL_ID, bot.REVIEW_CHANNEL_ID, bot.REVIEWER_IDS = ASK, 0, set()
    bot.VISION = bot.BLEND_CHECK = False
    bot.USE_LOCAL = bot.WEB_SEARCH = True
    bot.ANSWER_DEADLINE_SEC, bot.PROGRESS_AFTER_SEC = DEADLINE, PROGRESS
    bot.bot._connection.user = SimpleNamespace(id=BOT, bot=True)
    bot.muted = feedback.JsonIndex(os.path.join(tmp, "muted_threads.json"))
    bot.merger.wait = 0
    logged = []
    bot.log_question = lambda *a, **k: logged.append(a)

    async def no_buttons(*a, **k):
        return None

    async def no_footer(*a, **k):
        return ""

    bot.add_feedback_buttons, bot.tutorial_footer = no_buttons, no_footer

    # 驗收條件：本地模型網址指向不存在的 port、Gemini 卡住不回
    llm.OLLAMA_URL = "http://127.0.0.1:9"

    async def hang(**_):
        await asyncio.sleep(1000)

    llm._gemini = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=hang)))

    async def fake_pages(question, keywords=None):
        return [{"title": "Boolean", "url": "https://example.com", "text": "用 Boolean 修改器挖洞"}]

    web_research.research = fake_pages

    class Typing:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeThread(discord.Thread):
        def __init__(self, id_, out):
            self.id, self.parent_id, self.name, self.out = id_, ASK, f"串{id_}", out

        @property
        def jump_url(self):
            return f"https://discord.com/channels/1/{self.id}"

        async def send(self, text, **_):
            self.out.append((time.monotonic(), text))
            return SimpleNamespace(id=len(self.out))

        def typing(self):
            return Typing()

    class FakeChannel:
        id, name = ASK, "提問"

    def make(id_, content, out):
        async def create_thread(name, **_):
            return FakeThread(id_, out)

        async def reply(text, **_):
            out.append((time.monotonic(), text))

        return SimpleNamespace(
            id=id_, author=SimpleNamespace(id=STUDENT, bot=False, guild_permissions=None),
            channel=FakeChannel(), content=content, attachments=[], stickers=[], guild=SimpleNamespace(id=1),
            raw_mentions=[], reference=None, create_thread=create_thread, reply=reply)

    def run(content, id_):
        out = []
        start = time.monotonic()
        asyncio.run(bot.on_message(make(id_, content, out)))
        return time.monotonic() - start, [(t - start, text) for t, text in out]

    def texts(out):
        return [t for _, t in out]

    # 情境一：知識庫有資料 → 本地模型連不上 → 改用 Gemini → Gemini 卡住
    took, out = run("布林運算怎麼用", 5001)
    check(f"知識庫題：{DEADLINE:.0f} 秒期限內收到「查久一點」", took <= DEADLINE + 0.5 and bot.TIMEOUT_MSG in texts(out),
          f"花了 {took:.1f} 秒；送出：{texts(out)}")
    check("中途送了一則進度訊息（只送一次）", texts(out).count(bot.PROGRESS_MSG) == 1)
    progress_at = [t for t, x in out if x == bot.PROGRESS_MSG]
    check(f"進度訊息大約在 {PROGRESS:.0f} 秒時送出", progress_at and PROGRESS - 0.1 <= progress_at[0] <= PROGRESS + 1.0,
          progress_at)
    check("沒有送 ERROR_MSG（時間用完不算當機）", bot.ERROR_MSG not in texts(out))
    check("管理頻道收到逾時通知（含題目和連結）",
          any("布林運算怎麼用" in a and "discord.com/channels" in a for a in sent_alerts), sent_alerts)
    check("questions_log 有記下這題沒答完", any(a[4] == "[逾時]" for a in logged))
    check("每日統計記了 1 題逾時", monitor.stats.get().get("timeout") == 1, monitor.stats.get())

    # 情境二：知識庫沒資料 → 上網找 → Gemini 整理卡住 → 本地備援也連不上
    bot_find_kb = bot.find_kb
    bot.find_kb = lambda latest, combined: (None, [])
    took, out = run("我的模型怎麼長毛", 5002)
    check("上網查的題目：期限內收到「查久一點」", took <= DEADLINE + 0.5 and bot.TIMEOUT_MSG in texts(out),
          f"花了 {took:.1f} 秒；送出：{texts(out)}")

    # 情境三：網路搜尋本身卡住（不是模型）→ 靠整體期限切斷
    async def stuck_search(question, keywords=None):
        await asyncio.sleep(1000)

    web_research.research = stuck_search
    took, out = run("搜尋卡住的題目", 5003)
    check("搜尋卡住：期限內收到「查久一點」", took <= DEADLINE + 0.5 and bot.TIMEOUT_MSG in texts(out),
          f"花了 {took:.1f} 秒；送出：{texts(out)}")

    # 情境四：很快就答完 → 不送進度訊息、不逾時
    async def quick_web(messages, query, thread):
        return "很快的答案", "", "（測試）"

    real_web = bot.answer_from_web
    bot.answer_from_web = quick_web
    took, out = run("很快的題目", 5004)
    check("很快答完 → 只有答案，沒有進度訊息和逾時訊息",
          texts(out) == ["很快的答案"], texts(out))

    # 情境五：答案好了但延伸教學連結還在找 → 不等連結，在期限內送出答案
    async def slow_footer(*a, **k):
        await asyncio.sleep(1000)

    bot.tutorial_footer = slow_footer
    took, out = run("連結很慢的題目", 5005)
    check("延伸教學卡住 → 期限內照樣送出答案（不附連結）",
          took <= DEADLINE + 0.5 and "很快的答案" in texts(out) and bot.TIMEOUT_MSG not in texts(out),
          f"花了 {took:.1f} 秒；送出：{texts(out)}")
    bot.answer_from_web, bot.find_kb = real_web, bot_find_kb


if __name__ == "__main__":
    if not os.path.exists(os.path.join(ROOT, ".env")):
        print("（沒有 .env，無法 import bot，略過）")
        sys.exit(0)
    test_answer_deadline()
    print()
    if FAILED:
        print(f"失敗 {len(FAILED)} 項")
        sys.exit(1)
    print("全部通過")
