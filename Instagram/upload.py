import Drive.dep as dpp
import re
import json
import time
import logging
import requests
import Instagram.schedule_video as sccc
import database.UserDB as dbimp
from datetime import datetime, timezone,timedelta
from urllib.parse import urlparse
from dotenv import load_dotenv
load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ig_post")
GRAPH_VERSION = "v25.0"
BASE_URL = f"https://graph.facebook.com/{GRAPH_VERSION}"
MAX_REEL_SECONDS = 15 * 60      # 15 min
MIN_REEL_SECONDS = 3            # 3 sec
MAX_STORY_SECONDS = 60          # 60 sec
MIN_STORY_SECONDS = 3          # 3 sec
MAX_VIDEO_SECONDS = 60 * 60     # 60 min
MIN_VIDEO_SECONDS = 3           # IG rejects clips shorter than this 
MAX_CAPTION_CHARS = 2170
MAX_HASHTAGS = 5
MAX_PHOTO_BYTES = 8 * 1024 * 1024        # 8 MB
MAX_VIDEO_BYTES = 1024 * 1024 * 1024     # 1 GB
REQUEST_TIMEOUT = 30                 # seconds, for every HTTP call
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 2               # seconds; doubles each retry
RETRYABLE_IG_ERROR_CODES = {4, 17, 32}   # IG rate-limit / throttling codes
ALLOWED_URL_SCHEMES = {"https"}
TABLE_NAME = "instagram"
GRAPH_BASE = "https://graph.instagram.com"
session = requests.Session()    

def _redact(text: str, access_token: str = None) -> str:
    if access_token:
        text = text.replace(access_token, "[REDACTED]")
    return text

def _validate_media_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_URL_SCHEMES:
        raise ValueError(f"Refusing to fetch '{url}': only {ALLOWED_URL_SCHEMES} URLs are allowed.")
    if not parsed.netloc:
        raise ValueError(f"'{url}' is not a valid absolute URL.")

def refresh_token11( IG_user_id, access_token):
    resp = session.get("https://graph.instagram.com/refresh_access_token",params={"grant_type": "ig_refresh_access_token", "access_token": access_token},).json()
    new_token = resp.get("access_token")
    seconds = resp.get("expires_in")
    if new_token and seconds:
        new_expire = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        dbimp.update_rows(TABLE_NAME,{"access_token": new_token, "token_expire": new_expire.isoformat()},filters={"account_id": IG_user_id},)
        return new_token
    return access_token

