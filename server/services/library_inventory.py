"""持久化视频清单：归档/删除按路径去重更新，读列表不访问文件系统。"""
import json
import threading
import uuid
from datetime import datetime

import models

NON_EPISODE_BUCKETS = frozenset({"Other", "Specials/Others"})
_revision_prefix = uuid.uuid4().hex
_revision = 0
_lock = threading.Lock()


def changed() -> None:
    global _revision
    with _lock:
        _revision += 1


def revision() -> str:
    with _lock:
        return f"{_revision_prefix}:{_revision}"


def bump_activity(media, *times: datetime | None) -> None:
    """“最新更新”时间只往后走：根目录时间看不到子目录里的新文件，不能拿它覆盖回旧值。"""
    media.latest_activity_at = max((t for t in (media.latest_activity_at, *times) if t), default=None)


def load(media) -> dict[str, bool] | None:
    try:
        data = json.loads(media.episode_file_inventory or "null")
        if isinstance(data, dict) and data.get("version") == 1 and isinstance(data.get("files"), dict):
            return data["files"]
    except (ValueError, TypeError):
        pass
    return None


def store(db, media, files: dict[str, bool]) -> None:
    """调用方与文件登记/观看操作在同一事务提交；这里不提交。"""
    # 生产会话关闭了 autoflush：不先写入，刚新增/删除/搬走的观看记录查询时仍是旧状态。
    db.flush()
    records = db.query(models.PlaybackRecord).filter_by(folder_name=media.folder_name).all()
    names = {path.rsplit("/", 1)[-1] for path in files}
    watched = set()
    for record in records:
        record.is_stale = record.filename not in names
        if not record.is_stale:
            watched.add(record.filename)
    media.episode_file_inventory = json.dumps({"version": 1, "files": files}, ensure_ascii=False, separators=(",", ":"))
    media.episode_file_count = sum(files.values())
    media.watched_episode_count = sum(real and path.rsplit("/", 1)[-1] in watched for path, real in files.items())
    media.episode_count_updated_at = datetime.now()


def replace(db, media, structure, signature=None) -> None:
    files = {ep["rel_path"].replace("\\", "/"): bucket not in NON_EPISODE_BUCKETS
             for bucket, episodes in structure.items() for ep in episodes}
    store(db, media, files)
    media.episode_count_signature = signature


def remove(db, media, rel_path: str) -> None:
    db.flush()
    db.refresh(media)
    files = load(media)
    if files is not None:
        files.pop(rel_path.replace("\\", "/"), None)
        store(db, media, files)
