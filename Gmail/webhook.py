from google.oauth2 import id_token
from google.auth.transport import requests as g_requests
import base64, json
import logging
import Gmail.Read_mails as gc
import database.UserDB as dbimp
from email.utils import parseaddr
import Drive.dep as dpp
import Instagram.schedule_video as sccc
from flask import Flask,request, jsonify
import os 
import threading
_write_lock = threading.Lock()
logger = logging.getLogger("gmail_webhook_api")
app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY")
PUBSUB_SERVICE_ACCOUNT = os.environ.get("PUBSUB_SERVICE_ACCOUNT")

def enqueue_drive_record(user_id, platform, send_id, path="drive_data.txt"):
    fields = [str(user_id), str(platform), str(send_id)]
    for f in fields:
        if "12--4hd33" in f or "\n" in f or "\r" in f:
            logger.error(f"refusing to enqueue, bad characters in field: {f!r}")
            return False
    line = "12--4hd33".join(fields) + "\n"
    try:
        with _write_lock, open(path, "a") as fh:
            fh.write(line)
        return True
    except OSError:
        logger.exception("failed to enqueue drive record")
        return False

def verify_pubsub_jwt(req):
    auth_header = req.headers.get('Authorization', '')
    if not auth_header.startswith('Bearer '):
        return False
    token = auth_header.split(' ', 1)[1]
    try:
        claims = id_token.verify_oauth2_token(token, g_requests.Request())
        return claims.get('email') == PUBSUB_SERVICE_ACCOUNT
    except ValueError:
        return False

def stop_gmail_watch(service):
    service.users().stop(userId='me').execute()

def start_gmail_watch(service):
    request_body = { 'labelIds': ['INBOX'], 'topicName': 'projects/YOUR_PROJECT_ID/topics/gmail-notifications' }
    response = service.users().watch(userId='me', body=request_body).execute() 
    return response

@app.route('/', methods=['POST'])
def gmail_webhook():
    if not verify_pubsub_jwt(request):
        return jsonify({'error': 'unauthorized'}), 401
    envelope = request.get_json()
    if not envelope or 'message' not in envelope:
        return jsonify({'error': 'bad request'}), 400
    message = envelope['message']
    try:
        data = json.loads(base64.b64decode(message['data']).decode('utf-8'))
    except (KeyError, ValueError):
        return jsonify({'error': 'invalid payload'}), 400
    email_address = data.get('emailAddress')
    new_history_id = data.get('historyId')
    if not email_address or not new_history_id:
        return jsonify({'error': 'missing fields'}), 400
    rows = dbimp.select_rows( "gmail", select="account_id,id,last_history_id", filters={"email": email_address})
    if not rows:
        return jsonify({'status': 'unknown account'}), 200
    account_id = rows[0]["account_id"]
    user_id = rows[0]["id"]
    stored_history_id = rows[0].get("last_history_id") or new_history_id
    service = gc.get_service_web(user_id, account_id)
    try:
        history = service.users().history().list( userId='me', startHistoryId=stored_history_id, historyTypes=['messageAdded']).execute()
    except Exception as e:  
        print(f"history.list failed for {email_address}: {e}")
        dbimp.update_rows("gmail", {"last_history_id": new_history_id},{"email": email_address})
        return jsonify({'status': 'history stale, resynced'}), 200
    df1 = dpp.read_csv_from_drive(account_id, "gmail", "campains.txt", as_json=False)
    for record in history.get('history', []):
        for added in record.get('messagesAdded', []):
            msg_id = added['message']['id']
            msg = service.users().messages().get( userId='me', id=msg_id, format='metadata', metadataHeaders=['From', 'Subject', 'Date']).execute()
            headers = {h['name']: h['value'] for h in msg['payload']['headers']}
            _, sender_email = parseaddr(headers.get('From', ''))
            if not sender_email:
                continue
            matches = df1.loc[df1['email'] == sender_email, "capaign_name"]
            if matches.empty:
                continue
            campaign_id = matches.iloc[-1]
            reply_text , reply_subject = sccc.workflow_data(campaign_id)
            if reply_text and reply_subject:
                gc.send_message( service=service, to=sender_email, subject=reply_subject, body_text=reply_text)
            enqueue_drive_record(user_id,1,sender_email)
    dbimp.update_rows( "gmail",  {"last_history_id": new_history_id},{"email": email_address})
    return jsonify({'status': 'ok'}), 200

if __name__ == "__main__":
    # debug=False in production — the Werkzeug debugger is an RCE risk if exposed.
    app.run(host="0.0.0.0", port=5000, debug=False)