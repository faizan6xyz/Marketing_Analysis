import os
import time
import logging
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import Drive.dep as dp
INTERVAL = 5 * 60
SEP = "12--4hd33"
logger = logging.getLogger("drive_api")

def _process(user_id, is_gmail, send_ids):
    channel, field = ("gmail", "email") if is_gmail else ("whatsapp", "phone_no")
    try:
        ok = dp.mark_status_done(user_id, channel, "campains.txt", send_ids, "recieve_time", field)
    except Exception:
        logger.exception(f"mark_status_done crashed user_id: {user_id}, sender_ids: {send_ids}")
        ok = False
    if not ok:
        logger.error(f"unable to add the data into the drive user_id: {user_id}, sender_ids: {send_ids}")
    return "ok" if ok else "failed"

def my_task_fast(path="drive_data.txt", workers=8):
    work = path + ".processing"
    bad = path + ".bad"
    stats = {"total": 0, "ok": 0, "failed": 0, "malformed": 0}
    if not os.path.exists(work):# Resume a crashed run, otherwise grab the current queue atomically
        if not os.path.exists(path):
            return stats
        os.replace(path, work)  # producers now write to a fresh `path`
    groups = defaultdict(list)# 1) Read + group: (user_id, platform) -> [send_ids]
    malformed_lines = []
    with open(work, "r") as src:
        for raw in src:
            line = raw.strip()
            if not line:
                continue                      # skip blanks, don't stop reading
            try:
                user_id, platform, send_id = line.split(SEP)
                int(platform)                 # validate now, not later
            except ValueError:
                logger.error(f"malformed line: {line!r}")
                malformed_lines.append(line)
                stats["malformed"] += 1
                continue
            groups[(user_id, platform)].append(send_id)
    failed_lines = []
    with ThreadPoolExecutor(max_workers=workers) as pool: # 2) Process each group once, in parallel
        futures = { pool.submit(_process, user_id, int(platform) != 0, send_ids): (user_id, platform, send_ids)   for (user_id, platform), send_ids in groups.items() }
        for fut in as_completed(futures):
            user_id, platform, send_ids = futures[fut]
            try:
                status = fut.result()
            except Exception:
                logger.exception(f"worker crashed user_id: {user_id}")
                status = "failed"
            stats["total"] += 1
            stats[status] += 1
            if status == "failed":
                failed_lines.extend(f"{user_id}{SEP}{platform}{SEP}{sid}" for sid in send_ids)
    if failed_lines:  # 3) Persist leftovers, then drop the work file
        with open(path, "a") as retry:        # retried next run
            retry.write("\n".join(failed_lines) + "\n")
    if malformed_lines:
        with open(bad, "a") as badf:          # parked, never retried
            badf.write("\n".join(malformed_lines) + "\n")
    os.remove(work)                           # only after everything is written
    return stats

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    while True:
        try:
            stats = my_task_fast()
            logger.info(f"run finished: {stats}")
        except Exception:
            logger.exception("run crashed, will retry next interval")
        time.sleep(INTERVAL)