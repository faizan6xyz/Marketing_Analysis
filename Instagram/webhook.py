
import os
import hmac
import hashlib
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify
import database.UserDB as dbimp
import Instagram.upload as uploadd
import Instagram.schedule_video as sccc
executor = ThreadPoolExecutor(max_workers=2)
app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY")
VERIFY_TOKEN = os.getenv("IG_VERIFY_TOKEN")
APP_SECRET = os.getenv("IG_APP_SECRET")
TABLE = "Instagram"
if not VERIFY_TOKEN or not APP_SECRET:
    raise RuntimeError("IG_VERIFY_TOKEN and IG_APP_SECRET must be set")

@app.route("/comments/", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        return verify_webhook()
    if not verify_signature(request):
        return "Invalid signature", 403
    data = request.get_json(silent=True) or {}
    executor.submit(receive_webhook,data)
    return jsonify({"status": "ok"}), 200

def verify_webhook():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == VERIFY_TOKEN:  # for the subscription 
        return challenge, 200
    return "Forbidden", 403

def verify_signature(req):
    signature = req.headers.get("X-Hub-Signature-256", "")
    if not signature.startswith("sha256="):
        return False
    expected = hmac.new(APP_SECRET.encode(), req.get_data(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", signature)

def receive_webhook(data):
    if data.get("object") != "instagram":
        return jsonify({"status": "ignored"}), 200
    for entry in data.get("entry", []):
        account_id = entry.get("id")
        for change in entry.get("changes", []):
            if change.get("field") != "comments":
                continue
            value = change.get("value") or {}
            event = handle_comment_event(account_id, value)
            try:
                process_comment(event)
            except Exception:
                app.logger.exception("Failed on comment %s",event.get("comment_id") )
    return jsonify({"status": "ok"}), 200

def handle_comment_event(account_id, value):
    sender = value.get("from") or {}
    media = value.get("media") or {}
    return {"account_id": account_id, "comment_id": value.get("id"), "parent_id": value.get("parent_id"), "from_user_id": sender.get("id"), "from_username": sender.get("username"), "media_id": media.get("id"),}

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
    from_id = event["from_user_id"]
    media_id = event["media_id"]
    if not (comment_id and from_id and media_id):
        return
    if from_id == account_id or event["parent_id"]:
        return
    rows = dbimp.select_rows(TABLE,select="access_token,token_expire",filters={"account_id": account_id},)
    if not rows:
        app.logger.warning("No token for account %s", account_id)
        return
    token = rows[0].get("access_token")
    raw_expiry = rows[0].get("token_expire")
    if not token or not raw_expiry:
        app.logger.error("Incomplete token data for account %s", account_id)
        return
    reply, comment = sccc.workflow_data(media_id)
    if not reply and not comment:
        return
    token_expiry = parse_expiry(raw_expiry)
    if token_expiry - datetime.now(timezone.utc) < timedelta(days=2):
        token = uploadd.refresh_token11(account_id, token)
        if not token:
            app.logger.error("Token refresh failed for account %s", account_id)
            return
    if reply:
        result = uploadd.send_message(comment_id, reply, token)
        if not result.get("success"):
            app.logger.error("DM failed: %s", result)
    if comment:
        result = uploadd.reply_to_comment(comment_id, comment, token)
        if not result.get("success"):
            app.logger.error("Comment reply failed: %s", result)

if __name__ == "__main__":
    app.run(port=5000, debug=False)
