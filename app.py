import argparse
import json
import os
import tempfile
import threading
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from queue import Queue

from flask import Flask, jsonify, render_template, request, send_file

import exports

# Number of parallel workers for comment extraction (default to 2 for rate limit safety)
DEFAULT_WORKERS = 2
MAX_WORKERS = (os.cpu_count() or 4) * 2  # Allow up to 2x CPU count

# Cookies file for YouTube authentication (to avoid bot detection)
COOKIES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cookies.txt')

app = Flask(__name__)
app.config['OUTPUT_DIR'] = str(Path(__file__).resolve().parent / 'data')

# Global state for extraction tracking
extraction_state = {
    'active': False,
    'stop_requested': False,
    'current_channel': None,
    'current_video': None,
    'videos_total': 0,
    'videos_completed': 0,
    'comments_extracted': 0,
    'filename': None
}
extraction_lock = threading.Lock()

# Queue for multi-channel extraction
extraction_queue = Queue()
queue_list = []  # For display purposes
queue_lock = threading.Lock()


def get_already_downloaded_video_ids(channel_folder=None):
    """Get all video IDs that have already been downloaded.

    If channel_folder is provided, only check that channel's videos folder.
    Otherwise, check all channels.
    """
    if channel_folder:
        return set(exports.inventory(output_child(channel_folder))[0])
    root = Path(app.config['OUTPUT_DIR'])
    if not root.is_dir():
        return set()
    return {key for folder in root.iterdir() if folder.is_dir() and not folder.is_symlink()
            for key in exports.inventory(folder)[0]}


def get_channel_videos(channel_url):
    """Récupère la liste de toutes les vidéos d'une chaîne avec métadonnées."""
    import yt_dlp

    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': True,
        'force_generic_extractor': False,
    }
    # Add cookies if file exists
    if os.path.exists(COOKIES_FILE):
        ydl_opts['cookiefile'] = COOKIES_FILE

    # Construire l'URL de la chaîne si ce n'est pas déjà une URL complète
    original_input = channel_url
    if not channel_url.startswith('http'):
        if channel_url.startswith('@'):
            channel_url = f'https://www.youtube.com/{channel_url}/videos'
        else:
            channel_url = f'https://www.youtube.com/channel/{channel_url}/videos'
    elif '/videos' not in channel_url:
        channel_url = channel_url.rstrip('/') + '/videos'

    videos = []
    channel_info = {}

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        result = ydl.extract_info(channel_url, download=False)

        if result:
            # Extract channel metadata
            channel_info = {
                'channel_name': result.get('channel', result.get('uploader', 'Unknown')),
                'channel_id': result.get('channel_id', result.get('uploader_id', '')),
                'channel_url': result.get('channel_url', result.get('uploader_url', '')),
                'description': result.get('description', ''),
                'subscriber_count': result.get('channel_follower_count'),
                'original_input': original_input,
            }

            if 'entries' in result:
                for entry in result['entries']:
                    if entry:
                        videos.append({
                            'id': entry.get('id'),
                            'title': entry.get('title'),
                            'url': f"https://www.youtube.com/watch?v={entry.get('id')}"
                        })

    return videos, channel_info


def get_video_comments(video_url):
    """Fetch all comments from a video."""
    import yt_dlp

    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'skip_download': True,
        'getcomments': True,
        'extract_flat': False,
        'extractor_args': {'youtube': {'comment_sort': ['top'], 'skip': ['dash', 'hls']}},
        'ignore_no_formats_error': True,
        'check_formats': False,  # Don't check format availability
    }
    # Add cookies if file exists
    if os.path.exists(COOKIES_FILE):
        ydl_opts['cookiefile'] = COOKIES_FILE

    comments = []
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        result = ydl.extract_info(video_url, download=False)

        if not result or not isinstance(result.get('comments'), list):
            # A missing payload can mean an incomplete refresh. Keep the last export.
            raise ValueError('No comment list was returned')
        count = result.get('comment_count')
        if not result['comments'] and type(count) is int and count > 0:
            raise ValueError('No comments returned for a nonempty video')
        for comment in result['comments']:
            comments.append({
                'author': comment.get('author'),
                'author_id': comment.get('author_id'),
                'text': comment.get('text'),
                'likes': comment.get('like_count', 0),
                'timestamp': comment.get('timestamp'),
                'parent': comment.get('parent', 'root'),
                'is_reply': comment.get('parent') not in ('root', '', None)
            })

    return comments


