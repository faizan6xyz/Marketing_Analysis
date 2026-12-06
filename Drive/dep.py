import io
import pandas as pd
import os
import logging
from flask import Flask, request, jsonify ,redirect
from google_auth_oauthlib.flow import Flow
from googleapiclient.http import MediaIoBaseDownload , MediaIoBaseUpload ,MediaFileUpload
from googleapiclient.errors import HttpError
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from google.oauth2.credentials import Credentials
import csv
from google.auth.transport.requests import Request as GoogleRequest
from google.auth.exceptions import RefreshError, TransportError, GoogleAuthError
from googleapiclient.discovery import build
import json
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
import database.UserDB as dbimp
from io import BytesIO
import hashlib
from flask_cors import CORS
import hmac
import tempfile
import authnew as au
import re
from dotenv import load_dotenv
load_dotenv()
app = Flask(__name__)
frontend = os.environ.get("front_end")
homepage = os.environ.get("homepage")
if not frontend:
    raise RuntimeError("front_end env var is not set")
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("drive_api")
executor = ThreadPoolExecutor(max_workers=4)
CORS(app, origins=[frontend], supports_credentials=True, methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], allow_headers=["Content-Type", "Authorization", "Request-ID"])
app.secret_key = os.environ.get("FLASK_SECRET_KEY")
SECRET_KEY = os.environ.get("SECRET_KEY_HMAC", "").encode("utf-8")
CLIENT_ID = os.environ.get("client_id")
CLIENT_SECRET = os.environ.get("client_secrect")  
BASE_URL = os.environ.get("BASE_URL")
SCOPES = ["https://www.googleapis.com/auth/drive.file"]
serializer = URLSafeTimedSerializer(app.secret_key)
STATE_MAX_AGE = 600  # seconds, state link expires after 10 min
table_name = "drive" 
APP_FOLDER = "Leo_Social"
PLATFORM_FOLDERS = ["whatsapp", "instagram", "gmail", "youtube","x","pinterst","threads"]
BASE_URL = os.environ.get("BASE_URL")
SUBFOLDERS = "Analytics"    
campaigns_content = "email,capaign_name,send_time,recieve_time,interest"
campaigns_content1 = "phone_no,capaign_name,send_time,recieve_time,interest"
campaigns_content2 = "media_id,views,likes,comments,saved,shares,total_interaction,profile_activity,time,follows,thumbnail,media_id,posted"
campaigns_content4 = "media_id,views,reach,replies,shares,navigation,follows,profile_activity,hour,thumbnail,time"
campaigns_content5 = "media_id,views,likes,replies,reposts,quotes,shares,time,thumbnail,posted"
campaigns_content6 = "Video_ID,Published_At,Views,Likes,Comments,Shares,Watch_Time,Average_View_Duration,Impressions,Click_Through_Rate,Subscribers_Gained"
campaigns_content7 = "Tweet_ID,Published_At,Impressions,Likes,Retweets,Replies,Bookmarks"
campaigns_content8 = "Pin_ID,Published_At,Impressions,Saves,Clicks,Outbound_Clicks,Engagements,Follower_Gained"

filesss = {"gmail": {"campains.txt": campaigns_content,},"whatsapp": {"campains.txt": campaigns_content1,},"instagram": {"postanalysis.txt": campaigns_content2,"reachanalysis.txt": campaigns_content4},"threads" : {"postanalysis.txt": campaigns_content5,},"youtube" : { "postanalysis.txt":campaigns_content6 },"x": {"postanalysis.txt":campaigns_content7 } ,"pinterst": {"postanalysis.txt":campaigns_content8}}

def extract_file_id(url):
    match = re.search(r"/d/([a-zA-Z0-9_-]+)", url)
    return match.group(1) if match else None

def save_tokens( user_id, access_token, refresh_token, expiry,mail):
    timestamp = datetime.now(timezone.utc).isoformat()
    dbimp.insert_rows(table_name, {"id" : user_id , "timestamp":timestamp ,"access_token" : access_token, "refresh_token" : refresh_token, "token_expire": expiry, "connected" : 1 , "email":mail})
    dbimp.update_rows("users",{"gdrive":True},{"user_id":user_id})

