import database.UserDB as dbimp
import Instagram.upload as aaaa
import X.login as x
import threads.login as thhh
import time
import campaign as campp
import json
import logging
import pinterst.login as pin
import Drive.dep as dpp
import youtube.login as you
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from psycopg2 import sql
from psycopg2.extras import execute_values
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)
from database.UserDB import pool_read, pool_write
messagelimit = 50
commentlimit = 15

@contextmanager
def get_conn_write():
    conn = pool_write.getconn()
    try:
        yield conn
        conn.commit()
    except Exception:
        logger.exception("write transaction failed, rolling back")
        conn.rollback()
        raise
    finally:
        pool_write.putconn(conn)

@contextmanager
def get_conn_read():
    conn = pool_read.getconn()
    try:
        yield conn
        conn.commit()
    except Exception:
        logger.exception("read transaction failed, rolling back")
        conn.rollback()
        raise
    finally:
        pool_read.putconn(conn)
        
def _rows_as_lists(cur, rows):    # get the fetchall result which is the list of tuples . [('18087452588331119', 'hi', 'new')]
    cols = [d[0] for d in cur.description]
    return [[r[c] for c in cols] if isinstance(r, dict) else list(r) for r in rows] # give the dictory with values in the list . {'18087452588331119': ['18087452588331119', 'hi', 'new']}

def is_valid_iso_format(value: str) -> bool:
    if not isinstance(value, str):
        logger.warning("time value is not a string: %r", value)
        return False
    try:
        datetime.fromisoformat(value)
        return True
    except ValueError:
        logger.warning("time value is not valid iso format: %r", value)
        return False

def _delete_by(table, column, value):
    query = sql.SQL("DELETE FROM {} WHERE {} = %s").format(sql.Identifier(table), sql.Identifier(column))
    with get_conn_write() as conn, conn.cursor() as cur:
        cur.execute(query, (value,))

