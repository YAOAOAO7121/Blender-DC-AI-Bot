"""
檢查老師接手與 🔇 靜音（P0-3 第 1、2 點）

不用開 Discord、不花 Gemini 額度：
  python -X utf8 tests/test_mute.py

1. conversation.mute_change 的規則表（不需要 .env）
2. 用假訊息跑 bot.on_message 的入口判斷：誰的訊息會被回答、老師發言後串會不會靜音
   （需要 .env 才能 import bot；靜音紀錄寫到暫存資料夾，不會動到真的 muted_threads.json）
"""
import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from conversation import mute_change

FAILED = []


def check(name, cond, detail=""):
    print(("✅ " if cond else "❌ ") + name + (f"\n   {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def test_rules():
    print("── 靜音規則 ──")
    by_reaction = {"reason": "reaction"}
    by_teacher = {"reason": "teacher"}
    cases = [
        # (說明, added, staff, asker, 目前狀態, 預期)
        ("提問者按下 → 靜音", True, False, True, None, "mute"),
        ("老師按下 → 靜音", True, True, False, None, "mute"),
        ("其他同學按下 → 不理", True, False, False, None, None),
        ("已經靜音再按 → 不變", True, True, False, by_teacher, None),
        ("提問者取消自己的靜音 → 解除", False, False, True, by_reaction, "unmute"),
        ("提問者取消，但串是老師接手 → 不解除", False, False, True, by_teacher, None),
        ("老師取消 → 解除老師接手", False, True, False, by_teacher, "unmute"),
        ("其他同學取消 → 不理", False, False, False, by_reaction, None),
        ("沒靜音時取消 → 不理", False, True, False, None, None),
    ]
    for name, added, staff, asker, cur, want in cases:
        got = mute_change(added, staff, asker, cur)
        check(name, got == want, f"預期 {want}，實際 {got}")


def test_on_message():
    print("── on_message 入口判斷 ──")
    if not os.path.exists(os.path.join(ROOT, ".env")):
        print("（沒有 .env，略過這部分）")
        return
    import discord
    import bot
    import monitor
    # 統計寫到暫存資料夾，不要算進老師電腦真正的 daily_stats.json
    monitor.stats = monitor.DailyStats(os.path.join(tempfile.mkdtemp(), "daily_stats.json"))
    import feedback

    ASK, BOT, TEACHER, ADMIN, STUDENT, OTHER = 100, 999, 1, 2, 3, 4
    bot.ASK_CHANNEL_ID = ASK
    bot.REVIEW_CHANNEL_ID = 0
    bot.REVIEWER_IDS = {TEACHER}
    bot.BLEND_CHECK = False
    bot.VISION = False
    bot.bot._connection.user = SimpleNamespace(id=BOT, bot=True)
    tmp = tempfile.mkdtemp()
    bot.muted = feedback.JsonIndex(os.path.join(tmp, "muted_threads.json"))

    bot.merger.wait = 0   # 不等合併，測試才不會每則等 4 秒
    answered = []

    async def fake_answer(message, in_ask, state):   # 走到「要回答」那一步就記下來，不真的回答
        answered.append(message)

    bot.answer_message = fake_answer
    next_id = [5000]

    class FakeThread(discord.Thread):
        def __init__(self, id_, parent_id):
            self.id, self.parent_id, self.name = id_, parent_id, f"串{id_}"

    class FakeChannel:
        id = ASK

    class FakeMember(SimpleNamespace):
        def __str__(self):
            return f"user{self.id}"

    def author(uid, manage=False):
        perms = SimpleNamespace(manage_guild=manage, administrator=False)
        return FakeMember(id=uid, bot=False, guild_permissions=perms)

    def message(channel, who, content, mention_bot=False):
        next_id[0] += 1
        return SimpleNamespace(
            id=next_id[0], author=who, channel=channel, content=content, attachments=[], stickers=[],
            reference=None, guild=SimpleNamespace(id=1), raw_mentions=[BOT] if mention_bot else [])

    def answers(msg):
        answered.clear()
        asyncio.run(bot.handle_message(msg, bot.new_state()))
        return bool(answered)

    teacher, admin_, student, other = author(TEACHER), author(ADMIN, manage=True), author(STUDENT), author(OTHER)
    ask = FakeChannel()
    t1, t2, t3 = FakeThread(201, ASK), FakeThread(202, ASK), FakeThread(203, ASK)

    check("學生在提問頻道發問 → 開串回答", answers(message(ask, student, "布林運算怎麼用")))
    check("老師在提問頻道發公告 → 不回答", not answers(message(ask, teacher, "明天停課")))
    check("有管理伺服器權限的人發公告 → 不回答", not answers(message(ask, admin_, "公告")))
    check("老師 @機器人 → 回答", answers(message(ask, teacher, "<@999> 布林運算怎麼用", mention_bot=True)))

    check("學生在串裡追問 → 回答", answers(message(t1, student, "那第二步呢")))
    check("老師在串裡補充 → 不回答", not answers(message(t1, teacher, "這裡要先套用縮放")))
    check("老師發言後串被標成老師接手", (bot.muted.get(t1.id) or {}).get("reason") == "teacher")
    check("老師接手後學生再問 → 不回答", not answers(message(t1, student, "還是不行")))
    check("老師接手後其他同學問 → 不回答", not answers(message(t1, other, "我也是")))
    check("老師在靜音串裡 @機器人 → 回答一次", answers(message(t1, teacher, "<@999> 幫他整理", mention_bot=True)))
    check("老師 @機器人 不會改掉老師接手的紀錄", (bot.muted.get(t1.id) or {}).get("reason") == "teacher")

    bot.muted.set(t2.id, {"reason": "reaction"})
    check("按過 🔇 的串 → 學生發問不回答", not answers(message(t2, student, "請問")))
    bot.muted.pop(t2.id)
    check("取消 🔇 後 → 恢復回答", answers(message(t2, student, "請問")))

    check("老師 @機器人 時沒有把串標成靜音", answers(message(t3, teacher, "<@999> 示範", mention_bot=True))
          and bot.muted.get(t3.id) is None)
    check("不是提問頻道的討論串 → 不回答", not answers(message(FakeThread(301, 555), student, "請問")))
    check("靜音紀錄寫在暫存資料夾", os.path.exists(os.path.join(tmp, "muted_threads.json")))


if __name__ == "__main__":
    test_rules()
    test_on_message()
    print()
    if FAILED:
        print(f"失敗 {len(FAILED)} 項")
        sys.exit(1)
    print("全部通過")