def Update_token( user_id, access_token, refresh_token, expiry):
    dbimp.update_rows( table_name, {"access_token" : access_token, "refresh_token": refresh_token, "token_expire": expiry}, {"id" : user_id})

def load_tokens(user_id):
    rows = dbimp.select_rows(table_name , select="access_token,refresh_token,token_expire,connected" , filters= {"id" : user_id})
    row = rows[0] if rows else None
    if not row :    
        return None
    access_token = row["access_token"]
    refresh_token = row["refresh_token"]
    expiry = row["token_expire"]
    connected = row["connected"]
    return {"access_token": access_token , "refresh_token": refresh_token, "token_expiry":expiry , "connected": bool(connected) }

def mark_disconnected(user_id):
    dbimp.update_rows(table_name , {"connected" : 0 } , {"id" : user_id} )

def download_drive_file_to_temp(drive_service, file_id):
    tmp_path = None
    try:
        meta = drive_service.files().get(fileId=file_id, fields="size,mimeType,name").execute()
        mimetype = meta.get("mimeType") or "video/*"
        name = meta.get("name") or "video"
        suffix = os.path.splitext(name)[1] or ".mp4"
        media_request = drive_service.files().get_media(fileId=file_id)
        fd, tmp_path = tempfile.mkstemp(suffix=suffix)
        with os.fdopen(fd, "wb") as tmp_file:
            downloader = MediaIoBaseDownload(tmp_file, media_request, chunksize=10 * 1024 * 1024)
            done = False
            while not done:
                _, done = downloader.next_chunk()
        if os.path.getsize(tmp_path) == 0:
            raise RuntimeError(f"Downloaded file is empty: {name} ({file_id})")
        return tmp_path, mimetype, name
    except Exception as e:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise RuntimeError(f"Unable to download Drive file {file_id}: {e}") from e

def upload_path_to_drive(service, file_path, filename, mimetype):
    make_public = True
    try:
        file_metadata = {"name": filename}
        media_upload = MediaFileUpload(file_path, mimetype=mimetype, resumable=True)
        created_file = service.files().create(body=file_metadata, media_body=media_upload, fields="id, name, webViewLink, webContentLink, mimeType",).execute()
        # drive_file_id = created_file["id"]
        if make_public:
            service.permissions().create( fileId=created_file["id"], body={"type": "anyone", "role": "reader"},).execute()
        return created_file, None
    except HttpError as e:
        if created_file:
            try:
                service.files().delete(fileId=created_file["id"]).execute()
            except HttpError:
                pass
        return None, str(e)

def deleteFile(service ,file_id):
    if not service :
        return False
    if not file_id:
        return False
    try: 
        service.files().delete(fileId=file_id).execute()
    except Exception:
        logger.warning(f"failed to delete drive file {file_id}")
        return False
    return True

def build_flow():
    return Flow.from_client_config({"web": { "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": [f"{BASE_URL}/drive/auth/callback",], }}, scopes=SCOPES,redirect_uri=f"{BASE_URL}/drive/auth/callback",autogenerate_code_verifier=True)

def get_drive_service(user_id):
    tokens = load_tokens(user_id)
    if not tokens or not tokens["connected"]:
        return None
    expiry = None
    if tokens["token_expiry"]:
        expiry = datetime.fromisoformat(tokens["token_expiry"])
    creds = Credentials( token=tokens["access_token"], refresh_token=tokens["refresh_token"], token_uri="https://oauth2.googleapis.com/token", client_id=CLIENT_ID, client_secret=CLIENT_SECRET, scopes=SCOPES , expiry=expiry )
    if creds.expired:   
        try:
            creds.refresh(GoogleRequest())
            Update_token(user_id, creds.token, creds.refresh_token,creds.expiry.isoformat() if creds.expiry else None)
        except RefreshError:
            try:
                mark_disconnected( user_id)
            except Exception:
                pass
            return None
        except TransportError as e:
            logger.error(f"unable to grant service to {user_id} due to {e}")
            return None
        except GoogleAuthError as e: 
            logger.error(f"unable to grant service to {user_id} due to {e}")
            return None
        except Exception as e: 
            logger.error(f"unable to grant service to {user_id} due to {e}")
            return None 
    return build("drive", "v3", credentials=creds)

