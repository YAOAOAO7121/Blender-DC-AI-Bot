"""
檢查同一人連發多則訊息時合併成一題（P0-2）

不用開 Discord、不花 Gemini 額度：
  python -X utf8 tests/test_merge.py

1. conversation.MergedMessage、Debouncer、TurnQueue，以及合併後組前文不重複（不需要 .env）
2. 用假訊息跑 bot.handle_message（需要 .env 才能 import bot；不呼叫模型、不寫紀錄檔）：
   - 提問頻道 4 秒內連發 3 則（第 3 則附截圖）→ 只開 1 個串、只回 1 篇，而且有用到截圖
   - 回答到一半同一串又來 2 則 → 這次回答完後只再回 1 篇，兩篇不會交錯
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

from conversation import Debouncer, MergedMessage, TurnQueue, assemble_history, recent_messages

FAILED = []


def check(name, cond, detail=""):
    print(("✅ " if cond else "❌ ") + name + (f"\n   {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def msg(id_, content="", attachments=(), author=3, **kw):
    return SimpleNamespace(id=id_, content=content, attachments=list(attachments), stickers=[],
                           raw_mentions=[], author=SimpleNamespace(id=author), **kw)


def test_pure():
    print("── MergedMessage ──")
    shot = SimpleNamespace(filename="a.png", content_type="image/png", size=1000)
    a, b, c = msg(1, "請問", channel="頻道"), msg(2, "  "), msg(3, "我的模型變粉紅色", [shot])
    m = MergedMessage([a, b, c])
    check("文字依序用換行接起來（空白訊息略過）", m.content == "請問\n我的模型變粉紅色")
    check("附件全部接起來", m.attachments == [shot])
    check("anchor=first：id 用第一則", m.id == 1 and m.channel == "頻道")
    check("記得同一批有哪些訊息", m.batch_ids == {1, 2, 3} and len(m) == 3)
    check("anchor=last：id 用最後一則", MergedMessage([a, b, c], anchor="last").id == 3)

    print("── Debouncer（每來一則就重新計時）──")

    async def scenario(times, wait=0.1):
        d = Debouncer(wait)
        results = {}

        async def send(i, delay):
            await asyncio.sleep(delay)
            results[i] = await d.collect("學生A", i)

        await asyncio.gather(*(send(i, t) for i, t in enumerate(times)))
        return [results[i] for i in range(len(times))]

    r = asyncio.run(scenario([0, 0.03, 0.06]))
    check("0.1 秒內連發 3 則 → 最後一則拿到整批，前兩則拿到 None", r == [None, None, [0, 1, 2]], r)
    r = asyncio.run(scenario([0, 0.08, 0.16]))
    check("每則間隔 0.08 秒（都沒超過等待時間）→ 一直重新計時，合成一批", r == [None, None, [0, 1, 2]], r)
    r = asyncio.run(scenario([0, 0.05, 0.3]))
    check("隔太久的第 3 則 → 自己一批", r == [None, [0, 1], [2]], r)

    async def two_people():
        d = Debouncer(0.05)
        return await asyncio.gather(d.collect("A", "a1"), d.collect("B", "b1"))

    check("不同人不會合併", asyncio.run(two_people()) == [["a1"], ["b1"]])

    print("── TurnQueue（每串一次只回答一題）──")
    q = TurnQueue()
    check("沒人在回答 → 可以開始", q.offer("串1", ["m1"]))
    check("回答中 → 排隊", not q.offer("串1", ["m2"]) and not q.offer("串1", ["m3"]))
    check("別的串不受影響", q.offer("串2", ["x"]))
    check("回答完拿出排隊的（一起拿）", q.take("串1") == ["m2", "m3"])
    check("沒有排隊的 → 結束並解除回答中", q.take("串1") == [] and q.offer("串1", ["m4"]))
    q.release("串1")
    check("release 後可以重新開始", q.offer("串1", ["m5"]))

    print("── 合併後組前文不重複 ──")
    BOT = 999
    starter = msg(100, "開串問題")
    m1, m2 = msg(201, "", [shot]), msg(202, "還是粉紅色")
    notes = {"202": "還是粉紅色\n【截圖描述】材質是粉紅色", "201": ""}
    thread = [msg(150, "第一題的答案", author=BOT), m1, m2]
    h = assemble_history(thread, BOT, notes, starter)
    users = [x["content"] for x in h if x["role"] == "user"]
    check("空字串描述（已合併進別則）的訊息會跳過", users == ["開串問題", notes["202"]], users)
    current = MergedMessage([m1, m2], anchor="last")
    fetched = [m2, m1, thread[0]]   # Discord 由新到舊
    got = recent_messages(fetched, current)
    check("同一批的訊息不另外列，只留合併後的那則", [x.id for x in got] == [150, 202] and got[-1] is current)


def test_handle_message():
    print("── handle_message：連發合併與排隊 ──")
    if not os.path.exists(os.path.join(ROOT, ".env")):
        print("（沒有 .env，略過這部分）")
        return
    import discord
    import bot
    import monitor
    # 統計寫到暫存資料夾，不要算進老師電腦真正的 daily_stats.json
    monitor.stats = monitor.DailyStats(os.path.join(tempfile.mkdtemp(), "daily_stats.json"))
    import feedback

    ASK, BOT, STUDENT, OTHER = 100, 999, 3, 4
    bot.ASK_CHANNEL_ID, bot.REVIEW_CHANNEL_ID, bot.REVIEWER_IDS = ASK, 0, set()
    bot.VISION, bot.BLEND_CHECK, bot.WEB_SEARCH = True, True, True
    bot.bot._connection.user = SimpleNamespace(id=BOT, bot=True)
    bot.muted = feedback.JsonIndex(os.path.join(tempfile.mkdtemp(), "muted_threads.json"))
    bot.merger.wait = 0.15   # 測試用：0.15 秒代替 4 秒
    bot.find_kb = lambda latest, combined: (None, [])
    bot.classify = lambda kb, q: "未分類"
    bot.log_question = lambda *a, **k: None
    notes_saved = {}
    bot.save_image_note = lambda mid, text: notes_saved.__setitem__(str(mid), text)

    async def no_footer(*a, **k):
        return ""

    async def no_buttons(*a, **k):
        return None

    bot.tutorial_footer, bot.add_feedback_buttons = no_footer, no_buttons

    answers = []   # 每次回答：(開始時間, 結束時間, 給模型的最後一則問題)
    answer_delay = [0.0]

    async def fake_web(messages, query, thread):
        start = time.monotonic()
        await asyncio.sleep(answer_delay[0])
        answers.append((start, time.monotonic(), messages[-1]["content"]))
        return f"答案{len(answers)}", "", "（測試）"

    bot.answer_from_web = fake_web
    shots_seen = []

    async def fake_screenshot(message, shots):
        shots_seen.append((message.content, [s.filename for s in shots]))
        return f"{message.content}\n【截圖描述】材質是粉紅色", "粉紅色 材質", {"issue": "貼圖遺失"}

    bot.read_screenshot = fake_screenshot

    async def fake_history(thread, message, bot_user):
        return [{"role": "user", "content": "開串問題"}, {"role": "assistant", "content": "上一題的答案"},
                {"role": "user", "content": message.content}]

    bot.build_history = fake_history

    class Typing:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeThread(discord.Thread):
        def __init__(self, id_, parent_id, out):
            self.id, self.parent_id, self.name, self.out = id_, parent_id, f"串{id_}", out

        async def send(self, text, **_):
            self.out.append(text)
            return SimpleNamespace(id=len(self.out))

        def typing(self):
            return Typing()

    class FakeChannel:
        id, name = ASK, "提問"

    out, created = [], []
    ask = FakeChannel()

    def make(id_, content, channel, author=STUDENT, attachments=()):
        async def create_thread(name, **_):
            created.append((id_, name))
            return FakeThread(id_, ASK, out)

        async def reply(text, **_):
            out.append(text)

        return SimpleNamespace(
            id=id_, author=SimpleNamespace(id=author, bot=False, guild_permissions=None),
            channel=channel, content=content, attachments=list(attachments), stickers=[],
            guild=SimpleNamespace(id=1), raw_mentions=[], reference=None,
            create_thread=create_thread, reply=reply)

    async def send_at(delay, message):
        await asyncio.sleep(delay)
        await bot.on_message(message)

    # 情境一：提問頻道 0.15 秒內連發 3 則，第 3 則附截圖
    shot = SimpleNamespace(filename="pink.png", content_type="image/png", size=100_000)
    burst = [make(1001, "請問", ask), make(1002, "我的模型變粉紅色", ask), make(1003, "", ask, attachments=[shot])]

    async def scene1():
        await asyncio.gather(*(send_at(t, m) for t, m in zip([0, 0.05, 0.1], burst)))

    asyncio.run(scene1())
    check("只開 1 個討論串（用第一則開）", [c[0] for c in created] == [1001], created)
    check("討論串名稱用合併後的文字", created and created[0][1].startswith("請問"), created)
    check("只回 1 篇", len(answers) == 1, answers)
    check("截圖有送去看圖，而且看圖時拿到合併後的文字",
          shots_seen == [("請問\n我的模型變粉紅色", ["pink.png"])], shots_seen)
    check("回答時的問題有截圖描述", answers and "材質是粉紅色" in answers[0][2] and "請問" in answers[0][2],
          answers and answers[0][2])

    # 情境一之二：純文字連發 → 合併後的問題記在開串那則，之後追問讀得到
    created.clear(), answers.clear(), notes_saved.clear()

    async def scene1b():
        await asyncio.gather(send_at(0, make(1101, "布林運算", ask)), send_at(0.05, make(1102, "怎麼挖洞", ask)))

    asyncio.run(scene1b())
    check("純文字連發 → 開串那則記下合併後的問題", notes_saved.get("1101") == "布林運算\n怎麼挖洞", notes_saved)

    # 情境二：串裡回答到一半，同一個人又連發 2 則，另一位同學也插話 1 則
    answers.clear()
    answer_delay[0] = 0.4
    t = FakeThread(1001, ASK, out)

    async def scene2():
        await asyncio.gather(
            send_at(0, make(2001, "那第二步呢", t)),
            send_at(0.3, make(2002, "還是不行", t)),          # 第一次回答還沒結束（0.15 等待 + 0.4 回答）
            send_at(0.35, make(2003, "附上截圖說明", t)),
            send_at(0.4, make(2004, "我也遇到", t, author=OTHER)),
        )

    asyncio.run(scene2())
    check("總共回 2 篇（第一題＋排隊的合成一篇）", len(answers) == 2, [a[2] for a in answers])
    if len(answers) == 2:
        check("第二篇等第一篇送完才開始（不會交錯）", answers[1][0] >= answers[0][1])
        check("第二篇的問題包含排隊的 3 則", all(s in answers[1][2] for s in ("還是不行", "附上截圖說明", "我也遇到")),
              answers[1][2])
        check("第一篇只回答第一則", answers[0][2] == "那第二步呢", answers[0][2])

    # 情境三：回答期間串被靜音 → 排隊的不回答
    answers.clear()
    t2 = FakeThread(3000, ASK, out)

    async def scene3():
        async def mute_later():
            await asyncio.sleep(0.3)
            bot.muted.set(t2.id, {"reason": "reaction"})

        await asyncio.gather(send_at(0, make(3001, "第一題", t2)), send_at(0.25, make(3002, "追問", t2)), mute_later())

    asyncio.run(scene3())
    check("回答期間被 🔇 → 排隊的追問不回答", len(answers) == 1, [a[2] for a in answers])

    # 情境四：回答出錯 → 這串不會卡住，下一題照樣回答
    answers.clear()
    answer_delay[0] = 0
    real_web = bot.answer_from_web

    async def broken_web(*a, **k):
        raise RuntimeError("測試：回答出錯")

    bot.answer_from_web = broken_web
    t3 = FakeThread(4000, ASK, out)
    asyncio.run(bot.on_message(make(4001, "會出錯的題目", t3)))
    bot.answer_from_web = real_web
    asyncio.run(bot.on_message(make(4002, "下一題", t3)))
    check("出錯後這串沒有卡住，下一題照樣回答", [a[2] for a in answers] == ["下一題"], [a[2] for a in answers])
    check("出錯時學生有看到 ERROR_MSG", bot.ERROR_MSG in out)


if __name__ == "__main__":
    test_pure()
    test_handle_message()
    print()
    if FAILED:
        print(f"失敗 {len(FAILED)} 項")
        sys.exit(1)
    print("全部通過")
