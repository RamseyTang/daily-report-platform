"""阶段缓存 / AI 缓存：路径计算与 StageCache。"""

from __future__ import annotations

import logging
import os
import pickle

from app.config import settings

logger = logging.getLogger(__name__)

# AI 分析断点缓存目录（放 legacy/data/ai_cache 下，跟其他采集缓存同源）
AI_CACHE_DIR = os.path.join(settings.LEGACY_DIR, "data", "ai_cache")

# 各阶段（采集/行情/快照/AI/推荐）的中间结果缓存目录
STAGE_CACHE_DIR = os.path.join(settings.LEGACY_DIR, "data", "stage_cache")


def _ai_cache_path(run_id: int) -> str:
    """每个 run 一份独立的断点缓存文件。"""
    os.makedirs(AI_CACHE_DIR, exist_ok=True)
    return os.path.abspath(os.path.join(AI_CACHE_DIR, f"ai_run_{run_id}.json"))


def _stage_cache_path(run_id: int) -> str:
    """每个 run 一份的阶段缓存文件（pickle，存 raw_news/market_data/snapshot 等）。"""
    os.makedirs(STAGE_CACHE_DIR, exist_ok=True)
    return os.path.abspath(os.path.join(STAGE_CACHE_DIR, f"stages_run_{run_id}.pkl"))


class StageCache:
    """
    阶段缓存：用 pickle 存每个阶段的结果（raw_news、market_data、snapshot、
    analyzed_news/summary/risks/operations、rec_result/review_result）。
    每次 set 都落盘，保证进程崩溃也能从最近一个已完成阶段续跑。
    """
    def __init__(self, path: str):
        self.path = path
        self.data: dict = {}
        if os.path.exists(path):
            try:
                with open(path, "rb") as f:
                    self.data = pickle.load(f) or {}
                logger.info(f"[StageCache] 加载已有缓存 {path} keys={list(self.data.keys())}")
            except Exception as e:
                logger.warning(f"[StageCache] 缓存损坏，丢弃: {e}")
                self.data = {}

    def has(self, key: str) -> bool:
        return key in self.data

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def set(self, key: str, value):
        self.data[key] = value
        self._persist()

    def drop(self, *keys: str):
        changed = False
        for key in keys:
            if key in self.data:
                self.data.pop(key, None)
                changed = True
        if changed:
            self._persist()

    def _persist(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as f:
            pickle.dump(self.data, f)
        os.replace(tmp, self.path)

    def clear(self):
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass
        self.data = {}