def authenticate_and_get_service(user_id):
    service = get_drive_service(user_id)
    if not service:
        return None, (jsonify({"error": "not connected", "connect_url": f"/connect-drive?user_id={user_id}"}), 401)
    return service, None

def get_or_create_folder(service, folder_name, parent_id=None):
    query = (f"name='{folder_name}' " "and mimeType='application/vnd.google-apps.folder' " "and trashed=false")
    if parent_id:
        query += f" and '{parent_id}' in parents"
    results = service.files().list(q=query, fields="files(id, name)").execute()
    folders = results.get("files", [])
    if folders:
        if len(folders) > 1:
            print(f"[warning] multiple folders named '{folder_name}' found " f"under parent={parent_id}; using the first one (id={folders[0]['id']})")
        return folders[0]["id"], False
    folder_metadata = { "name": folder_name, "mimeType": "application/vnd.google-apps.folder", }
    if parent_id:
        folder_metadata["parents"] = [parent_id]
    folder = service.files().create(body=folder_metadata, fields="id").execute()
    return folder["id"], True

def create_platform_folder_structure(service):
    structure = {}
    app_id, app_created = get_or_create_folder(service, APP_FOLDER)
    structure[APP_FOLDER] = {"_id": app_id, "_created": app_created}
    for platform in PLATFORM_FOLDERS:
        platform_id, platform_created = get_or_create_folder(service, platform, parent_id=app_id)
        structure[APP_FOLDER][platform] = {"_id": platform_id, "_created": platform_created}
        sub_id, sub_created = get_or_create_folder(service, SUBFOLDERS, parent_id=platform_id)
        structure[APP_FOLDER][platform][SUBFOLDERS] = {"id": sub_id, "created": sub_created}
    return structure

def create_files_in_folders(user_id, service, file_content, structure):
    created_files = {}
    db_payload = {"id": user_id}  # one row, all columns
    for platform, files in file_content.items():
        folder_id = structure[APP_FOLDER][platform][SUBFOLDERS]["id"]
        created_files[platform] = {}
        for filename, content in files.items():
            if isinstance(content, str):
                content = content.encode("utf-8")
            name, _ext = filename.rsplit(".", 1)
            mime_type = "application/json" if _ext == "json" else "text/plain"
            file_metadata = {"name": name, "parents": [folder_id]}
            media = MediaIoBaseUpload(BytesIO(content), mimetype=mime_type, resumable=True)
            created = service.files().create(body=file_metadata, media_body=media, fields="id, name, parents").execute()
            created_files[platform][name] = created["id"]
            file_hash = hmac.new(SECRET_KEY, content, hashlib.sha256).hexdigest()
            db_payload[f"{platform}{name}"] = created["id"]
            db_payload[f"{platform}{name}_hash"] = file_hash
    dbimp.insert_rows( "filesystem", db_payload)
    return created_files

def _resolve_and_verify_file(user_idd, platform, filename):
    if not platform or not filename:
        raise ValueError("filename and platform are required")
    filename = filename.rsplit(".", 1)[0]
    col = f"{platform}{filename}"
    rows = dbimp.select_rows(platform, select="id", filters={"account_id": user_idd})
    if not rows:
        raise ValueError("No account found for this user")
    user_id = rows[0]["id"]
    service, err = authenticate_and_get_service(user_id)
    if err:
        raise RuntimeError(f"Authentication failed: {err}")
    try:
        filesss = dbimp.select_rows( "filesystem", select=f"{platform}{filename},{platform}{filename}_hash", filters={"id": user_id})
    except Exception as e:
        raise RuntimeError(f"Failed to select file record: {e}")
    row = filesss[0] if filesss else None
    if not row:
        raise ValueError(f"No file record found for '{platform}{filename}'")
    file_id = row.get(f"{platform}{filename}")
    hashed = row.get(f"{platform}{filename}_hash")
    if not file_id:
        raise ValueError(f"No file_id found for '{platform}{filename}'")
    try:
        drive_request = service.files().get_media(fileId=file_id)
        buffer = io.BytesIO()
        downloader = MediaIoBaseDownload(buffer, drive_request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        buffer.seek(0)
    except Exception as e:
        raise RuntimeError(f"Failed to download file from Google Drive: {e}")
    buffer_hash = hmac.new(SECRET_KEY, buffer.getvalue(), hashlib.sha256).hexdigest()
    if hashed != buffer_hash:
        raise ValueError("Hash mismatch: file integrity check failed")
    buffer.seek(0)
    return service, file_id, buffer, user_id, col

def read_csv_from_drive(user_id, platform, filename, as_json: bool = False):
    service, file_id, buffer, fs_id, col = _resolve_and_verify_file(user_id, platform, filename)
    if as_json:
        try:
            raw = buffer.read().decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("The file is not valid UTF-8 text")
        if not raw.strip():
            raise ValueError("The JSON file is empty")
        try:
            content = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"The file is not valid JSON: {e}")
        return content
    try:
        df = pd.read_csv(buffer)
    except pd.errors.EmptyDataError:
        raise ValueError("The CSV file is empty")
    except pd.errors.ParserError:
        raise ValueError("The file is not a valid CSV")
    except UnicodeDecodeError:
        raise ValueError("The CSV file is not valid UTF-8")
    return df

