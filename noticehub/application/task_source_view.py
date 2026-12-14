"""Expose media only through the task that owns its source message."""
from __future__ import annotations

import sqlite3
from typing import Any

from noticehub.application.source_media import SourceMediaCache


def enrich_board(board: dict, store: Any, data_dir: Any) -> None:
    board['capabilities'] = {'source_media': True, 'delete_source_task': True}
    seen = {}
    cache = None
    for key in ('today', 'week', 'later', 'done', 'candidates', 'pinned'):
        for task in board.get(key, ()):
            task_id = task['id']
            if task_id not in seen:
                try:
                    sources = store.task_media_source_ids(task_id)
                    if sources and cache is None:
                        cache = SourceMediaCache(data_dir)
                    media = cache.list_for_sources(sources) if sources else []
                    blocks = cache.list_blocks_for_sources(sources) if sources else []
                    seen[task_id] = (media, blocks, store.task_source_identity_reliable(task_id))
                except (ValueError, OSError, sqlite3.Error):
                    # 原文缓存不可用时，仍可查看和处理文字待办。
                    seen[task_id] = ([], [], False)
            task['source_media'], task['source_blocks'], task['source_identity_reliable'] = seen[task_id]


def read_media(store: Any, data_dir: Any, task_id: int, media_id: str):
    sources = store.task_media_source_ids(task_id)
    if not sources:
        return None
    return SourceMediaCache(data_dir).read_for_sources(sources, media_id)


def delete_task(store: Any, data_dir: Any, task_id: int) -> dict:
    result = store.delete_source_task(task_id)
    if not result.get('ok'):
        return {'ok': False, 'error': '找不到这条待办'}
    pending = bool(result.get('cleanup_pending'))
    if pending:
        try:
            pending = store.run_source_media_cleanup(SourceMediaCache(data_dir), task_id)
        except (ValueError, OSError, sqlite3.Error):
            pending = True
    return {'ok': True, 'deleted': True, 'cleanup_pending': pending}
