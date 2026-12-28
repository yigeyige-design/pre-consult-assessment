"""本地网页评估台服务。

作用：用标准库起一个只在本机运行的小服务，让使用者点选量表、逐题作答并看到结果。
边界：不登录、不写数据库、不保存作答；计分仍调用 app.engine，阈值仍只在 app.scales。
"""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from app import __version__
from app.engine import load_answers, score
from app.errors import InputError, ScoreError
from app.models import ScoreResult
from app.report import render_report
from app.scale_store import DEFAULT_SCALE_COPY, ScaleStore
from app.scales import DEMO_ANSWERS, SCALE_REGISTRY, get_scale

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_PATH = STATIC_DIR / "index.html"
MAX_BODY_BYTES = 256 * 1024
SUBJECT_MAX_LENGTH = 40
DEFINITIONS_PREFIX = "/api/scale-definitions"

# 页面用语：向后兼容外部直接引用的场景，真实文案默认与 scale_store 同步。
SCALE_COPY: dict[str, tuple[str, str, int]] = dict(DEFAULT_SCALE_COPY)


class PreConsultHTTPServer(ThreadingHTTPServer):
    """挂载量表存储实例的本地 HTTP 服务。"""

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        scale_store: ScaleStore,
    ) -> None:
        self.scale_store = scale_store
        super().__init__(server_address, request_handler_class)


def create_server(
    host: str,
    port: int,
    quiet: bool = False,
    store_path: Path | None = None,
    scale_store: ScaleStore | None = None,
) -> ThreadingHTTPServer:
    """创建网页评估台服务，端口传 0 时由系统分配一个空闲端口。"""
    store = scale_store if scale_store is not None else ScaleStore(path=store_path)
    handler = QuietWebRequestHandler if quiet else WebRequestHandler
    server = PreConsultHTTPServer((host, port), handler, store)
    server.daemon_threads = True
    return server


def build_scales_payload(scale_store: ScaleStore | None = None) -> dict:
    """返回页面所需的量表、题目、选项与演示答案；不提前暴露选项分值。"""
    scales: list[dict] = []
    for code in sorted(SCALE_REGISTRY):
        scale = SCALE_REGISTRY[code]
        if scale_store is not None:
            short_name, summary, minutes = scale_store.get_copy(code)
        else:
            short_name, summary, minutes = SCALE_COPY.get(
                code,
                (scale.name, "逐题选择最符合的一项，系统会自动计分并给出提示。", 2),
            )
        items = [
            {
                "code": item.code,
                "label": item.label,
                "options": [
                    {"code": option.code, "label": option.label} for option in item.options
                ],
            }
            for item in scale.items
        ]
        demo = DEMO_ANSWERS.get(code, {})
        demo_answers = {
            item["code"]: demo[item["code"]] for item in items if item["code"] in demo
        }
        scales.append(
            {
                "code": scale.code,
                "name": scale.name,
                "short_name": short_name,
                "summary": summary,
                "standard_ref": scale.standard_ref,
                "question_count": len(scale.items),
                "estimated_minutes": minutes,
                "min_total": scale.min_total,
                "max_total": scale.max_total,
                "items": items,
                "demo_answers": demo_answers,
                "demo_available": len(demo_answers) == len(items),
            }
        )
    return {"version": __version__, "scale_count": len(scales), "scales": scales}


def score_payload(payload: object) -> dict:
    """把一次提交转成计分结果和中文报告；非法输入统一抛业务异常。"""
    if not isinstance(payload, dict):
        raise InputError("提交内容必须是 JSON 对象")
    subject = payload.get("subject", "")
    if not isinstance(subject, str):
        raise InputError("评估对象名称必须是文本")
    subject = subject.strip()
    if len(subject) > SUBJECT_MAX_LENGTH:
        raise InputError(f"评估对象名称不能超过 {SUBJECT_MAX_LENGTH} 个字符")
    scale_code, answers = load_answers(payload)
    result = score(scale_code, answers)
    report = render_report(result, subject=subject or "本次评估对象（未填写姓名）")
    return {"ok": True, "result": _result_payload(result), "report": report}


def _result_payload(result: ScoreResult) -> dict:
    """网页展示需要的计分结果，字段与命令行的 score 输出保持一致并补充条目满分。"""
    scale = get_scale(result.scale_code)
    return {
        "scale_code": result.scale_code,
        "scale_name": result.scale_name,
        "standard_ref": result.standard_ref,
        "total": result.total,
        "max_total": result.max_total,
        "item_scores": result.item_scores,
        "item_max_scores": {
            item.code: max(option.score for option in item.options) for item in scale.items
        },
        "item_labels": result.item_labels,
        "level_label": result.level_label,
        "advice": result.advice,
        "missing": list(result.missing),
    }


