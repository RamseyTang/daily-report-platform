"""配置管理模型"""

from typing import Dict, Any, Optional, List
from pydantic import BaseModel


class ConfigItem(BaseModel):
    key: str
    value: Any
    category: str
    description: str = ""


class ConfigUpdateRequest(BaseModel):
    items: Dict[str, Any]


class AIConfigData(BaseModel):
    base_url: str = ""
    bearer_token: str = ""
    model_name: str = ""
    max_tokens: int = 2000
    request_interval: float = 3.0
    retry_max: int = 5


class NewsSourceConfig(BaseModel):
    name: str
    enabled: bool = True
    description: str = ""


class ScoringConfig(BaseModel):
    weights: Dict[str, float] = {}
    high_value_threshold: float = 8.0
    mid_value_threshold: float = 6.5