def scrape_video_comments(video):
    """Helper function to scrape comments from a single video (for parallel execution)."""
    try:
        comments = get_video_comments(video['url'])
        return {
            'video_id': video['id'],
            'title': video['title'],
            'url': video['url'],
            'comment_count': len(comments),
            'comments': comments,
            'error': None
        }
    except Exception as e:
        return {
            'video_id': video['id'],
            'title': video['title'],
            'url': video['url'],
            'comment_count': 0,
            'comments': [],
            'error': 'Could not load comments',
            'rate_limited': '403' in str(e) or 'forbidden' in str(e).lower(),
        }


@app.after_request
def no_private_cache(response):
    if request.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@app.route('/')
def index():
    return render_template('index.html')


@app.get('/assets/plotly.js')
def plotly_script():
    from importlib.resources import files
    try:
        asset = files('plotly').joinpath('package_data').joinpath('plotly.min.js')
    except ModuleNotFoundError:
        return '', 404
    return send_file(str(asset), mimetype='application/javascript', conditional=True, max_age=86400)


@app.route('/api/system-info')
def system_info():
    """Get system info for UI configuration."""
    return jsonify({
        'cpu_count': os.cpu_count() or 4,
        'default_workers': DEFAULT_WORKERS,
        'max_workers': MAX_WORKERS
    })


@app.route('/api/channel-info', methods=['POST'])
def get_channel_info():
    """Endpoint pour récupérer les infos de la chaîne."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('channel'), str):
        return jsonify({'error': 'Expected a channel name'}), 400
    channel_input = data['channel'].strip()

    if not channel_input:
        return jsonify({'error': 'Veuillez fournir un nom ou ID de chaîne'}), 400

    try:
        videos, channel_info = get_channel_videos(channel_input)
        return jsonify({
            'channel_name': channel_info.get('channel_name', 'Unknown'),
            'channel_id': channel_info.get('channel_id', ''),
            'description': channel_info.get('description', ''),
            'subscriber_count': channel_info.get('subscriber_count'),
            'video_count': len(videos),
            'videos': videos
        })
    except Exception:
        return jsonify(error='Channel information unavailable.'), 502


def write_json_atomic(filepath, data):
    """Replace a complete JSON file without truncating the last good export."""
    path = Path(filepath)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', dir=path.parent, suffix='.tmp', delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def output_child(name):
    """Resolve a single file or channel below the configured output folder."""
    root = Path(app.config['OUTPUT_DIR']).resolve()
    child = root / name
    if not name or Path(name).name != name or child.is_symlink() or child.resolve().parent != root:
        raise ValueError('Invalid export name')
    return child


def save_progress(filepath, data, lock):
    """Save current progress to JSON file (thread-safe)."""
    with lock:
        # Update stats before saving
        data['total_comments'] = sum(v.get('comment_count', 0) for v in data['videos'])
        data['total_videos'] = len(data['videos'])
        data['videos_completed'] = len(data['videos'])
        data['last_updated'] = datetime.now().isoformat()
        write_json_atomic(filepath, data)


def update_extraction_state(**kwargs):
    """Update global extraction state."""
    with extraction_lock:
        extraction_state.update(kwargs)


def reset_extraction_state():
    """Reset extraction state."""
    with extraction_lock:
        extraction_state.update({
            'active': False,
            'stop_requested': False,
            'current_channel': None,
            'current_video': None,
            'videos_total': 0,
            'videos_completed': 0,
            'comments_extracted': 0,
            'filename': None
        })


def save_video_json(videos_dir, video_data, lock):
    """Save a single video's data to its own JSON file."""
    video_id = video_data.get('video_id')
    if not exports.valid_video_id(video_id):
        raise ValueError('Invalid video identifier')
    filepath = Path(videos_dir) / f"{video_id}.json"
    if filepath.is_symlink():
        raise ValueError('Invalid export file')
    with lock:
        write_json_atomic(filepath, video_data)


