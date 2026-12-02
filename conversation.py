"""
討論串對話整理（純函式，不連 Discord、不讀設定）

bot.py 從 Discord 抓訊息，交給這裡整理成給 AI 的對話紀錄。
抽出來是為了能用假訊息測試（tests/test_history.py），不用開機器人。
"""
import re

# 機器人自己的狀態訊息（不是回答），不放進對話紀錄
BOT_STATUS_PREFIXES = ("🔎", "🩺 收到", "收到QQ")


def assemble_history(msgs, bot_user_id, notes, starter=None):
    """把討論串的訊息整理成 [{"role", "content"}, ...]

    msgs：由舊到新排好的訊息（要有 .id、.author.id、.content），最後一則應該是這次要回答的那則
    bot_user_id：機器人自己的 user id，用來分辨 assistant / user
    notes：{訊息ID字串: 「文字＋截圖描述」}，有截圖描述的訊息用描述取代原文
    starter：開串的原始訊息（在提問頻道裡，不在討論串的 history 裡），補在最前面

    回傳的對話一定以 user 開頭、角色交替（連續同角色的訊息會合併）。"""
    history = []
    for msg in msgs:
        is_bot = msg.author.id == bot_user_id
        has_note = str(msg.id) in notes
        if not msg.content and not has_note:
            continue
        if is_bot and msg.content.startswith(BOT_STATUS_PREFIXES):
            continue
        role = "assistant" if is_bot else "user"
        content = re.sub(r"\n+-# .*$", "", msg.content, flags=re.M)   # 去掉附註小字
        if role == "user" and has_note:
            content = notes[str(msg.id)]
        if history and history[-1]["role"] == role:
            history[-1]["content"] += "\n" + content
        else:
            history.append({"role": role, "content": content})

    if starter is not None and all(m.id != starter.id for m in msgs):
        first = notes.get(str(starter.id), starter.content)
        if first:
            history.insert(0, {"role": "user", "content": first})
            if len(history) > 1 and history[1]["role"] == "user":
                history[0]["content"] += "\n" + history.pop(1)["content"]

    # 開頭是機器人的回答（例如開串訊息被刪掉）→ 丟掉，對話要從學生的問題開始
    while history and history[0]["role"] != "user":
        history.pop(0)
    return history


def mute_change(added, by_staff, by_asker, current):
    """有人對討論串按／取消靜音反應時要做什麼：回傳 "mute"、"unmute" 或 None

    added：True = 按下，False = 取消
    by_staff：按的人是老師或管理員；by_asker：按的人是開串的學生
    current：這個串目前的靜音紀錄（None = 沒靜音），有 "reason"："teacher"（老師接手）或 "reaction"

    - 老師或提問者按下 → 靜音
    - 老師取消 → 解除（包括老師接手的靜音）
    - 提問者取消 → 只能解除反應造成的靜音，不能解除老師接手
    - 其他同學按或取消 → 不理"""
    if added:
        return "mute" if (by_staff or by_asker) and current is None else None
    if current is None:
        return None
    if by_staff or (by_asker and current.get("reason") == "reaction"):
        return "unmute"
    return None


def recent_messages(fetched_newest_first, current):
    """把「從最新往回抓」的訊息轉成由舊到新，並確保 current 是最後一則

    - 比 current 新的訊息丟掉：它們會各自觸發一次回答，這次只回答 current
    - current 沒被抓到（例如 Discord 還沒同步）就自己補上，依 id 去重"""
    msgs = [m for m in reversed(list(fetched_newest_first)) if m.id < current.id]
    msgs.append(current)
    return msgs
