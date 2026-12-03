"""演艺桁架安全扣件召回标准库 ThreadingHTTPServer HTTP API 服务。"""

from __future__ import annotations

import json
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from scaffoldkit.pipeline import (
    TrussKitPipelineConflictError,
    TrussKitPipelineStaleReceiptError,
    KitDispatchPipeline,
)

SCF_ROUTES: Tuple[Dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康检查与四维世代快照"},
    {"method": "GET", "path": "/routes", "summary": "列出全部已注册 HTTP 路由"},
    {"method": "GET", "path": "/api/v1/editions", "summary": "查询词典、目录、限制与遥测世代"},
    {"method": "GET", "path": "/api/v1/kits", "summary": "按查询参数执行演艺桁架安全扣件召回"},
    {"method": "POST", "path": "/api/v1/kits", "summary": "按 JSON 请求体执行演艺桁架安全扣件召回"},
    {"method": "GET", "path": "/api/v1/dispatch", "summary": "按询单承载下限输出成套扣件调拨清单（别名）"},
    {"method": "POST", "path": "/api/v1/dispatch", "summary": "按 JSON 请求体输出成套扣件调拨清单"},
    {"method": "GET", "path": "/api/v1/dispatch-list", "summary": "按询单承载下限输出成套扣件调拨清单"},
    {"method": "POST", "path": "/api/v1/dispatch-list", "summary": "按 JSON 请求体输出成套扣件调拨清单"},
    {"method": "GET", "path": "/api/v1/transfer-list", "summary": "调拨清单别名入口（transfer-list）"},
    {"method": "POST", "path": "/api/v1/transfer-list", "summary": "调拨清单别名入口（transfer-list）"},
    {"method": "GET", "path": "/api/v1/allocation", "summary": "调拨清单别名入口（allocation）"},
    {"method": "POST", "path": "/api/v1/allocation", "summary": "调拨清单别名入口（allocation）"},
    {"method": "GET", "path": "/api/v1/lexicon", "summary": "列出当前词典规则"},
    {"method": "POST", "path": "/api/v1/lexicon", "summary": "新增或更新词典规则并推进世代"},
    {"method": "GET", "path": "/api/v1/catalog", "summary": "列出在线主目录记录"},
    {"method": "POST", "path": "/api/v1/catalog/stage", "summary": "暂存目录变更批次并隔离坏行"},
    {"method": "POST", "path": "/api/v1/catalog/publish", "summary": "按乐观锁签发暂存批次"},
    {"method": "POST", "path": "/api/v1/catalog/restore", "summary": "按乐观锁回滚至历史目录世代"},
    {"method": "POST", "path": "/api/v1/restrictions", "summary": "设置或解除禁售/停权约束"},
    {"method": "POST", "path": "/api/v1/grants", "summary": "更新或撤销会话/文档访问授权"},
    {"method": "POST", "path": "/api/v1/telemetry", "summary": "写入双时点遥测或实验指标读数"},
    {"method": "POST", "path": "/api/v1/breaker/trip", "summary": "手工触发保护熔断"},
    {"method": "POST", "path": "/api/v1/breaker/reset", "summary": "重置保护熔断开关"},
    {"method": "GET", "path": "/api/v1/receipts/<receipt_id>", "summary": "核验历史回执是否仍与在线世代一致"},
    {"method": "POST", "path": "/api/v1/receipts/<receipt_id>/feedback", "summary": "提交绑定回执的业务反馈（陈旧回执返回 409）"},
)


class TrussKitHttpServer(ThreadingHTTPServer):
    """持有演艺桁架安全扣件召回管道实例的多线程标准库 HTTP 服务器。"""

    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], pipeline: KitDispatchPipeline) -> None:
        self.scf_pipeline = pipeline
        super().__init__(server_address, TrussKitRequestHandler)


_SCF_FLOOR_PARAM_KEYS = (
    "min_load_kn",
    "load_floor_kn",
    "load_floor",
    "floor",
    "carry_floor_kn",
    "carry_floor",
    "required_load_kn",
    "min_safe_load_kn",
    "load_lower_bound_kn",
    "load_lower_bound",
    "min_load",
    "承载下限",
)
_SCF_COUNT_PARAM_KEYS = (
    "required_count",
    "demand_count",
    "need_count",
    "target_count",
    "spare_count",
    "required_quantity",
    "quantity",
    "count",
    "need",
    "demand",
)


def _scf_pick_first(mapping: Any, keys: Tuple[str, ...], default: Any = None) -> Any:
    if not isinstance(mapping, dict):
        return default
    for scf_key in keys:
        if scf_key in mapping and mapping[scf_key] not in (None, ""):
            return mapping[scf_key]
    return default


