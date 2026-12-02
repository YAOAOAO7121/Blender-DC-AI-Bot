"""
檢查本地模型的 context 長度控制（P1-6）

不用開 Discord、不花 Gemini 額度：
  python -X utf8 tests/test_context.py

1. 估算與裁切（需要 .env 才能 import bot／llm，不呼叫模型）：
   10 輪長對話 → 先裁最舊的對話；連對話都裁光還太長才拿掉第 2 段課程資料；語氣檔和這次的問題絕不裁
2. 實測（這台電腦的 Ollama 有開才跑，免費）：同樣的 10 輪長對話送給本地模型，
   Ollama 回報的 prompt token 數不能超過 num_ctx - 700，也確認估算偏保守（估計 ≥ 實際）
"""
import asyncio
import os
import random
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

FAILED = []


def check(name, cond, detail=""):
    print(("✅ " if cond else "❌ ") + name + (f"\n   {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


ANSWER = ("布林運算要先選主物件，加 Boolean 修改器，Operation 選 Difference，Object 選刀具物件。"
          "記得刀具要比主物件大一點，套用前先確認法線方向，套用後把刀具隱藏或刪掉。") * 13   # 約 1900 字
QUESTION = "那我套用之後邊緣出現奇怪的黑色陰影，要怎麼修？"


def long_conversation(rounds=10):
    msgs = []
    for i in range(rounds):
        msgs.append({"role": "user", "content": f"第 {i + 1} 個問題：布林運算挖洞之後怎麼處理？" * 3})
        msgs.append({"role": "assistant", "content": ANSWER})
    msgs.append({"role": "user", "content": QUESTION})
    return msgs


def fake_hits(Chunk, n, chars):
    return [(10 - i, Chunk(source=f"06_修改器_{i}.md", title=f"修改器 › 布林運算 {i}",
                           text=("布林修改器的說明文字，" * (chars // 10))[:chars], versions=("5.0",),
                           status="source_checked", license="CC-BY-SA 4.0", attribution="Blender Manual"))
            for i in range(n)]


def test_offline():
    print("── 估算與裁切 ──")
    import bot
    import llm
    from knowledge import Chunk

    check("中文一個字約 1 token、英文 3 個字元 1 token",
          llm.estimate_tokens("布林運算") >= 4 and llm.estimate_tokens("a" * 30) >= 10)
    system = bot.system_prompt(local=True)
    budget = llm.prompt_budget(llm.LOCAL_NUM_PREDICT)
    print(f"   語氣檔＋規則 約 {llm.estimate_tokens(system)} tokens；prompt 上限 {budget}（num_ctx {llm.LOCAL_CTX}）")

    conv = long_conversation(10)
    recent = conv[-6:]
    print(f"   10 輪長對話取最近 6 則：估計 {llm.estimate_prompt(system, recent)} tokens")
    fitted = llm.fit_history(system, recent, llm.LOCAL_NUM_PREDICT)
    check("裁完不超過上限", llm.estimate_prompt(system, fitted) <= budget,
          f"估計 {llm.estimate_prompt(system, fitted)}")
    check("最後一則（這次的問題）沒被裁", fitted[-1] is recent[-1])
    check("裁掉的是最舊的對話（剩下的是最近的連續幾則）", recent[-len(fitted):] == fitted)
    check("裁完從學生的話開始", fitted[0]["role"] == "user")
    short = [{"role": "user", "content": "布林運算怎麼用"}]
    check("短對話不裁", llm.fit_history(system, short, llm.LOCAL_NUM_PREDICT) == short)

    # 課程資料：兩段都短 → 都留；第 2 段讓「只剩這次的問題」也放不下 → 拿掉第 2 段
    small = fake_hits(Chunk, 2, 600)
    msgs = bot.local_kb_messages(conv, small, QUESTION, system)
    check("資料不長 → 兩段都留（裁對話就夠了）", "[資料2]" in msgs[-1]["content"])
    big = fake_hits(Chunk, 2, 1700)
    msgs = bot.local_kb_messages(conv, big, QUESTION, system)
    check("只剩這次的問題還放不下 → 拿掉第 2 段資料", "[資料2]" not in msgs[-1]["content"]
          and "[資料1]" in msgs[-1]["content"] and QUESTION in msgs[-1]["content"])
    check("拿掉第 2 段後放得下", llm.fits_local(system, msgs[-1:]), llm.estimate_prompt(system, msgs[-1:]))
    return bot, llm, Chunk, system


def test_live(bot, llm, Chunk, system):
    print("── 實測本地模型（Ollama）──")
    ok, _ = asyncio.run(llm.local_available())
    if not ok:
        print(f"   （Ollama 沒開或沒有 {llm.LOCAL_MODEL}，略過實測）")
        return
    # 系統提示前面加一段亂數，避免命中 Ollama 的快取（命中時回報的 token 數只算新的部分，會偏小）
    nonce = f"（測試編號 {random.randint(10**8, 10**9)}）\n"
    msgs = bot.local_kb_messages(long_conversation(10), fake_hits(Chunk, 2, 1000), QUESTION, system)
    asyncio.run(llm.local_chat(nonce + system, msgs, timeout=180))
    used, est = llm.last_usage.get("prompt"), llm.last_usage.get("estimate")
    limit = llm.LOCAL_CTX - llm.LOCAL_NUM_PREDICT
    print(f"   Ollama 回報 prompt {used} tokens，估計 {est}，上限 num_ctx - 700 = {limit}")
    check("10 輪長對話：prompt token 數不超過 num_ctx - 700", used is not None and used <= limit, used)
    check("估算偏保守（估計 ≥ 實際），裁切才不會不夠", used is not None and est >= used, f"估計 {est}，實際 {used}")


if __name__ == "__main__":
    if not os.path.exists(os.path.join(ROOT, ".env")):
        print("（沒有 .env，無法 import bot，略過）")
        sys.exit(0)
    loaded = test_offline()
    test_live(*loaded)
    print()
    if FAILED:
        print(f"失敗 {len(FAILED)} 項")
        sys.exit(1)
    print("全部通過")
