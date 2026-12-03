import os
import hmac
import hashlib
import database.UserDB as dbimp
import Instagram.upload as uploadd
import Instagram.schedule_video as sccc
from flask import Flask, request, jsonify
app = Flask(__name__)
from dotenv import load_dotenv
load_dotenv()
VERIFY_TOKEN = os.getenv("IG_VERIFY_TOKEN")
APP_SECRET = os.getenv("IG_APP_SECRET")
table = "Instagram"

@app.route("/comments/", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        return verify_webhook()
    return receive_webhook()

def verify_webhook():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == VERIFY_TOKEN:
        return challenge, 200
    return "Forbidden", 403

def receive_webhook():
    if not verify_signature(request):
        return "Invalid signature", 403
    data = request.get_json()
    if data.get("object") != "instagram":
        return jsonify({"status": "ignored"}), 200
    for entry in data.get("entry", []):
        ig_account_id = entry.get("id")
        from_user_id = None
        media_id = None
        for change in entry.get("changes", []):
            if change.get("field") != "comments":
                continue
            value = change.get("value")
            comment_id = value.get("id")
            if not value:
                continue
            from_user_id = value.get("from", {}).get("id")
            media_id = value.get("media", {}).get("id")
        if not from_user_id or not media_id:
            continue  # nothing usable in this entry, move to next
        access_rows = dbimp.select_rows(table, select="id,Access_token", filters={"Account_id": ig_account_id})
        access = access_rows[0] if access_rows else None
        if not access:
            return jsonify({"error": "no access record found for account"}), 404
        AKk = access["Access_token"]
        reply , comment = sccc.workflow_data(media_id)
        if not reply:
            return jsonify({"error": "from_user_id and reply are required"}), 400
        access_token = uploadd.refresh_token11( ig_account_id, AKk)
        result = uploadd.send_message(from_user_id, reply, access_token) 
        result1 = uploadd.reply_to_comment(comment_id, comment, access_token)
        if not result["success"] and result1["success"]:
            return jsonify(result), 400
        return jsonify(result), 200
    return jsonify({"status": "no matching comment changes"}), 200

def verify_signature(req):
    signature = req.headers.get("X-Hub-Signature-256", "")
    if not signature.startswith("sha256="):
        return False
    expected = hmac.new(APP_SECRET.encode(), req.data, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", signature)

def handle_comment_event(account_id, value):
    comment_id = value.get("id")
    from_user_id = value.get("from", {}).get("id")
    from_username = value.get("from", {}).get("username")
    media_id = value.get("media", {}).get("id")
    return {"account_id": account_id, "comment_id": comment_id, "from_user_id": from_user_id, "from_username": from_username,  "media_id": media_id,}

if __name__ == "__main__":
    app.run(port=5000, debug=True)
