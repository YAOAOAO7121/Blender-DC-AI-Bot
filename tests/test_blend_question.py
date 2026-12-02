"""
檢查「附 .blend 時，訊息裡的文字問題也要回答」（P1-5）和閒聊過濾

不用開 Discord、不花 Gemini 額度、不需要裝 Blender：
  python -X utf8 tests/test_blend_question.py

1. conversation.is_chitchat、blend_question（不需要 .env）
2. 用假訊息跑 bot.on_message，Blender 檢查換成假的（需要 .env）：
   - 附 .blend＋「渲染全黑怎麼辦」→ 先收到健檢報告，再收到針對問題的回答，回答時有參考健檢摘要
   - 附 .blend＋「第3週作業 請幫我檢查」→ 只有健檢報告
"""
import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from conversation import blend_question, is_chitchat

FAILED = []


def check(name, cond, detail=""):
    print(("✅ " if cond else "❌ ") + name + (f"\n   {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def test_pure():
    print("── 閒聊過濾 ──")
    chit = ["謝謝！", "謝謝老師~", "OK", "ok啦", "好喔", "好的", "懂了 感謝", "收到！謝謝", "了解", "成功了！",
            "👍", "🙏🙏", "<:pepe:123456>", "哈哈哈", "XD", "thx", "Thank you", "可以了 謝謝小樽", "…"]
    real = ["布林運算怎麼用", "謝謝，那第二步呢", "好奇怪為什麼會這樣", "ok but why is it pink",
            "可以教我怎麼做頭髮嗎", "收到 可是我的還是粉紅色", "了解，那如果是 4.2 版呢", "Ctrl+A 沒反應"]
    wrong = [t for t in chit if not is_chitchat(t)]
    check(f"{len(chit)} 句閒聊都判斷成閒聊", not wrong, wrong)
    wrong = [t for t in real if is_chitchat(t)]
    check(f"{len(real)} 句真正的問題都沒被當成閒聊", not wrong, wrong)

    print("── 附 .blend 時的文字是不是問題 ──")
    files = ["hw3.blend"]
    questions = ["我這裡渲染全黑怎麼辦，檔案附在下面", "材質為什麼是粉紅色的", "作業二 渲染出來全黑",
                 "攝影機怎麼一直看不到模型", "請問為什麼我的修改器套用不了"]
    fillers = ["", "第3週作業 請幫我檢查", "作業附檔", "幫我看一下我的作業有沒有問題", "謝謝老師", "hw3.blend",
               "這是我的作業", "麻煩老師檢查一下 謝謝！", "👍"]
    wrong = [q for q in questions if blend_question(q, files) != q]
    check(f"{len(questions)} 句有問題的會接著回答", not wrong, wrong)
    wrong = [q for q in fillers if blend_question(q, files) is not None]
    check(f"{len(fillers)} 句只是附檔說明的不回答", not wrong, wrong)


def test_flow():
    print("── 健檢報告後接著回答 ──")
    if not os.path.exists(os.path.join(ROOT, ".env")):
        print("（沒有 .env，略過這部分）")
        return
    import discord
    import bot
    import feedback
    import monitor

    tmp = tempfile.mkdtemp()
    monitor.stats = monitor.DailyStats(os.path.join(tmp, "daily_stats.json"))
    ASK, BOT, STUDENT = 100, 999, 3
    bot.ASK_CHANNEL_ID, bot.REVIEW_CHANNEL_ID, bot.REVIEWER_IDS = ASK, 0, set()
    bot.VISION, bot.BLEND_CHECK, bot.WEB_SEARCH = False, True, True
    bot.bot._connection.user = SimpleNamespace(id=BOT, bot=True)
    bot.muted = feedback.JsonIndex(os.path.join(tmp, "muted_threads.json"))
    bot.merger.wait = 0
    bot.log_question = lambda *a, **k: None
    bot.save_image_note = lambda *a, **k: None
    bot.find_kb = lambda latest, combined: (None, [])
    bot.classify = lambda kb, q: "未分類"

    async def no_async(*a, **k):
        return ""

    bot.tutorial_footer = bot.add_feedback_buttons = no_async

    # 假的 Blender 檢查
    hc = bot.homework_check_module
    hc.find_blender = lambda: "C:/假的/blender.exe"
    hc.queue_size = lambda: 0

    async def fake_check(data, filename):
        return {"fake": True}, None, None

    hc.run_check = fake_check
    hc.format_report = lambda report, filename: (f"🩺 {filename} 健檢報告：世界沒有燈光", "沒有燈光 1 項")

    asked = []

    async def fake_web(messages, query, thread):
        asked.append((query, messages[-1]["content"]))
        return "你的場景沒有燈光，加一盞 Sun 就會亮囉", "", "（測試）"

    bot.answer_from_web = fake_web

    class Typing:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeThread(discord.Thread):
        def __init__(self, id_, out):
            self.id, self.parent_id, self.name, self.out = id_, ASK, f"串{id_}", out

        async def send(self, text=None, **_):
            self.out.append(text or "（檔案）")
            return SimpleNamespace(id=len(self.out))

        def typing(self):
            return Typing()

    class FakeChannel:
        id, name = ASK, "提問"

    def blend(name="hw3.blend"):
        async def read():
            return b"BLENDER"
        return SimpleNamespace(filename=name, content_type="application/octet-stream", size=1000, read=read)

    def run(content, id_, channel=None):
        out = []

        async def create_thread(name, **_):
            out.append(f"（開串：{name}）")
            return FakeThread(id_, out)

        async def reply(text, **_):
            out.append(text)

        msg = SimpleNamespace(
            id=id_, author=SimpleNamespace(id=STUDENT, bot=False, guild_permissions=None),
            channel=channel or FakeChannel(), content=content, attachments=[blend()], stickers=[],
            guild=SimpleNamespace(id=1), raw_mentions=[], reference=None, create_thread=create_thread, reply=reply)
        if channel is not None:
            channel.out = out
        asyncio.run(bot.on_message(msg))
        return out

    out = run("我這裡渲染全黑怎麼辦，檔案附在下面", 6001)
    report_i = next((i for i, t in enumerate(out) if "健檢報告" in t), None)
    answer_i = next((i for i, t in enumerate(out) if "加一盞 Sun" in t), None)
    check("先收到健檢報告，再收到針對問題的回答",
          report_i is not None and answer_i is not None and report_i < answer_i, out)
    check("有接著回答時，不送「有看不懂的直接問我」", not any("有看不懂的地方" in t for t in out), out)
    check("回答時 AI 看得到健檢摘要和學生的問題",
          asked and "沒有燈光 1 項" in asked[-1][1] and "渲染全黑怎麼辦" in asked[-1][1], asked)
    check("查資料只用學生的問題（不夾健檢報告的字）", asked and "沒有燈光" not in asked[-1][0], asked)

    asked.clear()
    out = run("第3週作業 請幫我檢查", 6002)
    check("只是附檔說明 → 只有健檢報告，不另外回答",
          any("健檢報告" in t for t in out) and not asked and any("有看不懂的地方" in t for t in out), out)

    asked.clear()

    async def fake_history(thread, message, bot_user):   # 討論串的前文（不連 Discord）
        return [{"role": "user", "content": "開串問題"}, {"role": "assistant", "content": "上一題的答案"},
                {"role": "user", "content": message.content}]

    bot.build_history = fake_history
    thread = FakeThread(6100, [])
    out = run("改完了 可是攝影機還是看不到模型", 6101, channel=thread)
    check("討論串裡附 .blend＋問題 → 一樣先報告再回答",
          any("健檢報告" in t for t in out) and any("加一盞 Sun" in t for t in out) and asked, out)


if __name__ == "__main__":
    test_pure()
    test_flow()
    print()
    if FAILED:
        print(f"失敗 {len(FAILED)} 項")
        sys.exit(1)
    print("全部通過")