def save_channel_info(channel_dir, channel_info, videos_stats, lock):
    """Save/update channel info.json with current stats."""
    filepath = os.path.join(channel_dir, 'info.json')
    with lock:
        info = channel_info.copy()
        info['last_updated'] = datetime.now().isoformat()
        info['total_videos'] = videos_stats.get('total_videos', 0)
        info['videos_extracted'] = videos_stats.get('videos_extracted', 0)
        info['total_comments'] = videos_stats.get('total_comments', 0)
        write_json_atomic(filepath, info)


def stop_requested():
    with extraction_lock:
        return extraction_state['stop_requested']


def do_extraction(channel_input, limit=None, skip_existing=False, workers=None):
    """Keep per-video files authoritative even after an interrupted metadata write."""
    try:
        update_extraction_state(active=True, stop_requested=False)
        listed, channel_info = get_channel_videos(channel_input)
        channel_name = channel_info.get('channel_name') or 'Unknown'
        if stop_requested():
            return {'success': False, 'stopped': True, 'channel_name': channel_name}

        if channel_input.startswith('@'):
            folder_name = channel_input
        else:
            folder_name = "".join(c for c in channel_name if c.isalnum() or c in ' -_@').strip()
        channel_dir = output_child(folder_name)
        videos_dir = channel_dir / 'videos'
        if videos_dir.is_symlink() or (channel_dir / 'info.json').is_symlink():
            raise ValueError('Invalid channel directory')
        previous = exports.metadata(channel_dir / 'info.json')
        if (previous.get('channel_id') and channel_info.get('channel_id')
                and previous['channel_id'] != channel_info['channel_id']):
            return {'success': False, 'error': 'This folder belongs to a different channel.'}

        # Multiple playlist entries can refer to the same video. Keep the first
        # and apply the requested limit to unique, eligible entries only.
        unique = {}
        for video in listed:
            video_id = video.get('id')
            if exports.valid_video_id(video_id):
                unique.setdefault(video_id, video)
        if not unique and (listed or not channel_info):
            return {'success': False, 'error': 'Channel data unavailable.'}
        videos_dir.mkdir(parents=True, exist_ok=True)
        counts, _, _ = exports.inventory(channel_dir)
        videos = [video for key, video in unique.items() if not skip_existing or key not in counts]
        if limit:
            videos = videos[:limit]

        file_lock = threading.Lock()
        total_comments = sum(counts.values())
        update_extraction_state(current_channel=channel_name, filename=folder_name,
                                videos_total=len(videos), comments_extracted=total_comments)

        def save_counts():
            save_channel_info(channel_dir, channel_info, {
                'total_videos': len(unique), 'videos_extracted': len(counts),
                'total_comments': total_comments,
            }, file_lock)

        # Repair info.json even if every complete video is skipped.
        save_counts()
        rate_limited = False
        completed = failed = 0
        remaining = iter(videos)
        capacity = min(workers or DEFAULT_WORKERS, MAX_WORKERS)
        with ThreadPoolExecutor(max_workers=capacity) as executor:
            pending = set()
            while True:
                # Bound queued work. Once stop is requested, allow only calls
                # already in progress to finish, without starting more videos.
                while len(pending) < capacity and not rate_limited and not stop_requested():
                    video = next(remaining, None)
                    if video is None:
                        break
                    pending.add(executor.submit(scrape_video_comments, video))
                if rate_limited or stop_requested():
                    pending = {future for future in pending if not future.cancel()}
                if not pending:
                    break
                ready, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in ready:
                    result = future.result()
                    completed += 1
                    if result.get('error'):
                        failed += 1
                        rate_limited |= bool(result.get('rate_limited'))
                    else:
                        save_video_json(videos_dir, result, file_lock)
                        key = result['video_id']
                        total_comments += result['comment_count'] - counts.get(key, 0)
                        counts[key] = result['comment_count']
                        save_counts()
                    update_extraction_state(videos_completed=completed,
                                            current_video=(result.get('title') or 'Unknown')[:50],
                                            comments_extracted=total_comments)

        stopped = stop_requested()
        result = {
            'success': not failed and not stopped,
            'channel_name': channel_name, 'folder': folder_name,
            'total_videos': len(counts), 'total_comments': total_comments,
            'failed_videos': failed, 'stopped': stopped, 'rate_limited': rate_limited,
        }
        if rate_limited:
            result['message'] = 'Rate limit reached. Extraction stopped.'
        elif failed:
            result['error'] = f'Unable to update {failed} video(s). Earlier exports were kept.'
        elif not videos:
            result['message'] = 'All videos already extracted'
        return result
    except OSError:
        return {'success': False, 'error': 'Could not save the export. Check permissions and disk space.'}
    except Exception:
        # Provider exceptions may contain credentials, request details or paths.
        return {'success': False, 'error': 'Extraction failed. Completed exports are still available.'}
    finally:
        reset_extraction_state()


