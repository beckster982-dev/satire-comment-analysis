#Test
import argparse
import sys
import csv
import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_URL = "https://www.googleapis.com/youtube/v3/commentThreads"
API_KEY = os.environ["YT_API_KEY"]

CONFIG_FILE = Path("config/videos.csv")
EVENT_START = "2026-10-23T00:00:00Z"
WINDOW_DAYS = 14
COMMENT_CAP = 500 
SEED = 42
MAX_RETRIES = 3

OUTPUT_DIR = Path("data/raw")
REPORT_DIR = OUTPUT_DIR / "reports"
RUN_DIR = OUTPUT_DIR / "runs"
CONSECUTIVE_BEFORE_REQUIRED = 25
IN_PAGE_JUMP_TOLERANCE = 2

fields = (
    "nextPageToken,items(id,snippet(videoId,"
    "topLevelComment(id,snippet(textDisplay,publishedAt,likeCount))))"
) #Never requests author names or profile images, only comment text, date, and like count.

class quotaexceedederror(Exception):
    "Daily Quota is exceeded."
class commentdisablederror(Exception):
    "Comments are disabled on this video"
class autherror(Exception):
    "Key is missing or invalid"

def to_dt(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))

def fmt(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

def get_page(video_id, page_token=None, fail_after_page=None, page_counter=None): #Failture hook included to see how processes errors.
    if fail_after_page is not None and page_counter is not None:
        if page_counter[0] >= fail_after_page:
            raise quotaexceedederror(f"*test quota exhaustion fails after {fail_after_page} pages.")
    
    params = {
        "part": "snippet",
        "videoId": video_id,
        "order": "time",
        "maxResults": 100,
        "textFormat": "plainText",
        "fields": fields,
        "key": API_KEY,
    }
    if page_token:
        params["pageToken"] = page_token #next page
    url = f"{API_URL}?{urllib.parse.urlencode(params)}"

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                if page_counter is not None:
                    page_counter[0] += 1
                return json.load(response)
        except urllib.error.HTTPError as e:
            try:
                body = json.load(e)
                reason = body["error"]["errors"][0].get("reason", "")
            except Exception:
                reason = ""
            if reason == "quotaExceeded":
                raise quotaexceedederror("Quota exceeded for YouTube Data API.")
            if reason == "commentsDisabled":
                raise commentdisablederror("Comments are disabled for this video.")
            if reason in ("keyInvalid", "keyExpired", "accessNotConfigured", "ipRefererBlocked"):
                raise autherror(f"Key problem ({reason})")
            if e.code >= 500 and attempt < MAX_RETRIES:
                time.sleep(5 * attempt)  # backoff for server errors
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < MAX_RETRIES:
                time.sleep(5 * attempt)  #  backoff for network errors
                continue
            raise

def load_saved(path):
    saved = {}
    prior_duplicates = 0
    if path.exists():
        text = path.read_text(encoding="utf-8")
        rows = text.splitlines()
        repair = bool(text) and not text.endswith("\n")
        for i, line in enumerate(rows):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                if i == len(rows) - 1:
                    repair = True
                    continue
                raise
            if record["comment_id"] in saved:
                prior_duplicates += 1
            saved[record["comment_id"]] = record
        if repair:
            with open(path, "w", encoding="utf-8") as f:
                for record in saved.values():
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return saved, prior_duplicates

def collect_video(video_id, channel_name, channel_type, fail_after_page=None):
    start_dt = to_dt(EVENT_START)
    end_dt = start_dt + timedelta(days=WINDOW_DAYS)
    time_retrieved = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    progress_path = OUTPUT_DIR / f"{video_id}_progress.jsonl"
    final_path = OUTPUT_DIR / f"{video_id}.jsonl"
    review_path = OUTPUT_DIR / f"{video_id}_review.jsonl"
    report_path = REPORT_DIR / f"{video_id}_report.json"

    comments, duplicates = load_saved(progress_path)
    resumed = len(comments) > 0 
    already_saved = 0
    seen_this_run = set()
    before_window = after_window = pages = 0
    page_log = []
    ordering_issues = []
    consecutive_before = 0
    stopped_on_window = False
    prev_page_newest = None
    page_counter = [0]
    page_token = None

    with open(progress_path, "a", encoding="utf-8") as out:
        while True:
            data = get_page(video_id, page_token, fail_after_page, page_counter)
            pages += 1
            page_times = []

            for item in data.get("items", []):
                top_comment = item["snippet"]["topLevelComment"]
                comment_id = top_comment["id"]
                published_at = to_dt(top_comment["snippet"]["publishedAt"])
                page_times.append(published_at)

                if comment_id in seen_this_run:
                    duplicates += 1
                    continue
                seen_this_run.add(comment_id)

                if published_at >= end_dt:
                    after_window += 1
                    consecutive_before = 0
                elif published_at < start_dt:
                    before_window += 1
                    consecutive_before += 1
                elif comment_id in comments:
                    already_saved += 1
                    consecutive_before = 0
                else:
                    consecutive_before = 0
                    record = {
                        "comment_id": comment_id,
                        "video_id": item["snippet"]["videoId"],
                        "channel_name": channel_name,
                        "channel_type": channel_type,
                        "text": top_comment["snippet"]["textDisplay"],
                        "published_at": top_comment["snippet"]["publishedAt"],
                        "like_count": top_comment["snippet"].get("likeCount", 0),
                        "retrieved_at": time_retrieved,
                    }
                    comments[comment_id] = record
                    out.write(json.dumps(record, ensure_ascii=False) + "\n")

            out.flush()  # Ensure data is saved in error
            os.fsync(out.fileno())

            if page_times:
                newest, oldest = max(page_times), min(page_times)
                jumps = sum(1 for i in range(1, len(page_times))
                            if page_times[i] > page_times[i - 1])
                page_log.append({"page": pages, "items": len(page_times),
                                 "newest": fmt(newest), "oldest": fmt(oldest),
                                 "forward_jumps": jumps})
                if jumps > IN_PAGE_JUMP_TOLERANCE:
                    ordering_issues.append(f"page {pages}: {jumps} forward jumps in one page")

                if prev_page_newest is not None and newest > prev_page_newest:
                    ordering_issues.append(
                        f"page {pages}: newest {fmt(newest)} is newer than previous "
                        f"page's newest {fmt(prev_page_newest)}")
                prev_page_newest = newest

            page_token = data.get("nextPageToken")
            if consecutive_before >= CONSECUTIVE_BEFORE_REQUIRED:
                stopped_on_window = True
                break
            if not page_token:
                break
    needs_review = len(ordering_issues) > 0
    warnings = []
    if not stopped_on_window:
        warnings.append("reached end")
    if not comments:
        warnings.append("zero comments in window")

    ids = sorted(comments.keys())
    sampled = ids
    if len(ids) > COMMENT_CAP:
        sampled = sorted(random.Random(SEED).sample(ids, COMMENT_CAP))
    target = review_path if needs_review else final_path
    
    report = {
        "video_id": video_id,
        "channel_name": channel_name,
        "channel_type": channel_type,
        "status": "needs_review" if needs_review else "completed",
        "needs_review_reasons": ["ordering"] if needs_review else [],
        "warnings" : warnings,
        "resumed" : resumed,
        "retrieved_at": time_retrieved,
        "window_start": EVENT_START,
        "window_end": fmt(end_dt),
        "sample_seed": SEED,
        "consecutive_before_required": CONSECUTIVE_BEFORE_REQUIRED,
        "stopped_on_window_boundary": stopped_on_window,
        "api_calls": pages,
        "comments_window": len(comments),
        "comments_collected": len(sampled),
        "duplicates": duplicates,
        "before_window": before_window,
        "after_window": after_window,
        "already_saved": already_saved,
        "window_comment_ids": ids,
        "page_log": page_log,
        "ordering_issues": ordering_issues,
        "ordering_ok": len(ordering_issues) == 0,
        "output_file": str(target),
    }
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    tmp = target.with_name(target.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for comment_id in sampled:
            f.write(json.dumps(comments[comment_id], ensure_ascii=False) + "\n")
    os.replace(tmp, target)

    if not needs_review:
        progress_path.unlink(missing_ok=True)
        review_path.unlink(missing_ok=True)
   
    print(f"Video {video_id}: In window: {len(comments)} comments, collected: {len(sampled)} comments, duplicates: {duplicates}, before window: {before_window}, after window: {after_window}, already saved: {already_saved}, API calls: {pages}, status: {report['status']}")
    print(f"Comments saved to {target}")
    if warnings:
        print(f"warnings: {', '.join(warnings)}")
    if needs_review:
        print("NEEDS REVIEW (ordering):")
        for issue in ordering_issues[:5]:
            print(f"{issue}")
    return report
def build_manifest(config_rows, run_events):
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    videos_out = []

    for row in config_rows:
        video_id = row["video_id"]
        report_path = REPORT_DIR / f"{video_id}_report.json"
        
        if report_path.exists():
            with open(report_path, encoding="utf-8") as f:
                report = json.load(f)
            status = report.get("status")
            out_file = report.get("output_file")
            if status == "completed" and out_file and not Path(out_file).exists():
                status = "report_without_output"

            videos_out.append({
                "video_id": video_id,
                "channel_name": report.get("channel_name"),
                "channel_type": report.get("channel_type"),
                "status": status,
                "needs_review_reasons": report.get("needs_review_reasons", []),
                "warnings": report.get("warnings", []),
                "retrieved_at": report.get("retrieved_at"),
                "api_calls": report.get("api_calls"),
                "comments_window": report.get("comments_window"),
                "comments_collected": report.get("comments_collected"),
                "duplicates": report.get("duplicates"),
                "before_window": report.get("before_window"),
                "after_window": report.get("after_window"),
                "ordering_ok": report.get("ordering_ok"),
                "output_file": out_file,
            })
        else:
            videos_out.append({
                "video_id": video_id,
                "channel_name": row.get("channel_name"),
                "channel_type": row.get("channel_type"),
                "status": run_events.get(video_id, "not_collected"),
            })
    counts = {}
    for v in videos_out:
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    
    manifest = {
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_start": EVENT_START,
        "window_days": WINDOW_DAYS,
        "comment_cap": COMMENT_CAP,
        "sample_seed": SEED,
        "videos_in_config": len(config_rows),
        "status_counts": counts,
        "comments_disabled_count": counts.get("comments_disabled", 0),
        "total_comments_collected": sum(v.get("comments_collected") or 0 for v in videos_out),
        "total_api_calls": sum(v.get("api_calls") or 0 for v in videos_out),
        "videos": videos_out,
    }
    with open(OUTPUT_DIR / "run_manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    with open(RUN_DIR / f"run_{stamp}.json", "w", encoding="utf-8") as f:
        json.dump({"run_at": manifest["built_at"], "events": run_events}, f, indent=2)
    return manifest

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(CONFIG_FILE))
    parser.add_argument(
        "--fail-after-page", type=int, default = None,
        help = "Siumlate quota error after N pages"
    )
    args = parser.parse_args()

    if not API_KEY:
        print("YT_API_KEY is not set in the environment.")
        sys.exit(1)

    with open(args.config, newline='', encoding='utf-8') as f:
        videos = list(csv.DictReader(f))

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    run_events = {}

    for video in videos:
        video_id = video['video_id']
        final_path = OUTPUT_DIR / f"{video_id}.jsonl"

        if final_path.exists():
            print(f"Skipping video {video_id} as it is already completed.")
            run_events[video_id] = "skipped_already_done"
            continue
        
        try:
            collect_video(video_id, video["channel_name"], video["channel_type"],
                          fail_after_page=args.fail_after_page)
            run_events[video_id] = "collected_this_run"
        except commentdisablederror:
            print(f"{video_id}: comments disabled, continuing")
            run_events[video_id] = "comments_disabled"
            with open(REPORT_DIR / f"{video_id}_report.json", "w", encoding="utf-8") as f:
                json.dump({
                    "video_id": video_id,
                    "channel_name": video["channel_name"],
                    "channel_type": video["channel_type"],
                    "status": "comments_disabled",
                }, f, indent=2)
        except quotaexceedederror:
            print(f"{video_id}: quota exceeded, stopping run. Progress saved. Re-run later to resume.")
            run_events[video_id] = "quota_exceeded"
            break
        except autherror as e:
            print(f"{video_id}: {e} Stopping run.")
            run_events[video_id] = "auth_error"
            break
        except Exception as e:
            print(f"{video_id}: error: {e}")
            run_events[video_id] = f"error: {e}"
   
    manifest = build_manifest(videos, run_events)
    print(f"Run manifest saved to {OUTPUT_DIR / 'run_manifest.json'}")
    print(f"Manifest: {manifest['videos_in_config']} videos, "
          f"{manifest['total_comments_collected']} comments, "
          f"{manifest['total_api_calls']} API calls. {manifest['status_counts']}")
    
if __name__ == "__main__": #run file only if called directly, not imported.
    main()