class WebRequestHandler(BaseHTTPRequestHandler):
    """处理首页、题库接口、量表编辑接口与计分接口。"""

    server_version = f"PreConsultWeb/{__version__}"

    @property
    def _store(self) -> ScaleStore:
        server = self.server
        if isinstance(server, PreConsultHTTPServer):
            return server.scale_store
        raise InputError("量表存储尚未初始化")

    def _parse_definition_route(self, path: str) -> tuple[str, str]:
        """解析 /api/scale-definitions 相关路径。

        返回 (kind, code)：
        - ("collection", "") 表示集合路径 /api/scale-definitions
        - ("item", code) 表示单张量表 /api/scale-definitions/<code>
        - ("reset", code) 表示重置内置量表 /api/scale-definitions/<code>/reset
        - ("none", "") 表示不匹配
        """
        if path == DEFINITIONS_PREFIX:
            return "collection", ""
        if not path.startswith(DEFINITIONS_PREFIX + "/"):
            return "none", ""
        rest = path[len(DEFINITIONS_PREFIX) + 1 :]
        parts = rest.split("/")
        if len(parts) == 1 and parts[0]:
            return "item", unquote(parts[0])
        if len(parts) == 2 and parts[0] and parts[1] == "reset":
            return "reset", unquote(parts[0])
        return "none", ""

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                self._send_index()
            except InputError as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "message": str(exc)},
                )
            return
        if path == "/api/scales":
            self._send_json(HTTPStatus.OK, build_scales_payload(self._store))
            return
        kind, code = self._parse_definition_route(path)
        if kind == "collection":
            scales = self._store.list_definitions()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "version": __version__,
                    "scale_count": len(scales),
                    "scales": scales,
                },
            )
            return
        if kind == "item":
            try:
                scale = self._store.get_definition(code)
            except ScoreError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "scale": scale})
            return
        if kind == "reset":
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "message": "这个地址只支持 POST 请求"},
            )
            return
        if path == "/api/score":
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "message": "这个地址只支持 POST 请求"},
            )
            return
        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "页面不存在"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/score":
            try:
                payload = self._read_json()
                self._send_json(HTTPStatus.OK, score_payload(payload))
            except (InputError, ScoreError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
            return
        kind, code = self._parse_definition_route(path)
        if kind == "collection":
            try:
                payload = self._read_json()
                created = self._store.create_scale(payload)
                self._send_json(HTTPStatus.CREATED, {"ok": True, "scale": created})
            except InputError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
            return
        if kind == "reset":
            try:
                reset_scale = self._store.reset_scale(code)
                self._send_json(HTTPStatus.OK, {"ok": True, "scale": reset_scale})
            except InputError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
            return
        if kind == "item":
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "message": "这个地址只支持 GET、PUT 或 DELETE 请求"},
            )
            return
        if path == "/api/scales":
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "message": "这个地址只支持 GET 请求"},
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "接口不存在"})

    def do_PUT(self) -> None:
        path = urlparse(self.path).path
        kind, code = self._parse_definition_route(path)
        if kind == "item":
            try:
                payload = self._read_json()
                updated = self._store.update_scale(code, payload)
                self._send_json(HTTPStatus.OK, {"ok": True, "scale": updated})
            except ScoreError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": str(exc)})
            except InputError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
            return
        if kind in ("collection", "reset") or path in ("/api/scales", "/api/score"):
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "message": "这个地址不支持 PUT 请求"},
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "接口不存在"})

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        kind, code = self._parse_definition_route(path)
        if kind == "item":
            try:
                self._store.delete_scale(code)
                self._send_json(HTTPStatus.OK, {"ok": True, "deleted": code})
            except ScoreError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": str(exc)})
            except InputError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
            return
        if kind in ("collection", "reset") or path in ("/api/scales", "/api/score"):
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "message": "这个地址不支持 DELETE 请求"},
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "接口不存在"})

    def _read_json(self) -> object:
        content_length = self.headers.get("Content-Length", "")
        if not content_length:
            raise InputError("请求内容为空")
        try:
            length = int(content_length)
        except ValueError as exc:
            raise InputError("请求长度不合法") from exc
        if length <= 0:
            raise InputError("请求内容为空")
        if length > MAX_BODY_BYTES:
            raise InputError("提交内容过大，请精简后重试")
        raw = self.rfile.read(length)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InputError("请求内容不是合法的 UTF-8 文本") from exc
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise InputError(
                f"请求内容不是合法 JSON：第 {exc.lineno} 行第 {exc.colno} 列"
            ) from exc

    def _send_index(self) -> None:
        try:
            body = INDEX_PATH.read_text(encoding="utf-8").encode("utf-8")
        except OSError as exc:
            raise InputError("网页文件不存在或无法读取，请检查 app/static/index.html") from exc
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_common_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: HTTPStatus, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_common_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_common_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )


class QuietWebRequestHandler(WebRequestHandler):
    """测试和自动化使用：不向终端打印每条请求日志。"""

    def log_message(self, format: str, *args: object) -> None:
        return
