"""
紀錄檔設定：主控台照常顯示，同時寫進 logs/bot.log（自動重啟後之前的紀錄還在）

- logs/bot.log 超過 5MB 就換新檔，最多留 5 份舊的（bot.log.1 ~ bot.log.5）
- 機器人自己的訊息（bot、bot.llm、bot.web…）記 INFO 以上；
  其他套件（discord、httpx、google-genai…）只記 WARNING 以上，免得每個連線都記一筆

只有正式啟動（bot.py 的 __main__）才呼叫 setup()；測試腳本 import bot 時不會寫 log 檔。
"""
import logging
import logging.handlers
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE, "logs")
LOG_FILE = os.path.join(LOG_DIR, "bot.log")


def setup(log_file=LOG_FILE, max_bytes=5 * 1024 * 1024, backups=5, console=True):
    root = logging.getLogger()
    if getattr(root, "_blender_bot_setup", False):   # 重複呼叫不要重複加 handler（否則每行印兩次）
        return
    root.setLevel(logging.WARNING)
    logging.getLogger("bot").setLevel(logging.INFO)

    if console:   # 測試時可以關掉，只寫檔
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%H:%M:%S"))
        root.addHandler(stream)

    try:
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        file = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
        file.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s｜%(message)s"))
        root.addHandler(file)
    except OSError as e:   # 寫不了檔（權限、磁碟滿）也要讓機器人照常跑
        logging.getLogger("bot").warning(f"⚠️ 紀錄檔 {log_file} 開不了，只顯示在主控台：{e}")
    root._blender_bot_setup = True
