"""校验模型结果的外层结构；保留旧版平铺字段和数组格式。"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agent.parsing import first_json_char, parse_array, parse_object


class ModelOutput(BaseModel):
    model_config = ConfigDict(extra="allow")


class EvidenceItem(ModelOutput):
    quote: str | None = None
    status: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    alternatives: list[Any] | str | None = None


class HouseOutput(ModelOutput):
    fields: dict[str, Any] | None = None
    evidence: dict[str, EvidenceItem | str | None] | list[Any] | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    warnings: list[str] | str | None = None

    @model_validator(mode="after")
    def check_fields(self):
        fields = self.fields if self.fields is not None else (self.model_extra or {})
        if not fields:
            raise ValueError("分单结果缺少字段")
        for value in fields.values():
            if isinstance(value, (list, tuple)):
                raise ValueError("分单字段不能是数组")
        return self


class ManifestEntry(ModelOutput):
    fields: dict[str, Any] | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    warnings: list[str] | str | None = None

    @model_validator(mode="after")
    def check_fields(self):
        fields = self.fields if self.fields is not None else (self.model_extra or {})
        if not fields:
            raise ValueError("舱单行缺少字段")
        if any(isinstance(value, (list, tuple)) for value in fields.values()):
            raise ValueError("舱单字段不能是数组")
        return self


class ManifestOutput(ModelOutput):
    entries: list[ManifestEntry]
    confidence: float | None = Field(default=None, ge=0, le=1)
    warnings: list[str] | str | None = None


class ManifestPageReview(BaseModel):
    page: int = Field(gt=0)
    status: Literal["has_details", "no_details", "unreadable"]
    quote: str | None = None


class ManifestEmptyReview(BaseModel):
    pages: list[ManifestPageReview]


def validate_manifest_empty_review(
    text: str, page_indexes: set[int]
) -> ManifestEmptyReview:
    result = ManifestEmptyReview.model_validate(parse_object(text))
    indexes = [page.page for page in result.pages]
    if len(indexes) != len(page_indexes) or set(indexes) != page_indexes:
        raise ValueError("舱单复核结果与输入页号不一致")
    return result


class PageOutput(ModelOutput):
    page: int = Field(gt=0)
    kind: Literal["master_bill", "house_bill", "manifest", "other"]
    doc_no: str | None = None
    continuation: bool = False
    confidence: float | None = Field(default=None, ge=0, le=1)
    reason: str | None = None


class ClassificationOutput(ModelOutput):
    pages: list[PageOutput]


def validate_house(text: str) -> dict[str, Any]:
    payload = parse_object(text)
    HouseOutput.model_validate(payload)
    return payload


def validate_manifest(text: str) -> dict[str, Any]:
    payload = {"entries": parse_array(text)} if first_json_char(text) == "[" else parse_object(text)
    ManifestOutput.model_validate(payload)
    return payload


def validate_classification(text: str, page_indexes: set[int]) -> list[dict[str, Any]]:
    payload = {"pages": parse_array(text)} if first_json_char(text) == "[" else parse_object(text)
    result = ClassificationOutput.model_validate(payload)
    indexes = [item.page for item in result.pages]
    if len(indexes) != len(set(indexes)) or set(indexes) != page_indexes:
        raise ValueError("页面分类结果与输入页号不一致")
    return payload["pages"]
