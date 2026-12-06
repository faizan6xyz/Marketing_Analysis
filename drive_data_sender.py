import time 
import Drive.dep as dp
import logging
import os
INTERVAL = 5 * 60  
logger = logging.getLogger("drive_api")

def my_task(path="drive_data.txt"):
    tmp = path + ".tmp"
    stats = {"total": 0, "ok": 0, "failed": 0, "malformed": 0}
    try:
        with open(path, "r") as src, open(tmp, "w") as dst:
            for line in src:                      # streams, one line in memory
                line = line.strip()
                if not line:
                    continue
                stats["total"] += 1
                try:
                    user_id, platform, send_id = line.split(",..,")
                    is_gmail = int(platform) != 0
                except ValueError:
                    stats["malformed"] += 1
                    logger.error(f"malformed line: {line!r}")
                    continue
                channel, field = ("gmail", "email") if is_gmail else ("whatsapp", "phone_no")
                try:
                    ok = dp.mark_status_done(user_id, channel, "campains.txt",send_id, "recieve_time", field)
                except Exception:
                    logger.exception(f"mark_status_done crashed user_id: {user_id}, sender_id: {send_id}")
                    ok = False
                if ok:
                    stats["ok"] += 1
                    dst.write(line + "\n")
                else:
                    stats["failed"] += 1
                    logger.error(f"unable to add the data into the drive user_id: {user_id}, sender_id: {send_id}")
        os.replace(tmp, path) # using temp file becausing in case wirting got fucked then also the data will be safe and isolated
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return stats

if __name__ == "__main__":
    while True :
        my_task()
        time.sleep(INTERVAL)