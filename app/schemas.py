"""Pydantic 请求模型（响应直接返回 dict，由 FastAPI 序列化）。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class ExhibitCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100, description="展品名称")
    lux_minute_limit: float = Field(
        ..., gt=0, description="累计光照上限，单位 lux·分钟", examples=[100]
    )
    code: str | None = Field(None, max_length=40, description="展品编号（可选，唯一）")
    category: str = Field("paper", max_length=40, description="材质类别，纸本为 paper")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "name": "北宋纸本小品（复制品）",
                    "code": "PAPER-001",
                    "category": "paper",
                    "lux_minute_limit": 100,
                }
            ]
        }
    }


class OrderCreate(BaseModel):
    exhibit_id: int = Field(..., description="展品 ID")
    planned_lux: float = Field(..., ge=0, description="计划照度 lux", examples=[10])
    minutes: int = Field(..., ge=1, le=100000, description="计划亮灯分钟数", examples=[5])
    case_code: str | None = Field(None, max_length=40, description="定时展柜编号（可选）")
    note: str | None = Field(None, max_length=200, description="备注")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "exhibit_id": 1,
                    "planned_lux": 10,
                    "minutes": 5,
                    "case_code": "CASE-A",
                    "note": "布展员申领",
                }
            ]
        }
    }


class LightRequest(BaseModel):
    voucher_code: str = Field(..., min_length=1, description="签单时返回的亮灯凭证")
    case_code: str | None = Field(None, description="请求开灯的展柜编号（可选，用于核对）")

    model_config = {
        "json_schema_extra": {
            "examples": [{"voucher_code": "把签单返回的 voucher_code 粘到这里", "case_code": "CASE-A"}]
        }
    }


class ReadingItem(BaseModel):
    minute_seq: int = Field(..., ge=1, description="分钟序号，从 1 开始", examples=[1])
    lux: float = Field(..., ge=0, description="该分钟实测照度 lux（同分钟多条取最高）", examples=[40])


class ReportCreate(BaseModel):
    order_id: int = Field(..., description="亮灯单号（orders.id）")
    readings: list[ReadingItem] = Field(..., min_length=1, description="本批补报的分钟照度")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "order_id": 3,
                    "readings": [
                        {"minute_seq": 1, "lux": 40},
                        {"minute_seq": 2, "lux": 12},
                    ],
                }
            ]
        }
    }


class MaintenanceOpen(BaseModel):
    reason: str = Field(..., min_length=1, max_length=200, description="维护原因（必填）",
                        examples=["更换展柜灯管，暂停新签单与开灯"])
    window_no: str | None = Field(
        None, max_length=40, description="维护窗口编号（可选，缺省自动生成 MW-日期-随机）",
        examples=["MW-2026-001"],
    )
    opened_by: str | None = Field(None, max_length=40, description="经办馆员（可选）",
                                  examples=["curator-wang"])

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "reason": "更换展柜灯管，暂停新签单与开灯",
                    "window_no": "MW-2026-001",
                    "opened_by": "curator-wang",
                }
            ]
        }
    }


class MaintenanceClose(BaseModel):
    closed_by: str | None = Field(None, max_length=40, description="经办馆员（可选）",
                                  examples=["curator-wang"])

    model_config = {"json_schema_extra": {"examples": [{"closed_by": "curator-wang"}]}}
