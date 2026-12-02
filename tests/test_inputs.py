"""
檢查「出錯或收不了的輸入，學生至少會看到一句話」（P1-1）

不用開 Discord、不花 Gemini 額度：
  python -X utf8 tests/test_inputs.py

1. conversation.sort_attachments、OncePer（不需要 .env）
2. 用假訊息跑 bot.on_message（含外層的例外處理）：
   只傳影片／太大的圖／其他檔案／貼圖、私訊、VISION=0 只傳截圖，
   以及開串失敗、send_answer 丟例外時學生看得到 ERROR_MSG
   （需要 .env 才能 import bot；不會寫 questions_log.csv、不會呼叫模型）
"""
import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from conversation import OncePer, sort_attachments

FAILED = []
MB = 1024 * 1024


def check(name, cond, detail=""):
    print(("✅ " if cond else "❌ ") + name + (f"\n   {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def att(filename, content_type=None, size=100_000):
    return SimpleNamespace(filename=filename, content_type=content_type, size=size)


def test_pure():
    print("── 附件分類 ──")
    png, jpg = att("a.png", "image/png"), att("b.jpg", "image/jpeg; charset=x")
    big = att("huge.png", "image/png", 9 * MB)
    mp4, mov = att("rec.mp4", "video/mp4"), att("clip.MOV", None)
    gif = att("anim.gif", "image/gif")
    blend, fbx, zip_ = att("hw.blend", None), att("model.fbx", "application/octet-stream"), att("x.zip", "application/zip")

    imgs, blends, notes = sort_attachments([png, jpg])
    check("兩張截圖都收", imgs == [png, jpg] and not blends and not notes)
    imgs, blends, notes = sort_attachments([mp4])
    check("只傳影片 → 提醒影片", not imgs and notes == [("video", 1)])
    imgs, blends, notes = sort_attachments([mov, gif])
    check("副檔名是影片、GIF 動圖都算影片", notes == [("video", 2)])
    imgs, blends, notes = sort_attachments([big])
    check("超過 8MB 的圖 → 提醒太大", not imgs and notes == [("too_big", 1)])
    imgs, blends, notes = sort_attachments([png] * 5)
    check("5 張截圖 → 收 3 張、提醒跳過 2 張", len(imgs) == 3 and notes == [("too_many", 2)])
    imgs, blends, notes = sort_attachments([png, big], vision=False)
    check("VISION=0 → 截圖都不收、提醒功能沒開", not imgs and notes == [("vision_off", 2)])
    imgs, blends, notes = sort_attachments([blend])
    check(".blend → 作業健檢", blends == [blend] and not notes)
    imgs, blends, notes = sort_attachments([blend], blend_check=False)
    check("BLEND_CHECK=0 → 提醒健檢沒開", not blends and notes == [("blend_off", "hw.blend")])
    imgs, blends, notes = sort_attachments([fbx, zip_, png])
    check("其他檔案 → 列出檔名，截圖照收", imgs == [png] and notes == [("other", ["model.fbx", "x.zip"])])

    print("── 一段時間只提醒一次 ──")
    now = [1000.0]
    once = OncePer(3600, clock=lambda: now[0])
    check("第一次可以提醒", once.ready("u1"))
    check("馬上再來 → 不提醒", not once.ready("u1"))
    check("別人不受影響", once.ready("u2"))
    now[0] += 3599
    check("59 分 59 秒後 → 還不提醒", not once.ready("u1"))
    now[0] += 2
    check("超過 1 小時 → 再提醒一次", once.ready("u1"))


def test_on_message():
    print("── on_message：收不了的輸入與出錯 ──")
    if not os.path.exists(os.path.join(ROOT, ".env")):
        print("（沒有 .env，略過這部分）")
        return
    import discord
    import bot
    import monitor
    # 統計寫到暫存資料夾，不要算進老師電腦真正的 daily_stats.json
    monitor.stats = monitor.DailyStats(os.path.join(tempfile.mkdtemp(), "daily_stats.json"))
    import feedback

    ASK, BOT, STUDENT = 100, 999, 3
    bot.ASK_CHANNEL_ID, bot.REVIEW_CHANNEL_ID, bot.REVIEWER_IDS = ASK, 0, set()
    bot.VISION, bot.BLEND_CHECK, bot.WEB_SEARCH = True, True, True
    bot.bot._connection.user = SimpleNamespace(id=BOT, bot=True)
    bot.muted = feedback.JsonIndex(os.path.join(tempfile.mkdtemp(), "muted_threads.json"))
    bot.dm_reminded = OncePer(3600)
    bot.merger.wait = 0   # 不等合併（合併另外在 test_merge.py 測）
    # 不碰知識庫、模型、紀錄檔
    bot.find_kb = lambda latest, combined: (None, [])
    bot.classify = lambda kb, q: "未分類"
    logged = []
    bot.log_question = lambda *a, **k: logged.append(a)

    async def no_footer(*a, **k):
        return ""

    async def fake_web(messages, query, thread):
        return "答案", "", "（測試）"

    async def no_buttons(*a, **k):
        return None

    bot.tutorial_footer, bot.answer_from_web, bot.add_feedback_buttons = no_footer, fake_web, no_buttons
    real_send_answer = bot.send_answer

    class Typing:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeThread(discord.Thread):
        def __init__(self, id_, parent_id, out):
            self.id, self.parent_id, self.name, self.out = id_, parent_id, f"串{id_}", out

        async def send(self, text, **_):
            self.out.append(("串", text))
            return SimpleNamespace(id=len(self.out))

        def typing(self):
            return Typing()

    class FakeChannel:
        def __init__(self, id_, out):
            self.id, self.out, self.name = id_, out, "頻道"

        async def send(self, text, **_):
            self.out.append(("頻道", text))

    def make(content="", attachments=(), stickers=(), dm=False, in_thread=False, thread_fails=False):
        out = []
        channel = FakeThread(201, ASK, out) if in_thread else FakeChannel(ASK, out)
        if dm:
            channel = FakeChannel(555, out)

        async def reply(text, **_):
            out.append(("回覆", text))

        async def add_reaction(emoji):
            out.append(("反應", emoji))

        async def create_thread(**_):
            if thread_fails:
                raise discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "測試：不能開串")
            return FakeThread(301, ASK, out)

        msg = SimpleNamespace(
            id=5000, author=SimpleNamespace(id=STUDENT, bot=False, guild_permissions=None),
            channel=channel, content=content, attachments=list(attachments), stickers=list(stickers),
            guild=None if dm else SimpleNamespace(id=1), raw_mentions=[], reference=None,
            reply=reply, add_reaction=add_reaction, create_thread=create_thread)
        return msg, out

    def run(msg):
        asyncio.run(bot.on_message(msg))

    def said(out, text):
        return any(text in t for _, t in out)

    msg, out = make(attachments=[att("rec.mp4", "video/mp4")])
    run(msg)
    check("只傳影片 → 回「影片我看不了」，不開串", out == [("回覆", bot.notice_text("video", 1))], out)

    msg, out = make(attachments=[att("huge.png", "image/png", 9 * MB)])
    run(msg)
    check("只傳 >8MB 的圖 → 說明上限", len(out) == 1 and "8MB" in out[0][1], out)

    msg, out = make(attachments=[att("model.fbx", "application/octet-stream")])
    run(msg)
    check("只傳 .fbx → 說明只收截圖和 .blend", len(out) == 1 and "model.fbx" in out[0][1] and ".blend" in out[0][1], out)

    msg, out = make(stickers=[SimpleNamespace(name="ok")])
    run(msg)
    check("只傳貼圖 → 回一個 ❤️ 反應", out == [("反應", "❤️")], out)

    bot.VISION = False
    msg, out = make(attachments=[att("a.png", "image/png")])
    run(msg)
    check("VISION=0 只傳截圖 → 請用文字描述", len(out) == 1 and "文字描述" in out[0][1], out)
    bot.VISION = True

    msg, out = make(content="請問布林", dm=True)
    run(msg)
    check("私訊 → 請他到提問頻道", len(out) == 1 and f"<#{ASK}>" in out[0][1], out)
    msg, out = make(content="又私訊", dm=True)
    run(msg)
    check("同一人 1 小時內再私訊 → 不重複提醒", out == [], out)

    msg, out = make(content="布林運算怎麼用", thread_fails=True)
    run(msg)
    check("開串失敗 → 回覆原訊息 ERROR_MSG", out == [("回覆", bot.ERROR_MSG)], out)

    async def broken_send_answer(*a, **k):
        raise RuntimeError("測試：send_answer 壞了")

    bot.send_answer = broken_send_answer
    msg, out = make(content="布林運算怎麼用")
    run(msg)
    check("send_answer 丟例外 → 學生在串裡看到 ERROR_MSG", out[-1:] == [("串", bot.ERROR_MSG)], out)

    msg, out = make(content="那第二步呢", in_thread=True)

    async def history(*a, **k):
        raise RuntimeError("測試：讀不到前文")

    real_history, bot.build_history = bot.build_history, history
    run(msg)
    check("討論串裡讀前文失敗 → 回覆 ERROR_MSG", out == [("回覆", bot.ERROR_MSG)], out)
    bot.build_history = real_history

    bot.send_answer = real_send_answer

    def broken_log(*a, **k):
        raise RuntimeError("測試：紀錄檔壞了")

    bot.log_question = broken_log
    msg, out = make(content="布林運算怎麼用")
    run(msg)
    check("回答送出後才出錯（記錄失敗）→ 不再說當機", said(out, "答案") and not said(out, bot.ERROR_MSG), out)

    bot.log_question = lambda *a, **k: logged.append(a)
    msg, out = make(content="布林運算怎麼用", attachments=[att("rec.mp4", "video/mp4")])
    run(msg)
    check("文字＋影片 → 先提醒影片，文字照樣回答",
          [t for _, t in out] == [bot.notice_text("video", 1), "答案"], out)

    print("── 閒聊只回 ❤️（P0-3 第 3 點）──")
    for text in ["謝謝！", "謝謝老師~", "OK", "懂了 感謝", "👍", "收到！謝謝"]:
        msg, out = make(content=text)
        run(msg)
        check(f"「{text}」→ 只回 ❤️，不開串、不回答", out == [("反應", "❤️")], out)
    msg, out = make(content="謝謝！", in_thread=True)
    run(msg)
    check("討論串裡說謝謝 → 只回 ❤️，不會把上一題再答一次", out == [("反應", "❤️")], out)
    msg, out = make(content="謝謝，那第二步呢")
    run(msg)
    check("「謝謝，那第二步呢」不是閒聊 → 照常回答", ("串", "答案") in out, out)
    msg, out = make(content="謝謝", attachments=[att("rec.mp4", "video/mp4")])
    run(msg)
    check("「謝謝」＋影片 → 說明影片看不了，再回 ❤️",
          out == [("回覆", bot.notice_text("video", 1)), ("反應", "❤️")], out)

    async def fake_screenshot(message, shots):
        return f"{message.content}\n【截圖描述】材質是粉紅色", "粉紅色", {"issue": "貼圖遺失"}

    bot.read_screenshot = fake_screenshot
    msg, out = make(content="謝謝", attachments=[att("a.png", "image/png")])
    run(msg)
    check("「謝謝」＋截圖 → 不算閒聊，照常看圖回答",
          any(k == "串" and t.startswith("答案") for k, t in out) and ("反應", "❤️") not in out, out)


if __name__ == "__main__":
    test_pure()
    test_on_message()
    print()
    if FAILED:
        print(f"失敗 {len(FAILED)} 項")
        sys.exit(1)
    print("全部通過")