def queue_worker():
    """Background worker to process extraction queue."""
    while True:
        job = extraction_queue.get()
        if job is None:
            extraction_queue.task_done()
            break
        
        job_id, channel_input, limit, skip_existing, workers = job

        # Update queue status
        with queue_lock:
            for item in queue_list:
                if item['id'] == job_id:
                    item['status'] = 'running'
                    break

        # Do the extraction
        result = do_extraction(channel_input, limit, skip_existing, workers)
        
        # Update queue status
        with queue_lock:
            for item in queue_list:
                if item['id'] == job_id:
                    if result.get('stopped'):
                        item['status'] = 'stopped'
                    else:
                        item['status'] = 'completed' if result.get('success') else 'error'
                    item['result'] = result
                    break
        
        extraction_queue.task_done()


queue_thread = None


def ensure_worker():
    """Only start the sequential extraction worker when a job is requested."""
    global queue_thread
    with queue_lock:
        if queue_thread is None or not queue_thread.is_alive():
            queue_thread = threading.Thread(target=queue_worker, daemon=True)
            queue_thread.start()


@app.route('/api/scrape-comments', methods=['POST'])
def scrape_comments():
    """Endpoint to queue channel extraction(s). Supports multiple channels separated by commas."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('channel'), str):
        return jsonify({'error': 'Expected a channel name'}), 400
    channel_input = data['channel'].strip()
    limit = data.get('limit')
    skip_existing = data.get('skip_existing', False)
    workers = data.get('workers', DEFAULT_WORKERS)

    if not channel_input:
        return jsonify({'error': 'Please provide a channel name or ID'}), 400

    if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
        return jsonify({'error': f'Workers must be between 1 and {MAX_WORKERS}'}), 400
    if limit is not None and (type(limit) is not int or limit < 0):
        return jsonify({'error': 'Limit must be a non-negative integer'}), 400
    if not isinstance(skip_existing, bool):
        return jsonify({'error': 'skip_existing must be boolean'}), 400

    # Parse multiple channels (comma-separated)
    channels = [ch.strip() for ch in channel_input.split(',') if ch.strip()]

    if not channels:
        return jsonify({'error': 'Please provide at least one valid channel'}), 400

    ensure_worker()
    job_ids = []
    for channel in dict.fromkeys(channels):
        # Create job for each channel
        job_id = str(uuid.uuid4())[:8]
        job = (job_id, channel, limit, skip_existing, workers)

        # Add to queue
        with queue_lock:
            queue_list.append({
                'id': job_id,
                'channel': channel,
                'status': 'queued',
                'result': None
            })

        extraction_queue.put(job)
        job_ids.append(job_id)

    return jsonify({
        'success': True,
        'job_ids': job_ids,
        'channels_queued': len(job_ids),
        'message': f'{len(job_ids)} channel(s) queued for extraction',
        'queue_size': extraction_queue.qsize()
    })


@app.route('/api/extraction-status')
def get_extraction_status():
    """Get current extraction status for real-time progress."""
    with extraction_lock:
        status = extraction_state.copy()
    
    with queue_lock:
        status['queue'] = [item.copy() for item in queue_list]
    
    return jsonify(status)


@app.route('/api/stop-extraction', methods=['POST'])
def stop_extraction():
    """Stop the current extraction."""
    with extraction_lock:
        if extraction_state['active']:
            extraction_state['stop_requested'] = True
            return jsonify({'success': True, 'message': 'Stop requested'})
        else:
            return jsonify({'success': False, 'message': 'No extraction in progress'})


@app.route('/api/clear-queue', methods=['POST'])
def clear_queue():
    """Clear completed/errored items from queue."""
    with queue_lock:
        queue_list[:] = [item for item in queue_list if item['status'] in ('queued', 'running')]
    return jsonify({'success': True})


@app.route('/api/download/<filename>')
def download_file(filename):
    """Télécharger le fichier JSON généré."""
    try:
        filepath = output_child(filename)
    except ValueError:
        return jsonify({'error': 'Fichier non trouvé'}), 404
    if filepath.suffix == '.json' and exports.regular_file(filepath):
        return send_file(filepath, as_attachment=True)
    return jsonify({'error': 'Fichier non trouvé'}), 404


@app.route('/api/files')
def list_files():
    """Lister tous les fichiers JSON disponibles."""
    files = []
    root = Path(app.config['OUTPUT_DIR'])
    for path in root.glob('*.json'):
        meta = exports.regular_file(path)
        if not meta:
            continue
        files.append((meta.st_mtime_ns, {'name': path.name, 'size': format_size(meta.st_size)}))
    return jsonify(files=[row for _, row in sorted(files, key=lambda item: item[0], reverse=True)])


def format_size(size):
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


@app.route('/api/files-stats')
def list_files_with_stats():
    """List all channels with their statistics (new folder structure)."""
    channels_list = []
    root = Path(app.config['OUTPUT_DIR'])
    total_videos = total_comments = 0
    for channel in root.iterdir() if root.is_dir() else ():
        if channel.is_symlink() or not channel.is_dir() or (channel / 'videos').is_symlink():
            continue
        info_path = channel / 'info.json'
        data = exports.metadata(info_path)
        counts, folder_size, incomplete = exports.inventory(channel)
        info_meta = exports.regular_file(info_path)
        if info_meta:
            folder_size += info_meta.st_size
        size = format_size(folder_size)
        comment_count = sum(counts.values())
        channels_list.append({
            'folder': channel.name,
            'channel_name': data.get('channel_name') or channel.name,
            'channel_id': data.get('channel_id', ''),
            'description': data.get('description', ''),
            'video_count': len(counts), 'comment_count': comment_count,
            'incomplete_videos': incomplete,
            'total_videos_available': data.get('total_videos', 0),
            'subscriber_count': data.get('subscriber_count'),
            'last_updated': str(data.get('last_updated') or ''), 'size': size,
        })
        total_videos += len(counts)
        total_comments += comment_count

    # Sort by last updated (most recent first)
    channels_list.sort(key=lambda x: x.get('last_updated', ''), reverse=True)

    return jsonify({
        'files': channels_list,  # Keep 'files' key for frontend compatibility
        'total_channels': len(channels_list),
        'total_videos': total_videos,
        'total_comments': total_comments
    })


@app.route('/api/file-detail/<folder>')
def get_file_detail(folder):
    """Get detailed content for a channel folder (new structure)."""
    try:
        channel_dir = output_child(folder)
    except ValueError:
        return jsonify({'error': 'Channel folder not found'}), 404
    if (not channel_dir.is_dir() or (channel_dir / 'info.json').is_symlink()
            or (channel_dir / 'videos').is_symlink()):
        return jsonify(error='Channel folder not found'), 404
    return jsonify(exports.details(channel_dir, compact=request.args.get('summary') == '1'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='YouTube Comments Scraper')
    parser.add_argument('--port', type=int, default=4242, help='Port to run the server on (default: 4242)')
    parser.add_argument('--host', type=str, default='127.0.0.1', help='Host to run the server on (default: 127.0.0.1)')
    args = parser.parse_args()

    app.run(host=args.host, port=args.port)
