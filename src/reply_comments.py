import os
import re
import csv
import json
from google import genai
from youtube_uploader import get_authenticated_youtube_service

ENGINE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ENGINE_DIR, "config.json")
VAULT_PATH = os.path.join(ENGINE_DIR, "product_vault.json")
REPLIED_LOG_PATH = os.path.join(ENGINE_DIR, "replied_comments.json")
MASTER_CSV_PATH = r"D:\Gadgets Finder HQ\MASTER_PRODUCTS_TRACKER.csv"
CLOUD_CSV_PATH = os.path.join(ENGINE_DIR, "data", "MASTER_PRODUCTS_TRACKER.csv")


def load_json(path, default, strict=False):
    """Missing file -> default. Corrupt/unreadable file -> default, unless strict=True,
    in which case it raises so a damaged state file can never silently reset to empty."""
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        if strict:
            raise RuntimeError(f"Corrupt/unreadable JSON state file {path}: {e}") from e
        return default


def save_json(path, data):
    """Atomic write: temp file + os.replace, so a crash can't leave half-written JSON."""
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def get_tracked_videos():
    """Collects {video_id: {product_name, affiliate_url}} from product_vault.json and MASTER_PRODUCTS_TRACKER.csv."""
    tracked = {}
    vault = load_json(VAULT_PATH, {})
    for entry in vault.get("history", []):
        yt = entry.get("youtube_upload") or {}
        vid = entry.get("video_id") or yt.get("video_id")
        if not vid and yt.get("video_url"):
            m = re.search(r"(?:shorts/|watch\?v=)([A-Za-z0-9_-]{11})", yt["video_url"])
            if m:
                vid = m.group(1)
        if vid and entry.get("affiliate_url"):
            tracked[vid] = {
                "product_name": entry.get("product_name", "this product"),
                "affiliate_url": entry["affiliate_url"],
                "needs_initial_comment": bool(
                    entry.get("publish_at")
                    or entry.get("status") == "Scheduled"
                    or yt.get("comment_id") is None
                ),
            }

    csv_path = MASTER_CSV_PATH if os.path.exists(MASTER_CSV_PATH) else CLOUD_CSV_PATH
    if os.path.exists(csv_path):
        try:
            with open(csv_path, "r", encoding="utf-8") as f:
                for row in csv.reader(f):
                    if len(row) >= 8:
                        m = re.search(r"https?://(?:www\.)?youtube\.com/(?:shorts/|watch\?v=)([A-Za-z0-9_-]{11})", row[7])
                        if m:
                            vid = m.group(1)
                            aff = row[5].strip() or row[4].strip()
                            if vid not in tracked and aff:
                                tracked[vid] = {
                                    "product_name": row[3].strip() or "this product",
                                    "affiliate_url": aff,
                                    "needs_initial_comment": True,
                                }
        except Exception:
            pass

    return tracked


def generate_fast_reply(product_name, affiliate_url, viewer_comment, gemini_api_key):
    """Generates a natural, context-aware reply tailored to the viewer's exact comment."""
    client = genai.Client(api_key=gemini_api_key) if gemini_api_key else genai.Client()
    prompt = (
        f"You are the friendly creator of '@thegadgetsfinder' replying to a YouTube comment on your video about '{product_name}'.\n"
        f"Viewer's exact comment: \"{viewer_comment}\"\n\n"
        f"Instructions:\n"
        f"1. Read their exact comment and reply specifically to what THEY said or asked — do NOT give a generic template.\n"
        f"   - If they ask for the price/deal: mention prices change on Amazon and tell them to check today's live price at the link.\n"
        f"   - If they ask a product question (how it works, material, compatibility, etc.): answer that exact question clearly in 1 short sentence first.\n"
        f"   - If they leave praise or emojis (e.g., 'Cool!', 'Need this'): thank/agree with them warmly first.\n"
        f"2. Match the viewer's language if they comment in another language (e.g., Urdu/Hindi/Spanish), otherwise use casual, natural English.\n"
        f"3. Do NOT include any URL or link. The Amazon link is appended automatically right after your text.\n"
        f"4. Write your text so it ends naturally (period or exclamation), because a pointing emoji and the link follow it automatically.\n"
        f"   You may use at most ONE emoji inside the sentence, but NEVER use 🛒 👇 👆 👉 👈 and never put any emoji at the very end.\n"
        f"5. Do NOT include any c8ke.me link or 'As an Amazon Associate' disclosure.\n"
        f"6. Keep it concise (1-2 sentences max). Output ONLY the reply text."
    )
    for model_name in ("gemini-2.5-flash", "gemini-2.0-flash"):
        try:
            res = client.models.generate_content(model=model_name, contents=prompt)
            reply = res.text.strip().replace('"', "")
            return compose_reply(reply, affiliate_url)
        except Exception:
            continue
    return compose_reply("Thanks for checking it out! You can check the details & current deal here.", affiliate_url)