def mark_status_done(user_id, platform, filename, sender_ids, status_col, id_col):   # Works on a CSV file. For each ID in sender_ids:
    if not sender_ids:
        raise ValueError("sender_ids list is required and cannot be empty")
    service, file_id, buffer, fs_id, col = _resolve_and_verify_file(user_id, platform, filename)
    try:
        df = pd.read_csv(buffer)
    except pd.errors.EmptyDataError:
        raise ValueError("The CSV file is empty")
    except pd.errors.ParserError:
        raise ValueError("The existing file is not a valid CSV")
    if id_col not in df.columns:
        raise ValueError(f"Column '{id_col}' not found in CSV")
    if status_col not in df.columns:
        raise ValueError(f"Column '{status_col}' not found in CSV")
    results = []
    total_updated = 0
    for sender_id in sender_ids:
        mask = (df[id_col] == sender_id) & (df[status_col] == "receive")
        if not mask.any():
            results.append({"sender_id": sender_id, "rows_updated": 0, "message": f"No matching rows found for sender_id={sender_id} with status='receive'"})
            continue
        last_idx = df[mask].index[-1]
        df.loc[last_idx, status_col] = datetime.now(timezone.utc).isoformat()
        total_updated += 1
        results.append({"sender_id": sender_id, "rows_updated": 1, "row_index": int(last_idx)})
    if total_updated > 0:
        out_buffer = io.BytesIO()
        df.to_csv(out_buffer, index=False)
        out_buffer.seek(0)
        new_bytes = out_buffer.getvalue()
        new_hash = hmac.new(SECRET_KEY, new_bytes, hashlib.sha256).hexdigest()
        try:
            out_buffer.seek(0)
            media = MediaIoBaseUpload(out_buffer, mimetype="text/csv", resumable=True)
            service.files().update(fileId=file_id, media_body=media).execute()
        except Exception as e:
            raise RuntimeError(f"Failed to write updated CSV to Google Drive: {e}")
        dbimp.update_rows( "filesystem", {f"{col}_hash": new_hash}, {"id": fs_id})
    return {"status": "ok", "rows_updated": total_updated, "details": results}