def _scf_optional_int(scf_value: Any) -> Optional[int]:
    if scf_value in (None, ""):
        return None
    return int(scf_value)


class TrussKitRequestHandler(BaseHTTPRequestHandler):
    """处理演艺桁架安全扣件召回全部 JSON HTTP 请求并统一映射业务状态码。"""

    server_version = "scaffoldkit-stdlib/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_scf_json(self, status: int, body: Dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Service-Package", "scaffoldkit")
        self.end_headers()
        self.wfile.write(raw)

    def _read_scf_body(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0").strip()
        try:
            size = int(raw_len)
        except ValueError as exc:
            raise ValueError("SCF_INVALID_CONTENT_LENGTH") from exc
        if size <= 0:
            return {}
        if size > 1_048_576:
            raise ValueError("SCF_PAYLOAD_TOO_LARGE")
        blob = self.rfile.read(size)
        try:
            parsed = json.loads(blob.decode("utf-8"))
        except Exception as exc:
            raise ValueError("SCF_INVALID_JSON") from exc
        if not isinstance(parsed, dict):
            raise ValueError("SCF_BODY_MUST_BE_OBJECT")
        return parsed

    @property
    def _pipe(self) -> KitDispatchPipeline:
        return self.server.scf_pipeline  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        if route == "/healthz":
            status = self._pipe.read_scf_status()
            status["status"] = "ok"
            self._send_scf_json(HTTPStatus.OK, status)
            return

        if route == "/routes":
            self._send_scf_json(
                HTTPStatus.OK,
                {"service": "scaffoldkit", "routes": list(SCF_ROUTES)},
            )
            return

        if route == "/api/v1/editions":
            status = self._pipe.read_scf_status()
            self._send_scf_json(
                HTTPStatus.OK,
                {
                    "service": "scaffoldkit",
                    "editions": status["editions"],
                    "active_schema": status["active_schema"],
                    "breaker_tripped": status["breaker_tripped"],
                },
            )
            return

        if route == "/api/v1/lexicon":
            self._send_scf_json(
                HTTPStatus.OK,
                {"rules": self._pipe.list_scf_lexicon_rules()},
            )
            return

        if route == "/api/v1/catalog":
            self._send_scf_json(
                HTTPStatus.OK,
                {"rigkits": self._pipe.list_scf_catalog_items()},
            )
            return

        if route in (
            "/api/v1/kits",
            "/api/v1/dispatch",
            "/api/v1/dispatch-list",
            "/api/v1/transfer-list",
            "/api/v1/allocation",
        ):
            q_flat = {k: v[0] for k, v in qs.items() if v}
            q_text = q_flat.get("q", q_flat.get("query", ""))
            at = q_flat.get("at", "2026-12-02T10:00:00Z") or "2026-12-02T10:00:00Z"
            zone = q_flat.get("zone", q_flat.get("truss_profile", ""))
            user_id = q_flat.get("user_id") or None
            subject_id = q_flat.get("subject_id", "")
            layer = q_flat.get("layer", "")
            try:
                limit = max(1, min(20, int(q_flat.get("limit", "5"))))
            except ValueError:
                limit = 5
            floor_raw = _scf_pick_first(q_flat, _SCF_FLOOR_PARAM_KEYS)
            try:
                count_raw = _scf_optional_int(_scf_pick_first(q_flat, _SCF_COUNT_PARAM_KEYS))
                result = self._pipe.execute_scf_query(
                    query_text=q_text,
                    at=at,
                    zone=zone,
                    limit=limit,
                    user_id=user_id,
                    subject_id=subject_id,
                    layer=layer,
                    min_load_kn=floor_raw,
                    required_count=count_raw,
                    fallback_credibility=float(q_flat.get("fallback_credibility", "0.5")),
                    decay_half_life_h=float(q_flat.get("decay_half_life_h", "24.0")),
                )
            except ValueError as exc:
                self._send_scf_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_scf_json(HTTPStatus.OK, result)
            return

        if route.startswith("/api/v1/receipts/"):
            rid = urllib.parse.unquote(route[len("/api/v1/receipts/"):])
            if "/" not in rid and rid:
                chk = self._pipe.verify_scf_receipt(rid)
                code = HTTPStatus.OK if chk["valid"] else HTTPStatus.CONFLICT
                if chk["reason_code"] == "SCF_RECEIPT_NOT_FOUND":
                    code = HTTPStatus.NOT_FOUND
                self._send_scf_json(code, chk)
                return

        self._send_scf_json(
            HTTPStatus.NOT_FOUND,
            {"error": "SCF_ROUTE_NOT_FOUND", "path": route},
        )

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path.rstrip("/") or "/"
        try:
            body = self._read_scf_body()
        except ValueError as exc:
            self._send_scf_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        at = str(body.get("at", "2026-12-02T10:00:00Z"))
        try:
            if route in (
                "/api/v1/kits",
                "/api/v1/dispatch",
                "/api/v1/dispatch-list",
                "/api/v1/transfer-list",
                "/api/v1/allocation",
            ):
                hist_raw = body.get("history")
                hist_list: Optional[List[str]] = [str(x) for x in hist_raw] if isinstance(hist_raw, list) else None
                inquiry = body.get("inquiry") if isinstance(body.get("inquiry"), dict) else None
                floor_raw = body.get("min_load_kn", body.get("load_floor_kn", body.get("load_floor")))
                if floor_raw is None:
                    floor_raw = _scf_pick_first(body, _SCF_FLOOR_PARAM_KEYS)
                count_raw = body.get("required_count", body.get("demand_count", body.get("quantity")))
                if count_raw is None:
                    count_raw = _scf_pick_first(body, _SCF_COUNT_PARAM_KEYS)
                res = self._pipe.execute_scf_query(
                    query_text=str(body.get("query", body.get("text", ""))),
                    at=at,
                    zone=str(body.get("zone", body.get("truss_profile", ""))),
                    limit=max(1, min(20, int(body.get("limit", 5)))),
                    user_id=str(body["user_id"]) if body.get("user_id") else None,
                    subject_id=str(body.get("subject_id", "")),
                    layer=str(body.get("layer", "")),
                    history=hist_list,
                    min_load_kn=floor_raw,
                    required_count=count_raw,
                    fallback_credibility=float(body.get("fallback_credibility", 0.5)),
                    decay_half_life_h=float(body.get("decay_half_life_h", 24.0)),
                    inquiry=inquiry,
                )
                self._send_scf_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/lexicon":
                res = self._pipe.upsert_scf_lexicon_rule(body, at=at)
                self._send_scf_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/catalog/stage":
                rows = body.get("rows", [])
                if not isinstance(rows, list):
                    raise ValueError("SCF_ROWS_MUST_BE_LIST")
                res = self._pipe.stage_scf_catalog_batch(
                    batch_id=str(body.get("batch_id", "")),
                    rows=rows,
                    at=at,
                )
                self._send_scf_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/catalog/publish":
                res = self._pipe.publish_scf_catalog_batch(
                    batch_id=str(body.get("batch_id", "")),
                    expected_generation=int(body.get("expected_generation", 0)),
                    at=at,
                )
                self._send_scf_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/catalog/restore":
                res = self._pipe.restore_scf_catalog_generation(
                    target_generation=int(body.get("target_generation", 0)),
                    expected_generation=int(body.get("expected_generation", 0)),
                    at=at,
                )
                self._send_scf_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/restrictions":
                res = self._pipe.set_scf_restriction(body, at=at)
                self._send_scf_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/grants":
                res = self._pipe.upsert_scf_grant(body, at=at)
                self._send_scf_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/telemetry":
                res = self._pipe.ingest_scf_telemetry(body, at=at)
                self._send_scf_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/breaker/trip":
                res = self._pipe.trip_scf_breaker(str(body.get("reason", "SCF_MANUAL_TRIP")), at=at)
                self._send_scf_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/breaker/reset":
                res = self._pipe.reset_scf_breaker(at=at)
                self._send_scf_json(HTTPStatus.OK, res)
                return

            if route.startswith("/api/v1/receipts/") and route.endswith("/feedback"):
                rid = urllib.parse.unquote(route[len("/api/v1/receipts/"):-len("/feedback")])
                res = self._pipe.submit_scf_feedback(
                    receipt_id=rid,
                    note=str(body.get("note", "verified")),
                    at=at,
                )
                self._send_scf_json(HTTPStatus.OK, res)
                return

            self._send_scf_json(
                HTTPStatus.NOT_FOUND,
                {"error": "SCF_ROUTE_NOT_FOUND", "path": route},
            )
        except TrussKitPipelineConflictError as exc:
            self._send_scf_json(HTTPStatus.CONFLICT, {"error": str(exc), "conflict": True})
        except TrussKitPipelineStaleReceiptError as exc:
            self._send_scf_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "SCF_STALE_RECEIPT",
                    "check": exc.scf_check.serialize_scf_check(),
                },
            )
        except (ValueError, KeyError, TypeError) as exc:
            self._send_scf_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def create_scf_http_server(host: str, port: int, pipeline: KitDispatchPipeline) -> TrussKitHttpServer:
    """构造可立即 serve_forever 或由测试线程托管的 HTTP 服务器实例。"""
    return TrussKitHttpServer((host, int(port)), pipeline)
