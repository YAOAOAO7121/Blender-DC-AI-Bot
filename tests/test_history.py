"""
檢查討論串對話紀錄的整理（P0-1：超過 30 則後會回答舊問題）

不用開 Discord、不花 Gemini 額度、不需要 .env：
  python -X utf8 tests/test_history.py

用假訊息模擬一個很長的討論串（機器人拆成多則的回答、🔎 狀態訊息、截圖訊息），
照 bot.build_history 的方式「從最新往回抓 30 則」，檢查：
  - 最後一則 user 是最新那句
  - 第一則是開串問題
  - 角色交替正確
"""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from conversation import assemble_history, recent_messages

BOT_ID = 999
STUDENT_ID = 1
FAILED = []


def msg(id_, author_id, content=""):
    return SimpleNamespace(id=id_, author=SimpleNamespace(id=author_id), content=content)


def check(name, cond, detail=""):
    print(("✅ " if cond else "❌ ") + name + (f"\n   {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def alternates(history):
    return all(a["role"] != b["role"] for a, b in zip(history, history[1:]))


def build_thread():
    """開串訊息 + 40 則討論串訊息（由舊到新），回傳 (starter, 討論串訊息, 截圖描述)"""
    starter = msg(1000, STUDENT_ID, "開串問題：布林運算怎麼用？")
    thread, notes = [], {}
    next_id = 1001

    def add(author, content=""):
        nonlocal next_id
        m = msg(next_id, author, content)
        next_id += 1
        thread.append(m)
        return m

    # 第 1 輪：機器人直接回答開串問題（拆成 3 則，最後一則有附註小字）
    add(BOT_ID, "布林運算在修改器裡～")
    add(BOT_ID, "選 Difference 就能挖洞")
    add(BOT_ID, "記得套用修改器\n-# 📚 參考課程資料：06_修改器")
    q = 2
    while len(thread) < 39:
        if q == 4:   # 這一輪是只傳截圖、沒打字
            shot = add(STUDENT_ID, "")
            notes[str(shot.id)] = f"第{q}題（截圖描述：模型變粉紅色）"
        else:
            add(STUDENT_ID, f"第{q}題")
        add(BOT_ID, "🔎 課程資料裡沒有這題，我上網查一下～")
        add(BOT_ID, f"第{q}題的答案（上）")
        add(BOT_ID, f"第{q}題的答案（下）\n-# 📚 網路整理")
        q += 1
    latest = add(STUDENT_ID, f"第{q}題（最新）")
    return starter, thread, notes, latest


def main():
    starter, thread, notes, latest = build_thread()
    check(f"假討論串有 {len(thread)} 則（> 30）", len(thread) >= 40)

    # Discord 的 history(limit=30) 不給 after：從最新往回 30 則
    fetched = list(reversed(thread))[:30]
    h = assemble_history(recent_messages(fetched, latest), BOT_ID, notes, starter)
    users = [m for m in h if m["role"] == "user"]
    check("最後一則是 user", h[-1]["role"] == "user")
    check("最後一則 user 是最新那句", users[-1]["content"] == latest.content, users[-1]["content"])
    check("第一則是開串問題", h[0]["role"] == "user" and h[0]["content"].startswith(starter.content),
          h[0]["content"])
    check("角色交替正確", alternates(h), [m["role"] for m in h])
    check("🔎 狀態訊息沒有進對話", not any("🔎" in m["content"] for m in h))
    check("附註小字被去掉", not any("-# " in m["content"] for m in h))
    check("機器人拆成多則的回答合併成一則",
          any(m["content"] == f"第{latest_q(latest) - 1}題的答案（上）\n第{latest_q(latest) - 1}題的答案（下）"
              for m in h if m["role"] == "assistant"))

    # 截圖訊息在 30 則範圍內時，用截圖描述取代空白內容
    fetched_all = list(reversed(thread))
    h_all = assemble_history(recent_messages(fetched_all, latest), BOT_ID, notes, starter)
    check("截圖訊息用描述取代", any("模型變粉紅色" in m["content"] for m in h_all))
    check("完整串也角色交替", alternates(h_all))

    # history 沒抓到觸發的那則（例如 Discord 還沒同步）→ 自己補在最後
    h2 = assemble_history(recent_messages(fetched[1:], latest), BOT_ID, notes, starter)
    check("沒抓到觸發訊息也會補在最後", h2[-1]["content"] == latest.content)

    # 抓的時候已經有更新的訊息 → 這次只回答觸發的那則
    newer = msg(latest.id + 1, STUDENT_ID, "更新的一句")
    h3 = assemble_history(recent_messages([newer] + fetched, latest), BOT_ID, notes, starter)
    check("比觸發訊息新的訊息不放進這次", h3[-1]["content"] == latest.content)

    # 學生的問題剛好以「收到QQ」開頭 → 不能被當成機器人的狀態訊息丟掉
    tricky = msg(latest.id + 1, STUDENT_ID, "收到QQ 可是還是不行")
    h4 = assemble_history(recent_messages([tricky] + fetched, tricky), BOT_ID, notes, starter)
    check("學生訊息不會被狀態訊息過濾掉", h4[-1]["content"].endswith(tricky.content), h4[-1]["content"])

    # 開串訊息被刪掉 → 從第一則 user 開始
    h5 = assemble_history(recent_messages(fetched, latest), BOT_ID, notes, None)
    check("沒有開串訊息時仍以 user 開頭", h5[0]["role"] == "user" and alternates(h5))

    # 對照：舊寫法（從最舊抓 30 則）會讀到舊問題，證明這支測試抓得到 P0-1
    old = assemble_history(thread[:30], BOT_ID, notes, starter)
    old_users = [m for m in old if m["role"] == "user"]
    check("對照：舊寫法最後一則 user 不是最新那句（確認測試有效）",
          old_users[-1]["content"] != latest.content)

    print()
    if FAILED:
        print(f"失敗 {len(FAILED)} 項")
        sys.exit(1)
    print("全部通過")


def latest_q(latest):
    return int(latest.content[1:latest.content.index("題")])


if __name__ == "__main__":
    main()