def append_to_file(user_id, platform, filename, data_to_append, as_json: bool = False,as_text: bool = True, add_newline=True):   # Adds new content to the end of a file without replacing what's there.
    service, file_id, buffer, fs_id, col = _resolve_and_verify_file(user_id, platform, filename)
    if as_json:
        try:
            raw = buffer.read().decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("The file is not valid UTF-8 text")
        try:
            content = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError as e:
            raise ValueError(f"The file is not valid JSON: {e}")
        if not isinstance(content, dict):
            raise ValueError("JSON append target must be a dict at the root")
        if not isinstance(data_to_append, dict):
            raise ValueError("data_to_append must be a dict when as_json=True")
        content.update(data_to_append)
        new_bytes = json.dumps(content, ensure_ascii=False).encode("utf-8")
        out_buffer = io.BytesIO(new_bytes)
        out_buffer.seek(0)
        mimetype = "application/json"
        bytes_appended = len(new_bytes)
    elif as_text:
        try:
            existing_content = buffer.read().decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("The file is not valid UTF-8 text")
        if not isinstance(data_to_append, str):
            raise ValueError("data_to_append must be a string when as_text=True")
        if existing_content and not existing_content.endswith("\n") and add_newline:
            existing_content += "\n"
        new_content = existing_content + data_to_append + ("\n" if add_newline else "")
        new_bytes = new_content.encode("utf-8")
        out_buffer = io.BytesIO(new_bytes)
        out_buffer.seek(0)
        mimetype = "text/plain"
        bytes_appended = len(data_to_append)
    else:
        try:
            text = buffer.read().decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("The file is not valid UTF-8 text")
        if not isinstance(data_to_append, (list, tuple)):
            raise ValueError("data_to_append must be a list/tuple (a row) when as_text=False")
        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
        rows.append(list(data_to_append))
        out_str = io.StringIO()
        writer = csv.writer(out_str, lineterminator="\n")
        writer.writerows(rows)
        new_bytes = out_str.getvalue().encode("utf-8")
        out_buffer = io.BytesIO(new_bytes)
        out_buffer.seek(0)
        mimetype = "text/csv"
        bytes_appended = len(",".join(str(x) for x in data_to_append))
    new_hash = hmac.new(SECRET_KEY, new_bytes, hashlib.sha256).hexdigest()
    try:
        out_buffer.seek(0)
        media = MediaIoBaseUpload(out_buffer, mimetype=mimetype, resumable=True)
        service.files().update(fileId=file_id, media_body=media).execute()
    except Exception as e:
        raise RuntimeError(f"Failed to write updated file to Google Drive: {e}")
    dbimp.update_rows( "filesystem", {f"{col}_hash": new_hash}, {"id": fs_id})
    return {"status": "ok", "as_text": as_text, "as_json": as_json, "bytes_appended": bytes_appended}

def authenticate_request(token):
    tokench = au.process(token=token)
    if not tokench["status"]:
        return None, (jsonify({"status": "failed", "reason": tokench["reason"]}), 200)
    user_id = tokench['user_id']
    if not user_id:
        return None, (jsonify({"error": "user_id required"}), 400)
    return user_id, None

def build_folder(creds, user_id):
    try:
        service = build('drive', 'v3',credentials=creds,cache_discovery=False )
    except Exception:
        logger.exception(f"Unable to build Drive service for {user_id}")
        return False
    try:
        structure = create_platform_folder_structure(service)
    except Exception:
        logger.exception(f"Unable to create folder structure for {user_id}")
        return False
    try:
        create_files_in_folders(user_id=user_id,service=service,file_content=filesss,structure=structure)
    except Exception:
        logger.exception(f"Unable to create files in folders for {user_id}")
        return False
    return True

@app.route("/auth/login", methods=['POST'])
def connect_drive():
    body = request.get_json(silent=True) or {}
    token = body.get("token")
    user_id, err = authenticate_request(token)
    if err:
        return err
    flow = build_flow()
    signed_state = serializer.dumps(user_id)
    auth_url, _ = flow.authorization_url(access_type="offline", prompt="consent", state=signed_state)
    try:
        try:
            dbimp.delete_rows("tableverify", {"id": user_id, "platform": "drive"})
        except Exception:
            pass
        dbimp.insert_rows( "tableverify",{"id": user_id, "platform": "drive", "code": flow.code_verifier})
    except Exception:
        logger.exception("failed to store pkce verifier")
        return jsonify({"status": False, "error": "could not start login"}), 500
    return jsonify({"status": True, "auth_url": auth_url}), 200