def inert_workflow(id_, message, comment):
    now = (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()
    if len(message) < messagelimit and len(comment) < commentlimit :
        with get_conn_write() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO workflow ( id , comment , message, time) values (%s,%s,%s,%s) ", (id_, comment, message, now))
    else:
        logger.warning("workflow %s not inserted, message or comment too long", id_)

def get_workflows(ids):
    if not ids:
        return {}
    with get_conn_read() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, comment, message FROM workflow WHERE id = ANY(%s)",(list(ids),),)
        rows = _rows_as_lists(cur, cur.fetchall())
    return {row[0]: row for row in rows}

def workflow_data_change(id_, message, comment):
    if message is None or comment is None:
        logger.error("workflow_data_change %s called without message or comment", id_)
        raise ValueError("message and comment are required")
    if len(message) >= messagelimit or len(comment) >= commentlimit:
        logger.error("workflow_data_change %s rejected, message or comment too long", id_)
        raise ValueError("message or comment too long")
    run_at = datetime.now(timezone.utc) + timedelta(days=10)
    query = ( "INSERT INTO workflow (id, comment, message, time) VALUES (%s, %s, %s, %s)  ON CONFLICT (id) DO UPDATE  SET message = EXCLUDED.message, comment = EXCLUDED.comment" )
    with get_conn_write() as conn, conn.cursor() as cur:
        cur.execute(query, (id_, comment, message, run_at))

def workflow_10_days(cutoff):
    with get_conn_read() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM workflow WHERE time < %s", (cutoff,))
        return _rows_as_lists(cur, cur.fetchall())             # [[id], [id], ...]

def delete_by_10days(row_id):
    _delete_by("workflow", "id", row_id)

def workflow_data(id_):
    with get_conn_read() as conn, conn.cursor() as cur:
        cur.execute("SELECT message, comment FROM workflow WHERE id = %s", (id_,))   # for the whatsapp theres no comment but for the gmail comment is the subject
        return _rows_as_lists(cur, cur.fetchall())             # [[message, comment], ...]

def insert_time(user_id, container_id, scheduled_time, access_token):    # time should be give in the isoformat iniitally as argument
    scheduled_time = scheduled_time.isoformat()
    if not is_valid_iso_format(scheduled_time):
        logger.error("insert_time skipped for user %s container %s", user_id, container_id)
        return
    with get_conn_write() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO schedule (user_id, container_id, time, type , access_token) VALUES (%s, %s, %s, %s, %s)", (user_id, container_id, scheduled_time, "container", access_token))

def insert_post(user_id, scheduled_time, access_token, typeee, text1, text2, text3, media_id):    # time should be give in the isoformat iniitally as argument
    scheduled_time = scheduled_time.isoformat()
    if not is_valid_iso_format(scheduled_time):
        logger.error("insert_post skipped for user %s type %s", user_id, typeee)
        return
    with get_conn_write() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO schedule (user_id, time, access_token , type , text1 , text2 , text3 ,media_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", (user_id, scheduled_time, access_token, typeee, text1, text2, text3, media_id))

def insert_posts_bulk(posts):
    rows = [p for p in posts if is_valid_iso_format(p[1])]
    if len(rows) != len(posts):
        logger.warning("insert_posts_bulk dropped %s of %s posts with invalid time", len(posts) - len(rows), len(posts))
    if not rows:
        return
    with get_conn_write() as conn, conn.cursor() as cur:
        execute_values(cur, "INSERT INTO schedule (user_id, time, access_token, type, text1, text2, text3, media_id) VALUES %s", rows,)

def insert__story(user_id, scheduled_time, access_token, media_id, hour, typee):    # time should be give in the isoformat iniitally as argument
    scheduled_time = scheduled_time.isoformat()
    if not is_valid_iso_format(scheduled_time):
        logger.error("insert__story skipped for user %s type %s", user_id, typee)
        return
    with get_conn_write() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO schedule (user_id, time, access_token, type,media_id,hour) VALUES (%s, %s, %s, %s, %s, %s)", (user_id, scheduled_time, access_token, typee, media_id, hour))

def insert__story1(user_id, scheduled_time, access_token, media_id, typee):    # time should be give in the isoformat iniitally as argument
    scheduled_time = scheduled_time.isoformat()
    if not is_valid_iso_format(scheduled_time):
        logger.error("insert__story1 skipped for user %s type %s", user_id, typee)
        return
    with get_conn_write() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO schedule (user_id, time, access_token, type,media_id) VALUES (%s, %s, %s, %s, %s)", (user_id, scheduled_time, access_token, typee, media_id))

def get_containers_due(now):
    with get_conn_read() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, container_id, access_token, user_id, type, media_id, hour, text1, text2, text3 FROM schedule WHERE time < %s AND taken = %s", (now, 0))
        return _rows_as_lists(cur, cur.fetchall())

def get_failed_one(now):
    with get_conn_read() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, container_id, access_token, user_id, type, media_id, hour, text1, text2, text3 FROM schedule WHERE time < %s AND taken = %s", (now, 1))
        return _rows_as_lists(cur, cur.fetchall())

def update_container_schedule(container_id, sctime):
    if not is_valid_iso_format(sctime):
        logger.error("update_container_schedule skipped for container %s", container_id)
        return
    with get_conn_write() as conn, conn.cursor() as cur:
        cur.execute("UPDATE schedule SET time = %s WHERE container_id = %s", (sctime, container_id))

def delete_by_id(row_id):
    _delete_by("schedule", "id", row_id)

def set_taken_to(ids):
    if not ids:
        return 0
    with get_conn_write() as conn, conn.cursor() as cur:
        cur.execute("UPDATE schedule SET taken = 1 WHERE id = ANY(%s)", (list(ids),))
        return cur.rowcount

def reschedule_failed(row_id, minutes=5):
    try:
        new_time = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
        with get_conn_write() as conn, conn.cursor() as cur:
            cur.execute("UPDATE schedule SET taken = 0, time = %s WHERE id = %s", (new_time, row_id))
        logger.info("row %s rescheduled for %s minutes later", row_id, minutes)
    except Exception:
        logging.exception("could not reschedule row %s", row_id)

if __name__ == "__main__":
    while True:
        now = datetime.now(timezone.utc).isoformat()
        try:
            due = get_containers_due(now)
            fail = get_failed_one(now)                    
            seen = {row[0] for row in due}
            due.extend(row for row in fail if row[0] not in seen)    # no row can be processed twice
            set_taken_to([row[0] for row in due])
        except Exception:
            logging.exception("could not claim due rows")
            time.sleep(5)
            continue
        for row_id, container_id, access_tok, username_id, typess, media_id, hourss, text1, text2, text3 in due:
            try:
                if typess == "container":
                    rows = dbimp.select_rows("instagram", select="access_token,token_expire" ,filters={"account_id": username_id})
                    if not rows :
                        logger.error(f"unable to get the acces token by the accountid {username_id} (row {row_id}, type {typess})")
                        continue
                    if rows[0]["token_expire"] > (datetime.now(timezone.utc)+ timedelta(minutes=3)).isoformat() :
                        access_token = rows[0]["access_token"]
                    else :
                        access_token = aaaa.access_tokenvali(username_id,None)
                    aaaa.publish_container(user_id=username_id, access_token=access_tok, creation_id=container_id)
                elif typess == "Story_later":
                    user_id = access_tok
                    rows = dbimp.select_rows("instagram", select="access_token,token_expire" ,filters={"account_id": username_id})
                    if not rows :
                        logger.error(f"unable to get the acces token by the accountid {username_id} (row {row_id}, type {typess})")
                        continue
                    if rows[0]["token_expire"] > (datetime.now(timezone.utc)+ timedelta(minutes=3)).isoformat() :
                        access_token = rows[0]["access_token"]
                    else :
                        access_token = aaaa.access_tokenvali(username_id,None)
                    if not access_token:
                        logger.error("row %s (%s) no valid access token for account %s", row_id, typess, username_id)
                        reschedule_failed(row_id)
                        continue
                    aaaa.post_story(now,user_id, access_token, username_id, 0, media_id, text1, True, text2)
                elif typess == "Photo_later":
                    comment, message , user_id = access_tok.split(",1234,+++x")
                    rows = dbimp.select_rows("instagram", select="access_token,token_expire" ,filters={"account_id": username_id})
                    if not rows :
                        logger.error(f"unable to get the acces token by the accountid {username_id} (row {row_id}, type {typess})")
                        continue
                    if rows[0]["token_expire"] > (datetime.now(timezone.utc)+ timedelta(minutes=3)).isoformat() :
                        access_token = rows[0]["access_token"]
                    else :
                        access_token = aaaa.access_tokenvali(username_id,None)
                    if not access_token:
                        logger.error("row %s (%s) no valid access token for account %s", row_id, typess, username_id)
                        reschedule_failed(row_id)
                        continue
                    aaaa.post_photo(now, user_id, access_token, username_id, media_id, text3, 0, True ,comment , message)
                elif typess in ("Reel_later", "Video_later"):
                    comment, message , user_id = access_tok.split(",1234,+++x")
                    rows = dbimp.select_rows("instagram", select="access_token,token_expire" ,filters={"account_id": username_id})
                    if not rows :
                        logger.error(f"unable to get the acces token by the accountid {username_id} (row {row_id}, type {typess})")
                        continue
                    if rows[0]["token_expire"] > (datetime.now(timezone.utc)+ timedelta(minutes=3)).isoformat() :
                        access_token = rows[0]["access_token"]
                    else :
                        access_token = aaaa.access_tokenvali(username_id,None)
                    if not access_token:
                        logger.error("row %s (%s) no valid access token for account %s", row_id, typess, username_id)
                        reschedule_failed(row_id)
                        continue
                    cover_url, media_duration = text2.rsplit(",", 1)
                    aaaa.post_video(now , user_id, access_token, username_id, media_id, 0, text3, text1, cover_url, True, media_duration,comment , message)
                elif typess == "Carousel_later":
                    comment, message , user_id = access_tok.split(",1234,+++x")
                    rows = dbimp.select_rows("instagram", select="access_token,token_expire" ,filters={"account_id": username_id})
                    if not rows :
                        logger.error(f"unable to get the acces token by the accountid {username_id} (row {row_id}, type {typess})")
                        continue
                    if rows[0]["token_expire"] > (datetime.now(timezone.utc)+ timedelta(minutes=3)).isoformat() :
                        access_token = rows[0]["access_token"]
                    else :
                        access_token = aaaa.access_tokenvali(username_id,None)
                    if not access_token:
                        logger.error("row %s (%s) no valid access token for account %s", row_id, typess, username_id)
                        reschedule_failed(row_id)
                        continue
                    combi = json.loads(text2)
                    if len(combi) % 2 != 0:
                        logging.warning("row %s has malformed carousel data", row_id)
                        reschedule_failed(row_id)
                        continue
                    lengthof = len(combi) // 2
                    media_size = combi[:lengthof]
                    media_duration = combi[lengthof:]
                    aaaa.post_carousel(now, user_id, access_token, username_id, media_size, media_duration, media_id, text1, text3, True,comment , message)
                elif typess == "container1":
                    access_token = thhh.tokenmultiple( username_id)
                    thhh.publish_threads_container_sc(user_id=username_id, access_token=access_tok, creation_id=container_id)
                elif typess == "carousal_later1":
                    access_token = thhh.tokenmultiple( username_id)
                    comment, message = text1.split(",1234,+++x")
                    thhh.process_threads_carousel(access_token, username_id, media_id, text3, True, now, comment, message, text2)
                elif typess == "photo_later1":
                    access_token = thhh.tokenmultiple( username_id)
                    comment, message = text1.split(",1234,+++x")
                    thhh.process_threads_text_posts(access_token, username_id, True, now, text3, comment, message, text2, "photo", image_url=media_id)
                elif typess == "text_later1":
                    access_token = thhh.tokenmultiple( username_id)
                    comment, message = text1.split(",1234,+++x")
                    thhh.process_threads_text_posts(access_token, username_id, True, now, text3, comment, message, text2, "text")
                elif typess == "video_later1":
                    access_token = thhh.tokenmultiple( username_id)
                    comment, message = text1.split(",1234,+++x")
                    thhh.process_threads_text_posts(access_token, username_id, True, now, text3, comment, message, text2, "video", video_url=media_id)
                elif typess == "story":
                    content = aaaa.story_schedule(username_id, hourss, media_id, access_tok)
                    dpp.append_to_file(user_id=username_id, platform="Instagram", filename="reachanalysis.txt", data_to_append=content)
                elif typess in ("photo", "carousel", "video"):
                    content = aaaa.get_media_analytics(username_id, media_id, access_tok)
                    dpp.append_to_file(user_id=username_id, platform="Instagram", filename="postanalysis.txt", data_to_append=content)
                elif typess in ("text1", "photo1", "video1", "carousel1"):
                    content = thhh.get_thread_metrics_csv(username_id, media_id, access_tok)
                    dpp.append_to_file(user_id=username_id, platform="Threads", filename="postanalysis.txt", data_to_append=content)
                elif typess == "shorts":
                    content = you.shorts_schedule(username_id, media_id, access_tok)
                    dpp.append_to_file(user_id=username_id, platform="Youtube", filename="postanalysis.txt", data_to_append=content)
                elif typess in ("tweet", "photo_tweet", "video_tweet"):
                    content = x.get_tweet_metrics(username_id, media_id, access_tok)
                    dpp.append_to_file(user_id=username_id, platform="X", filename="postanalysis.txt", data_to_append=content)
                elif typess in ("tweet_later", "photo_tweet_later", "video_tweet_later"):
                    x.post_later(typess, username_id, text1)
                elif typess in ("pin_photo", "pin_video"):
                    content = pin.get_pinterest_pin_analytics_csv(username_id, media_id, access_tok)
                    dpp.append_to_file(user_id=username_id, platform="Pinterst", filename="postanalysis.txt", data_to_append=content)
                elif typess == "Shorts_later":
                    you.post_later(username_id, media_id, text1, text2, text3)
                elif typess == "Pin_photo_later":
                    pin.post_late(username_id, text1, text2, text3, "photo", media_id)
                elif typess == "Pin_video_later":
                    pin.post_late(username_id, text1, text2, text3, "video", media_id)
                elif typess == "email_later":
                    text1, reply, subject = text1.split(",1234,+++x")
                    campp.upload_lategmail(username_id, text1, text2, text3, media_id, reply, subject)
                elif typess == "message_later":
                    text1, reply, subject = text1.split(",1234,+++x")
                    campp.upload_latewhat(username_id, text1, text2, text3, media_id, reply, subject)
                else:
                    logging.warning("row %s has unknown type %r, rescheduled", row_id, typess)
                    reschedule_failed(row_id)
                    continue
                delete_by_id(row_id)
                logger.info("row %s (%s) processed and deleted for account %s", row_id, typess, username_id)
            except Exception:
                logging.exception("row %s (%s) for account %s failed, will be retried after 5 min", row_id, typess, username_id)
                reschedule_failed(row_id)
        try:
            rows = workflow_10_days(now)
            for (row_id,) in rows:
                delete_by_10days(row_id)
        except Exception:
            logging.exception("workflow cleanup failed")
        time.sleep(5)