def _request_with_retry(method: str, url: str, access_token: str = None, **kwargs) -> requests.Response:
    kwargs.setdefault("timeout", REQUEST_TIMEOUT)
    last_exc = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.request(method, url, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as e:
            last_exc = e
            logger.warning(_redact(f"Network error on attempt {attempt}/{MAX_RETRIES}: {e}", access_token))
            time.sleep(RETRY_BACKOFF_BASE ** attempt)
            continue
        if resp.status_code == 429:
            logger.warning(f"Rate limited (HTTP 429) on attempt {attempt}/{MAX_RETRIES}")
            time.sleep(RETRY_BACKOFF_BASE ** attempt)
            continue
        try:
            body = resp.json()
        except ValueError:
            return resp
        err_code = body.get("error", {}).get("code")
        if err_code in RETRYABLE_IG_ERROR_CODES and attempt < MAX_RETRIES:
            logger.warning(f"IG error code {err_code} (throttled), retrying {attempt}/{MAX_RETRIES}")
            time.sleep(RETRY_BACKOFF_BASE ** attempt)
            continue
        return resp
    raise RuntimeError(_redact(f"Request to '{url}' failed after {MAX_RETRIES} attempts: {last_exc}", access_token))

def is_iso_datetime(value):
    try:
        datetime.fromisoformat(value)
        return True
    except (ValueError, TypeError):
        return False
    
def access_tokenvali(account_id,token_expiry):
    if not token_expiry or not is_iso_datetime(token_expiry) : 
        access_token = refresh_token11( account_id, access_token)
    return access_token

def _post(endpoint: str, params: dict) -> dict:
    token = params.get("access_token")
    resp = _request_with_retry("POST", f"{BASE_URL}/{endpoint}", data=params, access_token=token)
    data = resp.json()
    if "error" in data:
        raise RuntimeError(_redact(f"Instagram API error: {data['error']}", token))
    return data

def _get(endpoint: str, params: dict) -> dict:
    token = params.get("access_token")
    resp = _request_with_retry("GET", f"{BASE_URL}/{endpoint}", params=params, access_token=token)
    data = resp.json()
    if "error" in data:
        raise RuntimeError(_redact(f"Instagram API error: {data['error']}", token))
    return data

def check_ig_username(target_username, ig_user_id, access_token) -> bool:
    params = {"fields": f"business_discovery.username({target_username})" "{username,id,followers_count,media_count,biography}","access_token": access_token,}
    resp = _request_with_retry("GET", f"{BASE_URL}/{ig_user_id}", params=params, access_token=access_token)
    try:
        payload = resp.json()
    except ValueError:
        return False
    if resp.status_code == 200 and "business_discovery" in payload:
        return True   
    return False  

def _check_caption(caption: str) -> str:
    if len(caption) > MAX_CAPTION_CHARS:
        caption = caption[:MAX_CAPTION_CHARS]
    hashtags = list(re.finditer(r"(?<!\w)#\w+", caption))
    if len(hashtags) > MAX_HASHTAGS:
        cutoff = hashtags[MAX_HASHTAGS].start()
        caption = caption[:cutoff].rstrip()
    match = re.search(r"(?<!\w)#\w+$", caption)
    if match and len(caption) == MAX_CAPTION_CHARS:
        caption = caption[:match.start()].rstrip()
    return caption


def get_media_thumbnail(access_token, media_id, timeout=10):
    try:
        resp = session.get(f"{GRAPH_BASE}/{media_id}",params={"fields": "media_type,media_url,thumbnail_url","access_token": access_token,},timeout=timeout,)
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        logger.warning(f"thumbnail request failed for media {media_id}: {e}")
        return {"success": False, "error": str(e)}
    if "error" in data:
        logger.warning(f"thumbnail API error for media {media_id}: {data['error']}")
        return {"success": False, "error": data["error"]}
    thumb = data.get("thumbnail_url") or data.get("media_url")
    if not thumb:
        return {"success": False, "error": "no thumbnail_url or media_url returned"}
    return {"success": True, "data": thumb}

def wait_for_container(access_token: str, container_id: str, timeout: int = 300, interval: int = 5) -> None:
    elapsed = 0
    while elapsed < timeout:
        status = _get(container_id, {"fields": "status_code", "access_token": access_token})
        code = status.get("status_code")
        if code == "FINISHED":
            return
        if code == "ERROR":
            raise RuntimeError(f"Container {container_id} failed to process")
        time.sleep(interval)
        elapsed += interval
    raise TimeoutError(f"Container {container_id} did not finish within {timeout}s")

def post_photo(timmmm, user_id : str  ,access_token: str, ig_user_id: str, image_url: str, caption: str = "", media_size: int = None, publish: bool = True,comment = "" , message = "" ) -> str:
    try :
        _validate_media_url(image_url)
    except Exception as e :
        logger.error(f"photo url validation failed for user {user_id} due to {e}")
        return None
    neww = datetime.now(timezone.utc) + timedelta(hours=24)
    newww = datetime.now(timezone.utc) + timedelta(days=5)
    if timmmm is None or timmmm.tzinfo is None:
        logger.error(f"timmmm must be timezone-aware for user {user_id}")
        return None
    try :
        caption = _check_caption(caption)
    except Exception as e :
        logger.error(f"caption check failed for user {user_id} due to {e}")
        return None
    if media_size is not None and media_size > MAX_PHOTO_BYTES:
        logger.error(f"Photo exceeds max size of {MAX_PHOTO_BYTES} bytes for user {user_id}")
        return None
    if timmmm > neww  and timmmm < newww  and not publish:
        try :
            sccc.insert_post( user_id=ig_user_id, scheduled_time=timmmm, access_token=f"{comment},1234,+++x{message},1234,+++x{user_id}",typeee="Photo_later", text1="", text2="", text3=caption, media_id=image_url, )
        except Exception as e :
            logger.error(f"unable to insert photo for scheduling for user {user_id} due to {e}")
            return None
        return "Photo added for scheduling"
    params = { "image_url": image_url,
        "caption": caption, "access_token": access_token, }
    try :
        container = _post(f"{ig_user_id}/media", params)
    except Exception as e :
        logger.error(f"unable to build the container for photo of user {user_id} due to {e}")
        return None
    if not container or "id" not in container :
        logger.error(f"container for photo has no id for user {user_id} response {container}")
        return None
    creation_id = container["id"]
    if not publish:
        try :
            sccc.insert_time(ig_user_id, creation_id, timmmm, access_token)
        except Exception as e :
            logger.error(f"unable to insert time for photo container {creation_id} of user {user_id} due to {e}")
            return None
        return creation_id
    try :
        media_id = publish_container('photo', access_token, ig_user_id, creation_id)
    except Exception as e :
        logger.error(f"unable to publish photo container {creation_id} of user {user_id} due to {e}")
        return None
    if not media_id :
        logger.error(f"publish of photo container {creation_id} returned no media id for user {user_id}")
        return None
    service = None
    try :
        delete_file_id = dpp.extract_file_id(image_url)
    except Exception as e :
        delete_file_id = None
        logger.error(f"unable to extract file id from {image_url} for user {user_id} due to {e}")
    if delete_file_id:
        try :
            service = dpp.get_drive_service(user_id)
        except Exception as e :
            logger.error(f"unable to get service for file deleted from the drive {delete_file_id} due to no servie from user {user_id} and {e}")
        if service :
            try :
                dpp.deleteFile(service,delete_file_id)
            except Exception as e :
                logger.error(f"unable to get file deleted from the drive {delete_file_id} due to no servie from user {user_id} and {e}")
    try :
        return post_query(ig_user_id,access_token,media_id,"photo")
    except Exception as e :
        logger.error(f"photo {media_id} is live but post_query failed for user {user_id} due to {e}")
        return media_id

def post_video(timmmm, user_id : str  ,access_token: str, ig_user_id: str, video_url: str, media_size: int, caption: str = "", as_reel: bool = True, cover_url: str = None,publish: bool = True, media_duration: int = 0, comment = "" , message = "" ) -> str:
    try :
        _validate_media_url(video_url)
    except Exception as e :
        logger.error(f"video url validation failed for user {user_id} due to {e}")
        return None
    neww = datetime.now(timezone.utc) + timedelta(hours=24)
    newww = datetime.now(timezone.utc) + timedelta(days=5)
    if timmmm is None or timmmm.tzinfo is None:
        logger.error(f"timmmm must be timezone-aware for user {user_id}")
        return None
    if cover_url is not None:
        if not as_reel:
            logger.error(f"cover_url (custom thumbnail) is only supported for Reels, user {user_id}")
            return None
        try :
            _validate_media_url(cover_url)
        except Exception as e :
            logger.error(f"cover url validation failed for user {user_id} due to {e}")
            return None
    try :
        caption = _check_caption(caption)
    except Exception as e :
        logger.error(f"caption check failed for user {user_id} due to {e}")
        return None
    if media_size is None or media_duration is None :
        logger.error(f"media_size or media_duration missing for video of user {user_id}")
        return None
    if media_size > MAX_VIDEO_BYTES:
        logger.error(f"Video exceeds max size of {MAX_VIDEO_BYTES} bytes for user {user_id}")
        return None
    if media_duration < MIN_VIDEO_SECONDS:
        logger.error(f"Video is shorter than the minimum of {MIN_VIDEO_SECONDS}s for user {user_id}")
        return None
    if as_reel:
        if media_duration > MAX_REEL_SECONDS:
            logger.error(f"Reel exceeds max duration of {MAX_REEL_SECONDS}s for user {user_id}")
            return None
    else:
        if media_duration > MAX_VIDEO_SECONDS:
            logger.error(f"Video exceeds max duration of {MAX_VIDEO_SECONDS}s for user {user_id}")
            return None
    if timmmm > neww  and timmmm < newww  and not publish:
        text111 =  f"{cover_url},{media_duration}"
        try :
            sccc.insert_post( user_id=ig_user_id, scheduled_time=timmmm, access_token=f"{comment},1234,+++x{message},1234,+++x{user_id}" , typeee="Reel_later" if as_reel else "Video_later", text1=as_reel, text2=text111, text3=caption, media_id=video_url, )
        except Exception as e :
            logger.error(f"unable to insert video for scheduling for user {user_id} due to {e}")
            return None
        return "Video added for scheduling"
    params = { "video_url": video_url, "caption": caption, "media_type": "REELS" if as_reel else "VIDEO", "access_token": access_token, }
    if cover_url is not None:
        params["cover_url"] = cover_url
    try :
        container = _post(f"{ig_user_id}/media", params)
    except Exception as e :
        logger.error(f"unable to build the container for video of user {user_id} due to {e}")
        return None
    if not container or "id" not in container :
        logger.error(f"container for video has no id for user {user_id} response {container}")
        return None
    creation_id = container["id"]
    try :
        wait_for_container(access_token, creation_id)
    except Exception as e :
        logger.error(f"video container {creation_id} did not finish processing for user {user_id} due to {e}")
        return None
    if not publish:
        try :
            sccc.insert_time(ig_user_id, creation_id, timmmm, access_token)
        except Exception as e :
            logger.error(f"unable to insert time for video container {creation_id} of user {user_id} due to {e}")
            return None
        return creation_id
    try :
        media_id = publish_container("video", access_token, ig_user_id, creation_id)
    except Exception as e :
        logger.error(f"unable to publish video container {creation_id} of user {user_id} due to {e}")
        return None
    if not media_id :
        logger.error(f"publish of video container {creation_id} returned no media id for user {user_id}")
        return None
    service = None
    try :
        delete_file_id = dpp.extract_file_id(video_url)
    except Exception as e :
        delete_file_id = None
        logger.error(f"unable to extract file id from {video_url} for user {user_id} due to {e}")
    if delete_file_id :
        try :
            service = dpp.get_drive_service(user_id)
        except Exception as e :
            logger.error(f"unable to get service for file deleted from the drive {delete_file_id} due to no servie from user {user_id} and {e}")
        if service :
            try :
                dpp.deleteFile(service,delete_file_id)
            except Exception as e :
                logger.error(f"unable to get file deleted from the drive {delete_file_id} due to no servie from user {user_id} and {e}")
    try :
        return post_query(ig_user_id,access_token,media_id,"video")
    except Exception as e :
        logger.error(f"video {media_id} is live but post_query failed for user {user_id} due to {e}")
        return media_id

def post_carousel(timmmm, user_id : str  ,access_token: str, ig_user_id: str,   media_size: list[int], media_duration: list[int], media_urls: list[str], is_video: list[bool], caption: str = "", publish: bool = True,comment = "" , message = "" ) -> str:
    try :
        if not isinstance(media_duration, list):
            media_duration = json.loads(media_duration[0])
        if not isinstance(media_urls, list):
            media_urls = json.loads(media_urls[0])
        if not isinstance(is_video, list):
            is_video = json.loads(is_video[0])
        if not isinstance(media_size, list):
            media_size = json.loads(media_size[0])
    except Exception as e :
        logger.error(f"unable to parse carousel inputs for user {user_id} due to {e}")
        return None
    if not (len(media_urls) == len(is_video) == len(media_size) == len(media_duration)):
        logger.error(f"media_urls, is_video, media_size, and media_duration must be the same length for user {user_id}")
        return None
    if not (2 <= len(media_urls) <= 10):
        logger.error(f"Carousels need 2-10 items, got {len(media_urls)} for user {user_id}")
        return None
    neww = datetime.now(timezone.utc) + timedelta(hours=24)
    newww = datetime.now(timezone.utc) + timedelta(days=5)
    if timmmm is None or timmmm.tzinfo is None:
        logger.error(f"timmmm must be timezone-aware for user {user_id}")
        return None
    try :
        caption = _check_caption(caption)
    except Exception as e :
        logger.error(f"caption check failed for user {user_id} due to {e}")
        return None
    for url, vid, siz, dura in zip(media_urls, is_video, media_size, media_duration):
        try :
            _validate_media_url(url)
        except Exception as e :
            logger.error(f"carousel url validation failed for {url} user {user_id} due to {e}")
            return None
        if vid:
            if siz > MAX_VIDEO_BYTES:
                logger.error(f"Video exceeds max size of {MAX_VIDEO_BYTES} bytes in carousel for user {user_id}")
                return None
            if dura > MAX_VIDEO_SECONDS:
                logger.error(f"Video exceeds max duration of {MAX_VIDEO_SECONDS}s in carousel for user {user_id}")
                return None
        else:
            if siz > MAX_PHOTO_BYTES:
                logger.error(f"Photo exceeds max size of {MAX_PHOTO_BYTES} bytes in carousel for user {user_id}")
                return None
    if timmmm > neww  and timmmm < newww  and not publish:
        combined = media_size + media_duration
        try :
            sccc.insert_post( user_id=ig_user_id, scheduled_time=timmmm, access_token=f"{comment},1234,+++x{message},1234,+++x{user_id}" , typeee="Carousel_later", text1=json.dumps(is_video), text2=json.dumps(combined), text3=caption, media_id=json.dumps(media_urls),)
        except Exception as e :
            logger.error(f"unable to insert carousel for scheduling for user {user_id} due to {e}")
            return None
        return "Carousel added for scheduling"
    child_ids = []
    for url, vid in zip(media_urls, is_video):
        params = {"is_carousel_item": "true", "access_token": access_token}
        if vid:
            params["media_type"] = "VIDEO"
            params["video_url"] = url
        else:
            params["image_url"] = url
        try :
            child = _post(f"{ig_user_id}/media", params)
        except Exception as e :
            logger.error(f"unable to build carousel child container for {url} user {user_id} due to {e}")
            return None
        if not child or "id" not in child :
            logger.error(f"carousel child container has no id for {url} user {user_id} response {child}")
            return None
        child_id = child["id"]
        if vid:
            try :
                wait_for_container(access_token, child_id)
            except Exception as e :
                logger.error(f"carousel child video container {child_id} did not finish processing for user {user_id} due to {e}")
                return None
        child_ids.append(child_id)
    params = {"media_type": "CAROUSEL", "children": ",".join(child_ids), "caption": caption, "access_token": access_token,}
    try :
        container = _post(f"{ig_user_id}/media", params)
    except Exception as e :
        logger.error(f"unable to build the carousel container for user {user_id} due to {e}")
        return None
    if not container or "id" not in container :
        logger.error(f"carousel container has no id for user {user_id} response {container}")
        return None
    creation_id = container["id"]
    if not publish:
        try :
            sccc.insert_time(ig_user_id, creation_id, timmmm, access_token)
        except Exception as e :
            logger.error(f"unable to insert time for carousel container {creation_id} of user {user_id} due to {e}")
            return None
        return creation_id
    try :
        media_id = publish_container('carousel', access_token, ig_user_id, creation_id)
    except Exception as e :
        logger.error(f"unable to publish carousel container {creation_id} of user {user_id} due to {e}")
        return None
    if not media_id :
        logger.error(f"publish of carousel container {creation_id} returned no media id for user {user_id}")
        return None
    service = None
    try :
        service = dpp.get_drive_service(user_id)
    except Exception as e :
        logger.error(f"unable to get service for carousel files deleted from the drive due to no servie from user {user_id} and {e}")
    if service :
        for media_url in media_urls :
            try :
                delete_file_id = dpp.extract_file_id(media_url)
            except Exception as e :
                logger.error(f"unable to extract file id from {media_url} for user {user_id} due to {e}")
                continue
            if not delete_file_id :
                continue
            try :
                dpp.deleteFile(service,delete_file_id)
            except Exception as e :
                logger.error(f"unable to get file deleted from the drive {delete_file_id} due to no servie from user {user_id} and {e}")
    try :
        return post_query(ig_user_id,access_token,media_id,"carousel")
    except Exception as e :
        logger.error(f"carousel {media_id} is live but post_query failed for user {user_id} due to {e}")
        return media_id

def post_story( timmmm, user_id : str  ,access_token: str, ig_user_id: str, media_size: int, media_url: str, is_video: bool = False, publish: bool = True, media_duration: int = 0) -> str:
    try :
        _validate_media_url(media_url)
    except Exception as e :
        logger.error(f"story url validation failed for user {user_id} due to {e}")
        return None
    neww = datetime.now(timezone.utc) + timedelta(hours=24)
    newww = datetime.now(timezone.utc) + timedelta(days=5)
    if timmmm is None or timmmm.tzinfo is None:
        logger.error(f"timmmm must be timezone-aware for user {user_id}")
        return None
    if media_size is None :
        logger.error(f"media_size missing for story of user {user_id}")
        return None
    if is_video:
        if media_size > MAX_VIDEO_BYTES:
            logger.error(f"Video exceeds max size of {MAX_VIDEO_BYTES} bytes for story of user {user_id}")
            return None
        if media_duration > MAX_STORY_SECONDS:
            logger.error(f"Story exceeds max duration of {MAX_STORY_SECONDS}s for user {user_id}")
            return None
    else:
        if media_size > MAX_PHOTO_BYTES:
            logger.error(f"Photo exceeds max size of {MAX_PHOTO_BYTES} bytes for story of user {user_id}")
            return None
    if timmmm > neww  and timmmm < newww  and not publish:
        try :
            sccc.insert_post( user_id=ig_user_id, scheduled_time=timmmm, access_token=f"{user_id}", typeee="Story_later", text1=is_video, text2=media_duration if is_video else 0, text3="", media_id=media_url, )
        except Exception as e :
            logger.error(f"unable to insert story for scheduling for user {user_id} due to {e}")
            return None
        return "Story Added For scheduling"
    params = {"media_type": "STORIES", "access_token": access_token}
    if is_video:
        params["video_url"] = media_url
    else:
        params["image_url"] = media_url
    try :
        container = _post(f"{ig_user_id}/media", params)
    except Exception as e :
        logger.error(f"unable to build the container for story of user {user_id} due to {e}")
        return None
    if not container or "id" not in container :
        logger.error(f"container for story has no id for user {user_id} response {container}")
        return None
    creation_id = container["id"]
    if is_video:
        try :
            wait_for_container(access_token, creation_id)
        except Exception as e :
            logger.error(f"story container {creation_id} did not finish processing for user {user_id} due to {e}")
            return None
    if not publish:
        try :
            sccc.insert_time(ig_user_id, creation_id, timmmm, access_token)
        except Exception as e :
            logger.error(f"unable to insert time for story container {creation_id} of user {user_id} due to {e}")
            return None
        return creation_id
    try :
        media_id = publish_container("story", access_token, ig_user_id, creation_id)
    except Exception as e :
        logger.error(f"unable to publish story container {creation_id} of user {user_id} due to {e}")
        return None
    if not media_id :
        logger.error(f"publish of story container {creation_id} returned no media id for user {user_id}")
        return None
    service = None
    try :
        delete_file_id = dpp.extract_file_id(media_url)
    except Exception as e :
        delete_file_id = None
        logger.error(f"unable to extract file id from {media_url} for user {user_id} due to {e}")
    if delete_file_id :
        try :
            service = dpp.get_drive_service(user_id)
        except Exception as e :
            logger.error(f"unable to get service for file deleted from the drive {delete_file_id} due to no servie from user {user_id} and {e}")
        if service :
            try :
                dpp.deleteFile(service,delete_file_id)
            except Exception as e :
                logger.error(f"unable to get file deleted from the drive {delete_file_id} due to no servie from user {user_id} and {e}")
    try :
        return story_query(ig_user_id,access_token,media_id,"story")
    except Exception as e :
        logger.error(f"story {media_id} is live but story_query failed for user {user_id} due to {e}")
        return media_id

def get_media_insights(media_id, access_token, story ):
    metrics = ("views","reach", "replies","shares","likes","navigation","profile_activity") if story else ("views","reach","likes","comments","saved","shares","total_interactions","profile_activity","follows","caption","timestamp")    
    if not access_token:
        return {"success": False, "data": None, "error": f"missing access_token for {media_id}"}
    url = f"{BASE_URL}/{media_id}/insights"
    params = {"metric": ",".join(metrics), "access_token": access_token}
    try:
        response = session.get(url, params=params, timeout=5)
        payload = response.json()
    except requests.RequestException as e:
        return {"success": False, "data": None, "error": f"request failed for {media_id}: {e}"}
    except ValueError as e:
        return {"success": False, "data": None, "error": f"response was not valid JSON for {media_id}: {e}"}
    if "error" in payload:
        return {"success": False, "data": None, "error": f"API error for {media_id}: {payload['error']}"}
    result = {}
    try:
        for item in payload.get("data", []):
            name = item.get("name")
            values = item.get("values", [])
            if name and values:
                result[name] = values[0].get("value")
    except (KeyError, IndexError, TypeError) as e:
        return {"success": False, "data": None, "error": f"unexpected response shape for {media_id}: {e}"}
    return {"success": True, "data": result, "error": None}

def reply_to_comment(comment_id, message, access_token):
    if not access_token:
        return {"success": False, "data": None, "error": f"missing access_token for {comment_id}"}
    if not message:
        return {"success": False, "data": None, "error": f"missing message for {comment_id}"}
    url = f"{BASE_URL}/{comment_id}/replies"
    params = {"message": message, "access_token": access_token}
    try:
        response = session.post(url, params=params, timeout=5)
        payload = response.json()
    except requests.RequestException as e:
        return {"success": False, "data": None, "error": f"request failed for {comment_id}: {e}"}
    except ValueError as e:
        return {"success": False, "data": None, "error": f"response was not valid JSON for {comment_id}: {e}"}
    if "error" in payload:
        return {"success": False, "data": None, "error": f"API error for {comment_id}: {payload['error']}"}
    reply_id = payload.get("id")
    if not reply_id:
        return {"success": False, "data": None, "error": f"unexpected response shape for {comment_id}: {payload}"}
    return {"success": True, "data": {"id": reply_id}, "error": None}

def send_message(recipient_id, message, access_token):
    if not access_token:
        return {"success": False, "data": None, "error": f"missing access_token for {recipient_id}"}
    if not message:
        return {"success": False, "data": None, "error": f"missing message for {recipient_id}"}
    url = f"{BASE_URL}/me/messages"
    params = {"access_token": access_token}
    body = {"recipient": {"id": recipient_id},"message": {"text": message}}
    try:
        response = session.post(url, params=params, json=body, timeout=5)
        payload = response.json()
    except requests.RequestException as e:
        return {"success": False, "data": None, "error": f"request failed for {recipient_id}: {e}"}
    except ValueError as e:
        return {"success": False, "data": None, "error": f"response was not valid JSON for {recipient_id}: {e}"}
    if "error" in payload:
        return {"success": False, "data": None, "error": f"API error for {recipient_id}: {payload['error']}"}
    message_id = payload.get("message_id")
    recipient = payload.get("recipient_id")
    if not message_id:
        return {"success": False, "data": None, "error": f"unexpected response shape for {recipient_id}: {payload}"}
    return {"success": True, "data": {"message_id": message_id, "recipient_id": recipient}, "error": None}

def story_schedule(ig_user_id,hour,media_id,access_token):
    access_token = refresh_token11(ig_user_id,access_token)
    one_hour_before = (datetime.now(timezone.utc)).isoformat()
    meta_resp = session.get(f"https://graph.instagram.com/{media_id}", params={ "fields": "id,media_type,media_product_type,thumbnail_url,timestamp,permalink", "access_token": access_token,},timeout=10,).json()
    insights_resp = session.get(f"https://graph.instagram.com/{media_id}/insights",params={"metric": "views,reach,replies,shares,follows","access_token": access_token,},timeout=10,).json()
    nav_resp = session.get(f"https://graph.instagram.com/{media_id}/insights",params={"metric": "navigation","breakdown": "story_navigation_action_type","access_token": access_token,},timeout=10,).json()
    profile_resp = session.get(f"https://graph.instagram.com/{media_id}/insights",params={"metric": "profile_activity","breakdown": "action_type","access_token": access_token,},timeout=10,).json()
    flat_metrics = {item["name"]: item["values"][0]["value"] for item in insights_resp.get("data", [])}
    return f'{media_id},{flat_metrics.get("views")},,{flat_metrics.get("reach")},{flat_metrics.get("replies")},{flat_metrics.get("shares")},{nav_resp.get("data", [{}])[0].get("total_value", {}).get("breakdowns", [])},{flat_metrics.get("follows")},{profile_resp.get("data", [{}])[0].get("total_value", {}).get("breakdowns", [])},{hour},{meta_resp.get("thumbnail_url")},{one_hour_before}'

def publish_container(typee,access_token: str, ig_user_id: str, creation_id: str) -> str:
    access_token = refresh_token11(ig_user_id,access_token)
    published = _post(f"{ig_user_id}/media_publish", {"creation_id": creation_id, "access_token": access_token})
    return published["id"] if published["id"] else None 

def get_media_analytics(ig_user_id , media_id,access_token):
    access_token = refresh_token11(ig_user_id,access_token)
    one_hour_before = (datetime.now(timezone.utc)).isoformat()
    meta_resp = session.get(f"https://graph.instagram.com/{media_id}",params={"fields": "id,media_type,media_product_type,thumbnail_url,timestamp,permalink", "access_token": access_token,},timeout=10,).json()
    media_type = meta_resp.get("media_type")
    flat_metrics_list = ["views", "saved", "shares", "total_interactions", "follows"]
    if media_type == "VIDEO" or meta_resp.get("media_product_type") == "REELS":
        flat_metrics_list += ["likes", "comments"]
    insights_resp = session.get(f"https://graph.instagram.com/{media_id}/insights",params={"metric": ",".join(flat_metrics_list),"access_token": access_token,},timeout=10,).json()
    flat_metrics = {item["name"]: item["values"][0]["value"] for item in insights_resp.get("data", [])}
    profile_resp = session.get(f"https://graph.instagram.com/{media_id}/insights", params={"metric": "profile_activity", "breakdown": "action_type", "access_token": access_token,},timeout=10,).json()
    return f'{media_id},{flat_metrics.get("views")},{flat_metrics.get("likes")},{flat_metrics.get("comments")},{flat_metrics.get("saved")},{flat_metrics.get("shares")},{flat_metrics.get("total_interactions")},{profile_resp.get("data", [{}])[0].get("total_value", {}).get("breakdowns", [])},{one_hour_before},{flat_metrics.get("follows")},{meta_resp.get("thumbnail_url")}'

def story_query(user_id,access_token,media_id,typee):
    for i in range(22):
        timesss = (datetime.now(timezone.utc) + timedelta(hours=i+1)).isoformat()
        sccc.insert__story(user_id, timesss, access_token,media_id,i,typee)

def post_query(user_id,access_token,media_id,typee):
    for i in range(10): 
        timesss = (datetime.now(timezone.utc) + timedelta(days=(i))).isoformat()
        sccc.insert__story1(user_id, timesss, access_token,media_id,typee)

if __name__ == "__main__":
    print("hi")