@app.route("/auth/callback", methods=['GET'])
def oauth_callback():
    signed_state = request.args.get("state")
    code = request.args.get("code")
    if not signed_state:
        return jsonify({"error": "missing state"}), 400
    if not code:
        return jsonify({"error": "missing code", "details": request.args.get("error")}), 400
    try:
        user_id = serializer.loads(signed_state, max_age=STATE_MAX_AGE)
    except SignatureExpired:
        return jsonify({"error": "state expired, please reconnect"}), 400
    except BadSignature:
        return jsonify({"error": "invalid state"}), 400
    rows = dbimp.select_rows("tableverify", select="code", filters={"id": user_id, "platform": "drive"})
    if not rows:
        return jsonify({"error": "no login in progress, please reconnect"}), 400
    verifier = rows[0]["code"]
    try:
        flow = build_flow()
        flow.code_verifier = verifier
        flow.fetch_token(code=code)
    except Exception:
        logger.exception("token exchange failed")
        return jsonify({"error": "token exchange failed, please reconnect"}), 401
    creds = flow.credentials
    expire = creds.expiry.isoformat() if creds.expiry else None
    service = build('drive', 'v3', credentials=creds, cache_discovery=False)
    email_addr = service.about().get(fields="user(emailAddress)").execute()["user"]["emailAddress"]
    try:
        save_tokens( user_id, creds.token, creds.refresh_token, expire , email_addr)
    except Exception as e:
        return jsonify({"status": False, "error": str(e)}), 403
    executor.submit(build_folder, creds, user_id)
    return redirect(homepage, code=302)
    
def list_files():
    body = request.get_json(silent=True) or {}
    token= body.get("token")
    tokench = au.process(token=token)
    service, err = authenticate_and_get_service(tokench["user_id"])
    if err: return err
    all_files = []
    page_token = None
    while True:
        response = service.files().list( pageSize=100, fields="nextPageToken, files(id, name, mimeType, modifiedTime, size, webViewLink, webContentLink)", pageToken=page_token).execute()
        all_files.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return jsonify({ "count": len(all_files), "files": all_files })

def append_csv_to_drive(file_id):
    body = request.get_json(silent=True) or {}
    token = body.get("token")
    tokench = au.process(token=token)
    if not file_id:
        return jsonify({"error": "File_id is required"}), 500
    service, err = authenticate_and_get_service(tokench["user_id"])
    if err:
        return err
    body = request.get_json(silent=True) or {}
    new_rows = body.get("rows")  # expects list of dicts: [{"col1": "val", "col2": "val"}, ...]
    if not new_rows or not isinstance(new_rows, list):
        return jsonify({"error": "expected a non-empty 'rows' list"}), 400
    try:
        drive_request = service.files().get_media(fileId=file_id)
        buffer = io.BytesIO()
        downloader = MediaIoBaseDownload(buffer, drive_request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        buffer.seek(0)
    except Exception as e:
        return jsonify({"error": "Failed to read CSV from Google Drive", "details": str(e)}), 500
    try:
        existing_df = pd.read_csv(buffer)
    except pd.errors.EmptyDataError:
        existing_df = pd.DataFrame()
    except pd.errors.ParserError:
        return jsonify({"error": "The existing file is not a valid CSV"}), 400
    try:
        new_df = pd.DataFrame(new_rows)
    except Exception as e:
        return jsonify({"error": "Invalid row data", "details": str(e)}), 400
    if not existing_df.empty and list(existing_df.columns) != list(new_df.columns):
        missing_cols = set(existing_df.columns) - set(new_df.columns)
        extra_cols = set(new_df.columns) - set(existing_df.columns)
        if missing_cols or extra_cols:
            return jsonify({ "error": "Column mismatch between existing CSV and new rows","missing_in_new": list(missing_cols),"unexpected_in_new": list(extra_cols)}), 400
    combined_df = pd.concat([existing_df, new_df], ignore_index=True)
    out_buffer = io.BytesIO()
    combined_df.to_csv(out_buffer, index=False)
    out_buffer.seek(0)
    try:
        media = MediaIoBaseUpload(out_buffer, mimetype="text/csv", resumable=True)
        service.files().update(fileId=file_id, media_body=media).execute()
    except Exception as e:
        return jsonify({"error": "Failed to write updated CSV to Google Drive", "details": str(e)}), 500
    return jsonify({"status": "ok","rows_added": len(new_df),"total_rows": len(combined_df)}), 200

if __name__ == "__main__":
    # for server        gunicorn -w 4 -b 0.0.0.0:8080 app:app             insread of py app.py
    app.run(host="0.0.0.0", port=8080, debug=True)