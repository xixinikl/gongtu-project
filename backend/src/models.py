"""Pydantic data models for the grading application."""
from pydantic import BaseModel
from typing import Optional


class ScoringPoint(BaseModel):
    point: str
    score: float


class ReferenceAnswer(BaseModel):
    fullText: str
    scoringPoints: list[ScoringPoint]


class Question(BaseModel):
    id: str
    setName: str
    number: int
    title: str
    type: str
    wordLimit: int
    score: float
    questionText: str
    questionRequirement: str
    material: str
    referenceAnswer: ReferenceAnswer


class QuestionListItem(BaseModel):
    """Lightweight question info for list view (no full material)."""
    id: str
    setName: str
    number: int
    title: str
    type: str
    wordLimit: int
    score: float
    questionText: str
    questionRequirement: str


class GradingRequest(BaseModel):
    questionId: str
    studentAnswer: str


class PointCoverage(BaseModel):
    """大模型对单个评分要点的判定（不含分数）。"""
    index: int        # 从 1 开始，对应题目评分要点的顺序
    coverage: str     # 完全 / 部分 / 未覆盖
    evidence: str = ""    # 考生作答中的原文依据
    suggestion: str = ""  # 部分或未覆盖时的修改建议


class PointResult(BaseModel):
    """单个评分要点的得分，由程序计算。"""
    index: int
    point: str
    maxScore: float
    coverage: str
    score: float
    evidence: str = ""
    evidenceVerified: Optional[bool] = None  # 依据是否能在作答原文中找到
    suggestion: str = ""


class PointScore(BaseModel):
    """整道题的要点计分结果，由程序计算。"""
    totalScore: float
    maxScore: float
    scoreRate: float
    completeness: str
    points: list[PointResult]


class GradingResult(BaseModel):
    """5维度诊断 + 要点覆盖判定；总分只存在于程序计算的 pointScore 中。"""
    dimensions: dict[str, Optional[str]]  # e.g. {"内容完整性": "优秀", ...}
    overallComment: str
    suggestions: list[str]
    pointCoverage: list[PointCoverage] = []
    pointScore: Optional[PointScore] = None  # 升级前的历史记录没有该字段


class HistoryRecord(BaseModel):
    id: str
    questionId: str
    questionTitle: str
    questionType: str
    setNumber: int
    studentAnswer: str
    wordCount: int
    gradingResult: GradingResult
    createdAt: str


class ChatRequest(BaseModel):
    message: str
    questionId: Optional[str] = None  # 可选：关联题目ID，用于引用题目上下文


class ChatResponse(BaseModel):
    reply: str
    mode: str  # "chat" 或 "grade"


# ─── 错题追踪模型 ──────────────────────────────
class MistakeRecord(BaseModel):
    id: str
    questionId: str
    questionTitle: str
    questionType: str
    studentAnswer: str
    aiReply: str          # 飞扬老师的批改回复
    createdAt: str


class MistakeAnalysis(BaseModel):
    summary: str           # 总体薄弱点分析
    weakDimensions: list[str]  # 薄弱维度列表
    recommendations: list[str]  # 改进建议
    recordsReviewed: int   # 分析的记录数


class ErrorResponse(BaseModel):
    error: str
    detail: Optional[str] = None
    rawText: Optional[str] = None