POINTER = "🛒👉"  # link sits to the RIGHT of the emoji, so the hand points right


def compose_reply(model_text, affiliate_url, max_len=300):
    """Builds the final comment as: <text> 🛒👉 <affiliate_url>.
    Strips any URLs and pointing/cart emojis the model added so the layout is always consistent,
    and so a viewer's comment can't smuggle other links into our reply via the AI."""
    text = re.sub(r"https?://\S+|www\.\S+", "", model_text or "")
    text = re.sub(r"[\U0001F447\U0001F446\U0001F449\U0001F448\U0001F6D2]\uFE0F?", "", text)  # 👇 👆 👉 👈 🛒
    text = re.sub(r"\s+", " ", text).strip().rstrip(":-–— ")
    if len(text) > max_len:
        text = text[:max_len].rsplit(" ", 1)[0].rstrip(",;:- ") + "…"
    if not text:
        text = "Thanks for checking it out! You can see the details & current deal here."
    return f"{text} {POINTER} {affiliate_url}"


def run_comment_responder():
    tracked = get_tracked_videos()
    if not tracked:
        print("[Comment Responder] No tracked videos found. Exiting.")
        return

    youtube = get_authenticated_youtube_service()
    ch_res = youtube.channels().list(mine=True, part="id").execute()
    my_channel_id = ch_res["items"][0]["id"] if ch_res.get("items") else None

    replied_log = load_json(REPLIED_LOG_PATH, {"replied_ids": []}, strict=True)
    if not isinstance(replied_log, dict) or not isinstance(replied_log.get("replied_ids", []), list):
        raise RuntimeError(f"Unexpected structure in {REPLIED_LOG_PATH}; refusing to continue to avoid duplicate replies.")
    replied_set = set(replied_log.get("replied_ids", []))
    seeded_set = set(replied_log.get("seeded_videos", []))
    initial_replied_count = len(replied_set)

    pending_replies = []
    list_failures = 0

    # 1. Check only the latest 15 unseeded videos for initial affiliate comment (saves ~95% YouTube API quota)
    recent_unseeded = [
        (vid, info) for vid, info in list(tracked.items())[-15:]
        if info.get("needs_initial_comment") and vid not in seeded_set
    ]
    for vid, info in recent_unseeded:
        try:
            res = youtube.commentThreads().list(
                part="snippet",
                videoId=vid,
                maxResults=20,
                textFormat="plainText",
            ).execute()
        except Exception as e:
            print(f"[Comment Responder] Initial comment check deferred for {vid}: {e}")
            continue
        has_own_top = any(
            it["snippet"]["topLevelComment"]["snippet"].get("authorChannelId", {}).get("value") == my_channel_id
            for it in res.get("items", [])
        )
        if has_own_top:
            seeded_set.add(vid)
            replied_log["seeded_videos"] = sorted(seeded_set)
            save_json(REPLIED_LOG_PATH, replied_log)
        else:
            try:
                init_msg = f"🛒 Grab '{info['product_name']}' on Amazon 👉 {info['affiliate_url']}"
                youtube.commentThreads().insert(
                    part="snippet",
                    body={"snippet": {"videoId": vid, "topLevelComment": {"snippet": {"textOriginal": init_msg}}}},
                ).execute()
                seeded_set.add(vid)
                replied_log["seeded_videos"] = sorted(seeded_set)
                save_json(REPLIED_LOG_PATH, replied_log)
                print(f"✅ [Comment Responder] Posted initial affiliate comment on newly-Public {vid}")
            except Exception as seed_err:
                print(f"⚠️ [Comment Responder] Initial comment deferred for {vid}: {seed_err}")

    # 2. Fetch latest 100 comments across the ENTIRE channel in 1 API call (1 quota unit instead of 180+)
    try:
        ch_threads = youtube.commentThreads().list(
            part="snippet,replies",
            allThreadsRelatedToChannelId=my_channel_id,
            maxResults=100,
            order="time",
            textFormat="plainText",
        ).execute()
    except Exception as e:
        raise RuntimeError(f"Could not list channel comments (auth/quota/API problem): {e}") from e

    for item in ch_threads.get("items", []):
        top = item["snippet"]["topLevelComment"]
        cid = top["id"]
        top_snip = top["snippet"]
        vid = top_snip.get("videoId") or item["snippet"].get("videoId")
        info = tracked.get(vid)
        if not info:
            continue
        author_id = top_snip.get("authorChannelId", {}).get("value")

        if cid in replied_set or (my_channel_id and author_id == my_channel_id):
            continue

        already_replied_on_yt = any(
            r["snippet"].get("authorChannelId", {}).get("value") == my_channel_id
            for r in item.get("replies", {}).get("comments", [])
        )
        if already_replied_on_yt:
            replied_set.add(cid)
            continue

        pending_replies.append({
            "comment_id": cid,
            "video_id": vid,
            "text": top_snip.get("textDisplay", ""),
            "product_name": info["product_name"],
            "affiliate_url": info["affiliate_url"],
        })

    # Zero-token early exit if no new unanswered comments exist
    if not pending_replies:
        if len(replied_set) > initial_replied_count:
            replied_log["replied_ids"] = sorted(replied_set)
            save_json(REPLIED_LOG_PATH, replied_log)
        print("[Comment Responder] No new unanswered viewer comments. Exiting with 0 AI tokens.")
        return

    config = load_json(CONFIG_PATH, {})
    gemini_key = config.get("gemini_api_key")

    reply_ok = 0
    reply_failed = 0
    for item in pending_replies:
        reply_text = generate_fast_reply(
            item["product_name"],
            item["affiliate_url"],
            item["text"],
            gemini_key,
        )
        try:
            youtube.comments().insert(
                part="snippet",
                body={
                    "snippet": {
                        "parentId": item["comment_id"],
                        "textOriginal": reply_text,
                    }
                },
            ).execute()
            replied_set.add(item["comment_id"])
            reply_ok += 1
            # Persist immediately so a later crash can't cause duplicate replies on the next run.
            replied_log["replied_ids"] = sorted(replied_set)
            save_json(REPLIED_LOG_PATH, replied_log)
            print(f"✅ [Comment Responder] Replied to {item['comment_id']} on {item['video_id']}")
        except Exception as e:
            reply_failed += 1
            print(f"⚠️ [Comment Responder] Failed replying to {item['comment_id']}: {e}")

    replied_log["replied_ids"] = sorted(replied_set)
    save_json(REPLIED_LOG_PATH, replied_log)

    if reply_failed and not reply_ok:
        raise RuntimeError(f"All {reply_failed} reply attempts failed (check OAuth token / YouTube quota).")


if __name__ == "__main__":
    import datetime
    import io
    import sys
    import traceback
    from contextlib import redirect_stdout, redirect_stderr

    log_file = os.path.join(ENGINE_DIR, "comment_responder.log")
    buf = io.StringIO()
    failure = None
    try:
        with redirect_stdout(buf), redirect_stderr(buf):
            run_comment_responder()
    except Exception:
        failure = traceback.format_exc()

    out = buf.getvalue()
    if out:
        print(out, end="")

    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(log_file, "a", encoding="utf-8") as lf:
            if failure:
                lf.write(f"[{ts}] [ERROR] {failure.strip()}\n")
            else:
                lf.write(f"[{ts}] {out.strip() or 'Done'}\n")
    except Exception:
        pass  # logging must never mask the real result

    if failure:
        last_line = failure.strip().splitlines()[-1]
        print(f"::error title=Comment Responder FAILED::{last_line}")  # GitHub Actions annotation
        print(failure, file=sys.stderr)
        sys.exit(1)  # non-zero exit => Action turns red + GitHub emails you
