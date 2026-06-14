"""配置管理 API"""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.database import get_db
from app.services.config_service import (
    get_all_configs, get_configs_by_category, update_config, update_configs_batch,
    get_effective_ai_config,
)
from app.schemas.common import ApiResponse
from app.utils.auth import require_admin

# 整个 config 路由都需要管理员鉴权（GET 也保护，因为含密钥/webhook 等敏感信息）
router = APIRouter(
    prefix="/api/config",
    tags=["Config"],
    dependencies=[Depends(require_admin)],
)


@router.get("")
def get_all(db: Session = Depends(get_db)):
    """获取所有配置(按分类分组)；密钥类字段返回掩码。"""
    configs = get_all_configs(db, mask_secrets=True)
    return ApiResponse(data=configs)


@router.get("/{category}")
def get_category(category: str, db: Session = Depends(get_db)):
    """获取指定分类的配置；密钥类字段返回掩码。"""
    configs = get_configs_by_category(db, category, mask_secrets=True)
    return ApiResponse(data=configs)


@router.get("/ai/effective")
def get_effective_ai(db: Session = Depends(get_db)):
    """获取实际生效的AI配置（DB值优先，否则使用 legacy/config.py 中的值）；
    bearer_token 始终返回掩码，附带 bearer_token_is_set: bool。"""
    effective = get_effective_ai_config(db)
    return ApiResponse(data=effective)


@router.put("/{category}", dependencies=[Depends(require_admin)])
def update_category(category: str, body: dict, db: Session = Depends(get_db)):
    """更新指定分类的配置。
    密钥类字段若收到 '********' 占位串会被自动跳过（不覆盖真值）。
    """
    items = {}
    for key, value in body.items():
        full_key = f"{category.replace('_sources', '')}.{key}" if "." not in key else key
        # 处理特殊映射
        if category == "news_sources" and "." not in key:
            full_key = f"news.{key}"
        elif category == "ai" and "." not in key:
            full_key = f"ai.{key}"
        elif category == "scoring" and "." not in key:
            full_key = f"scoring.{key}"
        elif category == "notification" and "." not in key:
            full_key = f"notification.{key}"
        elif category == "api_keys" and "." not in key:
            full_key = f"api_keys.{key}"
        items[full_key] = value

    count = update_configs_batch(db, items)
    return ApiResponse(data={"updated": count})


@router.put("", dependencies=[Depends(require_admin)])
def update_single(body: dict, db: Session = Depends(get_db)):
    """更新单个配置项。"""
    key = body.get("key")
    value = body.get("value")
    if not key:
        return ApiResponse(code=400, message="key is required")
    success = update_config(db, key, value)
    return ApiResponse(data={"success": success})
