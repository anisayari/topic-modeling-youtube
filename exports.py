"""Read completed local exports without trusting stale summary counters."""

import json
import stat
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path


def valid_video_id(value):
    return isinstance(value, str) and bool(value) and all(c.isalnum() or c in '-_' for c in value)


def regular_file(path):
    try:
        meta = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
        return None
    return meta


def metadata(path):
    if not regular_file(path):
        return {}
    try:
        with path.open(encoding='utf-8-sig') as source:
            data = json.load(source)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def read_video(path):
    data = metadata(path)
    comments = data.get('comments')
    if (data.get('video_id') != path.stem or not valid_video_id(path.stem)
            or data.get('error') or not isinstance(comments, list)
            or not all(isinstance(item, dict) for item in comments)):
        return None
    data['comment_count'] = len(comments)
    return data


def video_paths(channel):
    channel = Path(channel)
    directory = channel / 'videos'
    if channel.is_symlink() or directory.is_symlink() or not directory.is_dir():
        return
    for path in sorted(directory.glob('*.json')):
        meta = regular_file(path)
        if meta is not None:
            yield path, meta


@lru_cache(maxsize=4096)
def _count(path, fingerprint):
    # Cache only the number. Never retain comment bodies between requests.
    data = read_video(path)
    return data['comment_count'] if data is not None else None


def inventory(channel):
    counts = {}
    size = 0
    incomplete = 0
    for path, meta in video_paths(channel):
        size += meta.st_size
        count = _count(path, (meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns))
        if count is None:
            incomplete += 1
        else:
            counts[path.stem] = count
    return counts, size, incomplete


def details(channel, compact=False):
    """Provide optional chart aggregates without sending personal comment data."""
    info = metadata(channel / 'info.json')
    videos = []
    timeline = Counter()
    replies = 0
    incomplete = 0
    for path, _ in video_paths(channel):
        video = read_video(path)
        if video is None:
            incomplete += 1
            continue
        if compact:
            for comment in video['comments']:
                if 'parent' in comment:
                    replies += comment['parent'] not in (None, '', 'root')
                else:
                    replies += comment.get('is_reply') is True
                timestamp = comment.get('timestamp')
                if type(timestamp) not in (int, float):
                    continue
                try:
                    date = datetime.fromtimestamp(timestamp, timezone.utc).date()
                except (ValueError, OverflowError, OSError):
                    continue
                timeline[date.isoformat()] += 1
            video = {key: video.get(key) for key in ('video_id', 'title', 'comment_count')}
        videos.append(video)
    result = {
        'channel_name': info.get('channel_name') or channel.name,
        'channel_id': info.get('channel_id', ''),
        'last_updated': info.get('last_updated', ''),
        'subscriber_count': info.get('subscriber_count'),
        'total_videos': len(videos),
        'total_comments': sum(video['comment_count'] for video in videos),
        'incomplete_videos': incomplete,
        'videos': videos,
    }
    if compact:
        result.update(total_replies=replies, comments_by_date=dict(timeline))
    else:
        result['description'] = info.get('description', '')
    return result
