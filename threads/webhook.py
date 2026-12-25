import os
import hmac
import hashlib
import requests
from collections import OrderedDict
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify
import database.UserDB as dbimp
import threads.login as thhh
import Instagram.schedule_video as sccc
executor = ThreadPoolExecutor(max_workers=2)
app = Flask(__name__)
VERIFY_TOKEN = os.getenv("TH_VERIFY_TOKEN")
APP_SECRET = os.getenv("Threads_app_secrects")
TABLE = "threads"
app.secret_key = os.environ.get("FLASK_SECRET_KEY")
THREADS_API = "https://graph.threads.com/v1.0"
MAX_PROCESSED = 10000
processed = OrderedDict()
if not VERIFY_TOKEN or not APP_SECRET:
    raise RuntimeError("TH_VERIFY_TOKEN and Threads_app_secrects must be set")

@app.get("/health")
def health():
    return {"status": "ok"}, 200

@app.route("/comments/", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        return verify_webhook()
    if not verify_signature(request):
        return "Invalid signature", 403
    data = request.get_json(silent=True) or {}
    executor.submit(receive_webhook, data)
    return jsonify({"status": "ok"}), 200

def verify_webhook():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == VERIFY_TOKEN:
        return challenge, 200
    return "Forbidden", 403

def verify_signature(req):
    signature = req.headers.get("X-Hub-Signature-256", "")
    if not signature.startswith("sha256="):
        return False
    expected = hmac.new(APP_SECRET.encode(), req.get_data(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", signature)

def receive_webhook(data):
    try:
        for account_id, value in iter_reply_events(data):
            event = handle_comment_event(account_id, value)
            try:
                process_comment(event)
            except Exception:
                app.logger.exception("Failed on reply %s", event.get("comment_id"))
    except Exception:
        app.logger.exception("Failed to parse Threads webhook")

def iter_reply_events(data):
    if "entry" in data:
        for entry in data.get("entry", []):
            for change in entry.get("changes", []):
                if change.get("field") == "replies":
                    yield entry.get("id"), change.get("value") or {}
        return
    values = data.get("values") or {}
    if values.get("field") == "replies":
        yield data.get("target_id"), values.get("value") or {}

def handle_comment_event(account_id, value):
    replied_to = (value.get("replied_to") or {}).get("id")
    root_post = (value.get("root_post") or {}).get("id")
    return {"account_id": account_id, "comment_id": value.get("id"), "parent_id": replied_to, "root_id": root_post, "from_username": value.get("username"), "media_id": root_post or replied_to}

def parse_expiry(raw):
    if isinstance(raw, datetime):
        dt = raw
    else:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt

def process_comment(event):
    account_id = event["account_id"]
    comment_id = event["comment_id"]
    media_id = event["media_id"]
    if not (account_id and comment_id and media_id):
        return
    if event["root_id"] and event["parent_id"] and event["root_id"] != event["parent_id"]:
        return
    if comment_id in processed:
        return
    rows = dbimp.select_rows(TABLE,select="id,access_token,token_expire",filters={"account_id": account_id},)
    if not rows:
        app.logger.warning("No token for account %s", account_id)
        return
    row = rows[0]
    token = row.get("access_token")
    raw_expiry = row.get("token_expire")
    if not token or not raw_expiry:
        app.logger.error("Incomplete token data for account %s", account_id)
        return
    reply, comment = sccc.workflow_data(media_id)
    reply_text = reply if reply else comment
    if not reply_text:
        return
    token_expiry = parse_expiry(raw_expiry)
    if token_expiry - datetime.now(timezone.utc) < timedelta(days=2):
        token = thhh.refresh_threads_tokenww(token_expiry.isoformat(), row, account_id)
        if not token:
            app.logger.error("Token refresh failed for account %s", account_id)
            return
    result = thhh.send_message(reply_text, token, account_id, reply_to_id=comment_id)
    if not result.get("success"):
        app.logger.error("Threads reply failed: %s", result)
        return
    processed[comment_id] = True
    while len(processed) > MAX_PROCESSED:
        processed.popitem(last=False)

if __name__ == "__main__":
    app.run(port=5001, debug=False)