"""M8 调拨清单需求契约测试。

逐条覆盖任务描述：
1. 从既有扣件召回入口按询单承载下限出调拨清单（pipeline / CLI / HTTP 三入口）；
2. 实测备件凑不齐时判断失联件补位，且失联件不得凭标称荷载挤掉实测件；
3. 实测荷载低于下限时安全门控把该件从召回池剔除；
4. 晚于查询时刻回传的读数不算已到；
5. 排序折减陈旧读数与兜底值可信度，清单写明依据；
6. 已禁租件补报极端荷载不得拉偏在用件标准化得分。
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Tuple

from scaffoldkit.bundle_ranker.rig_selector import scf_score_components
from scaffoldkit.cli import run_scf_cli
from scaffoldkit.db_store import StageRigLedger
from scaffoldkit.dispatch_allocation import (
    SCF_GATE_MEASURED_BELOW_FLOOR,
    SCF_GATE_NOMINAL_BELOW_FLOOR,
    SCF_ROLE_LOST_CONTACT_SUBSTITUTE,
    SCF_ROLE_MEASURED_PRIMARY,
    TrussKitDispatchService,
    scf_build_dispatch_list,
    scf_extract_load_floor,
    scf_extract_required_count,
)
from scaffoldkit.fatigue_metrics.contracts import TrussKitResolvedSignal
from scaffoldkit.http_app import create_scf_http_server
from scaffoldkit.kit_candidates.contracts import TrussKitRecallHit
from scaffoldkit.pipeline import KitDispatchPipeline
from scaffoldkit.seed_loader import load_scf_baseline_seed
from scaffoldkit.truss_registry.contracts import TrussKitCatalogItem

AT = "2026-12-02T10:00:00Z"
QUERY = "重型快拆扣 主架"


class TestDispatchFloorScenario(unittest.TestCase):
    """基于 baseline_seed 的端到端业务场景（种子数据即按本故事编排）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "dispatch.sqlite3"
        self.store = StageRigLedger(self.db_path)
        load_scf_baseline_seed(self.store.connection)
        self.pipe = KitDispatchPipeline(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _query(self, **kwargs: Any) -> Dict[str, Any]:
        kwargs.setdefault("query_text", QUERY)
        kwargs.setdefault("at", AT)
        return self.pipe.execute_scf_query(**kwargs)

    def test_floor_gate_removes_measured_below_floor_from_pool(self) -> None:
        """实测 7.6kN（SCF-601）低于下限 8kN：门控剔除，且不进入重排结果。"""
        res = self._query(min_load_kn=8, required_count=5)
        dl = res["dispatch_list"]
        excluded = {ex["kit_id"]: ex for ex in dl["excluded"]}
        self.assertIn("SCF-601", excluded)
        self.assertEqual(excluded["SCF-601"]["reason_code"], SCF_GATE_MEASURED_BELOW_FLOOR)
        self.assertAlmostEqual(excluded["SCF-601"]["load_value_kn"], 7.6, places=4)
        # 门控结果回灌召回池：approved_kits 与回执 item_ids 都不再含 601
        approved_ids = [e["kit_id"] for e in res["approved_kits"]]
        self.assertNotIn("SCF-601", approved_ids)
        self.assertNotIn("SCF-601", res["receipt"]["item_ids"])
        # 召回轨迹留痕
        self.assertTrue(any("load_floor_gate" in t for t in res["recall"]["relaxation_trace"]))

    def test_lost_contact_high_nominal_fills_gap_but_never_precedes_measured(self) -> None:
        """下限 8、需求 2：仅 SCF-602 实测合格；标称 12 的失联件 SCF-603 补位且排第二。"""
        res = self._query(min_load_kn=8, required_count=2)
        dl = res["dispatch_list"]
        items = dl["items"]
        self.assertEqual([i["kit_id"] for i in items], ["SCF-602", "SCF-603"])
        self.assertEqual(items[0]["allocation_role"], SCF_ROLE_MEASURED_PRIMARY)
        self.assertEqual(items[0]["contact_state"], "SCF_CONTACT_MEASURED")
        self.assertEqual(items[1]["allocation_role"], SCF_ROLE_LOST_CONTACT_SUBSTITUTE)
        self.assertEqual(items[1]["contact_state"], "SCF_CONTACT_LOST_CONTACT")
        # 失联件标称荷载（12.0）高于实测件（10.4），但清单顺序仍由实测件领衔
        self.assertGreater(items[1]["load"]["value_kn"], items[0]["load"]["value_kn"])
        self.assertEqual(dl["status_code"], "SCF_DISPATCH_FULFILLED_WITH_SUBSTITUTES")
        self.assertEqual(dl["allocation"]["selected_measured"], 1)
        self.assertEqual(dl["allocation"]["selected_substitutes"], 1)
        self.assertEqual(dl["allocation"]["unfilled_slots"], 0)
        self.assertTrue(dl["allocation"]["fulfilled"])
        # 补位件可信度被折减到兜底系数 0.5，而非满可信度
        self.assertAlmostEqual(items[1]["credibility"]["confidence"], 0.5, places=6)
        self.assertEqual(items[1]["credibility"]["source_credibility"], 0.5)

    def test_demand_one_keeps_nominal_lost_part_out_of_list(self) -> None:
        """需求仅 1 件时，两阶段配额只取实测榜首；高标称失联件不得挤入清单。"""
        res = self._query(min_load_kn=8, required_count=1)
        dl = res["dispatch_list"]
        self.assertEqual([i["kit_id"] for i in dl["items"]], ["SCF-602"])
        self.assertEqual(dl["items"][0]["allocation_role"], SCF_ROLE_MEASURED_PRIMARY)
        # 失联件仍是合格补位候选，只是没有缺口
        self.assertEqual(dl["allocation"]["lost_contact_candidates"], 1)
        self.assertEqual(dl["allocation"]["selected_substitutes"], 0)

    def test_nominal_below_floor_lost_part_cannot_substitute(self) -> None:
        """SCF-605 无读数且标称 5.4 < 8：纸面上也不满足下限，剔除并写明依据。"""
        res = self._query(min_load_kn=8, required_count=5)
        codes = {ex["kit_id"]: ex["reason_code"] for ex in res["dispatch_list"]["excluded"]}
        self.assertEqual(codes.get("SCF-605"), SCF_GATE_NOMINAL_BELOW_FLOOR)
        self.assertNotIn("SCF-605", [i["kit_id"] for i in res["dispatch_list"]["items"]])

    def test_stale_and_fallback_credibility_discount_in_ranking(self) -> None:
        """陈旧实测读数按半衰期衰减；兜底值按来源系数折减；排序分对可信度单调。"""
        res = self._query(min_load_kn=7, required_count=3)
        sigs = res["telemetry"]["signals"]
        s601 = sigs["SCF-601"]  # 31h 前读数
        s602 = sigs["SCF-602"]  # 30h 前读数
        s603 = sigs["SCF-603"]  # 无读数 → 标称兜底
        self.assertEqual(s601["contact_state"], "SCF_CONTACT_MEASURED")
        self.assertLess(s601["decay_factor"], 0.6)
        self.assertAlmostEqual(s601["confidence"], s601["decay_factor"], places=5)
        self.assertEqual(s603["contact_state"], "SCF_CONTACT_LOST_CONTACT")
        self.assertEqual(s603["source_kind"], "catalog_fallback")
        self.assertAlmostEqual(s603["confidence"], 0.5, places=6)
        # 同为 z=0 时，可信度越高排序分越高（折减确实进入排序）
        score_fresh = scf_score_components(0.03, 0.9, 0.0, 1.0)
        score_stale = scf_score_components(0.03, 0.9, 0.0, 0.4)
        score_fallback = scf_score_components(0.03, 0.9, 0.0, 0.5)
        self.assertGreater(score_fresh, score_fallback)
        self.assertGreater(score_fallback, score_stale)
        # 需求 3：两件实测（含陈旧的 601）先于标称 12 的失联 603 入单
        ids = [(i["kit_id"], i["allocation_role"]) for i in res["dispatch_list"]["items"]]
        self.assertEqual(ids, [
            ("SCF-602", SCF_ROLE_MEASURED_PRIMARY),
            ("SCF-601", SCF_ROLE_MEASURED_PRIMARY),
            ("SCF-603", SCF_ROLE_LOST_CONTACT_SUBSTITUTE),
        ])
        # approved_kits 的 signal 块也携带可信度字段
        for entry in res["approved_kits"]:
            self.assertIn("confidence", entry["signal"])
            self.assertIn("contact_state", entry["signal"])

    def test_future_reading_after_query_time_not_counted_for_gate(self) -> None:
        """查询时刻之后回传/采样的读数不算已到：不能影响门控采用的实测值。"""
        # 种子里 SCF-601 已有一条 2026-12-02T20:00 的 2.1kN 未来读数；
        # 再给 SCF-602 补一条查询后到达的 0.5kN 极端低值。
        self.pipe.ingest_scf_telemetry(
            {
                "kit_id": "SCF-602", "value": 0.5, "unit": "kN", "schema_ver": "v2",
                "sampled_at": "2026-12-02T11:00:00Z", "ingested_at": "2026-12-02T11:01:00Z",
            },
            AT,
        )
        res = self._query(min_load_kn=8, required_count=2)
        items = {i["kit_id"]: i for i in res["dispatch_list"]["items"]}
        # 602 仍以查询前有效实测 10.4 通过门控并领衔，未来 0.5 未拉低它
        self.assertIn("SCF-602", items)
        self.assertAlmostEqual(items["SCF-602"]["load"]["value_kn"], 10.4, places=4)
        self.assertEqual(items["SCF-602"]["evidence"]["pit_ignored_readings"], 1)
        # 601 的门控依据明确写出使用 7.6 且未来读数被忽略
        excl = {ex["kit_id"]: ex for ex in res["dispatch_list"]["excluded"]}
        self.assertIn("SCF-601", excl)
        self.assertIn("7.600", excl["SCF-601"]["basis"])
        self.assertIn("晚于查询时刻", excl["SCF-601"]["basis"])
        # PIT 诊断汇总
        diag = res["dispatch_list"]["pit_diagnostics"]
        self.assertGreaterEqual(diag["readings_ignored_as_not_arrived"], 2)

    def test_late_arrival_even_with_old_sample_is_not_arrived(self) -> None:
        """采样早但到达晚于查询时刻的读数同样不算已到，件按失联兜底处理。"""
        self.pipe.ingest_scf_telemetry(
            {
                "kit_id": "SCF-603", "value": 50.0, "unit": "kN", "schema_ver": "v2",
                "sampled_at": "2026-12-01T00:00:00Z", "ingested_at": "2026-12-03T00:00:00Z",
            },
            "2026-12-03T00:01:00Z",
        )
        res = self._query(min_load_kn=8, required_count=2)
        item603 = next(i for i in res["dispatch_list"]["items"] if i["kit_id"] == "SCF-603")
        self.assertEqual(item603["contact_state"], "SCF_CONTACT_LOST_CONTACT")
        self.assertAlmostEqual(item603["load"]["value_kn"], 12.0, places=4)  # 仍是标称兜底
        self.assertIn("晚于查询时刻", item603["basis"])
        # 查询时刻之后该读数到达，则在更晚的评估时点成为有效实测
        later = self._query(at="2026-12-03T12:00:00Z", min_load_kn=8, required_count=2)
        sig603 = later["telemetry"]["signals"]["SCF-603"]
        self.assertEqual(sig603["source_kind"], "telemetry_live")
        self.assertAlmostEqual(sig603["canonical_value"], 50.0, places=4)

    def test_banned_kit_extreme_report_cannot_skew_inuse_zscore(self) -> None:
        """已禁租 SCF-604 补报 9999kN 极端荷载：在用件 z 分逐位不变。"""
        clean = self._query(zone="")
        z_clean = {k: v["z_score"] for k, v in clean["telemetry"]["signals"].items()}
        self.pipe.ingest_scf_telemetry(
            {
                "kit_id": "SCF-604", "value": 9999.0, "unit": "kN", "schema_ver": "v9",
                "sampled_at": "2026-12-02T09:50:00Z", "ingested_at": "2026-12-02T09:51:00Z",
            },
            "2026-12-02T09:51:00Z",
        )
        poisoned = self._query(zone="")
        z_poison = {k: v["z_score"] for k, v in poisoned["telemetry"]["signals"].items()}
        for kid in ("SCF-601", "SCF-602", "SCF-603", "SCF-605"):
            self.assertAlmostEqual(z_clean[kid], z_poison[kid], places=9)
        # 极端值只让禁租件自身成为离群 z，且它不在标准化参照池/清单/获批结果中
        self.assertGreater(z_poison["SCF-604"], 100.0)
        pool = poisoned["dispatch_list"]["standardization_reference_pool"]
        self.assertNotIn("SCF-604", pool)
        self.assertEqual(set(pool), set(poisoned["visibility"]["visible_ids"]))
        self.assertFalse(any(i["kit_id"] == "SCF-604" for i in poisoned["dispatch_list"]["items"]))
        self.assertFalse(any(e["kit_id"] == "SCF-604" for e in poisoned["approved_kits"]))

    def test_dispatch_list_writes_explicit_basis_for_every_line(self) -> None:
        """清单每件与整单都写明依据，且整体可 JSON 序列化。"""
        res = self._query(min_load_kn=8, required_count=2)
        dl = res["dispatch_list"]
        self.assertTrue(dl["basis_notes"])
        for note in dl["basis_notes"]:
            self.assertIsInstance(note, str)
            self.assertGreater(len(note), 10)
        for item in dl["items"]:
            self.assertTrue(item["basis"])
            self.assertTrue(item["reasons"])
            self.assertIn("evidence", item)
            self.assertIn("confidence", item["credibility"])
        for ex in dl["excluded"]:
            self.assertTrue(ex["basis"])
        encoded = json.dumps(dl, ensure_ascii=False)
        self.assertIn("SCF-603", encoded)

    def test_no_floor_returns_layered_dispatch_without_gate(self) -> None:
        """未给下限时不做硬门控：状态为 NO_FLOOR，全部召回命中按角色分层入单。"""
        res = self._query(limit=10)
        dl = res["dispatch_list"]
        self.assertEqual(dl["status_code"], "SCF_DISPATCH_NO_FLOOR")
        self.assertIsNone(dl["load_floor_kn"])
        ids = [i["kit_id"] for i in dl["items"]]
        self.assertIn("SCF-602", ids)
        self.assertTrue(all(i["basis"] for i in dl["items"]))
        # 既有召回结果结构保持不变
        self.assertGreaterEqual(len(res["approved_kits"]), 1)
        self.assertTrue(res["receipt"]["receipt_id"])

    def test_floor_and_count_parameter_aliases_and_text_extraction(self) -> None:
        """边界参数兼容多种命名，并能从询单文本解析下限与件数。"""
        self.assertAlmostEqual(scf_extract_load_floor("重型快拆扣 主架 承载下限8kN"), 8.0)
        self.assertAlmostEqual(scf_extract_load_floor("询单承载下限为 10.5 kN"), 10.5)
        self.assertAlmostEqual(scf_extract_load_floor("min load 9kN"), 9.0)
        self.assertAlmostEqual(scf_extract_load_floor("下限 8000N"), 8.0)
        self.assertIsNone(scf_extract_load_floor("重型快拆扣 主架"))
        # 规格数字不得被误判为下限
        self.assertIsNone(scf_extract_load_floor("50mm铝桁架旋转双扣件 10kN 主架"))
        self.assertEqual(scf_extract_required_count("重型快拆扣 主架 需2套"), 2)
        self.assertEqual(scf_extract_required_count("需求 3 件备用"), 3)
        self.assertIsNone(scf_extract_required_count("重型快拆扣 主架"))
        # 文本内嵌下限+件数经管道生效
        res = self._query(query_text="重型快拆扣 主架 承载下限8kN 需2套")
        self.assertEqual(res["load_floor_kn"], 8.0)
        self.assertEqual(res["required_count"], 2)
        self.assertEqual([i["kit_id"] for i in res["dispatch_list"]["items"]], ["SCF-602", "SCF-603"])
        # inquiry 嵌套对象与中文键
        res2 = self.pipe.execute_scf_query(
            QUERY, at=AT, inquiry={"承载下限": "7.0", "需求数量": 3},
        )
        self.assertEqual(res2["load_floor_kn"], 7.0)
        self.assertEqual(res2["required_count"], 3)
        # 非法下限返回 ValueError（HTTP 层映射 400、CLI 层映射退出码 2）
        with self.assertRaises(ValueError):
            self._query(min_load_kn=-1)

    def test_dispatch_service_direct_construction(self) -> None:
        """TrussKitDispatchService 可直接用管道四件套构建清单。"""
        items = self.pipe.scf_catalog.list_scf_items()
        parsed = self.pipe.scf_lexicon.parse_scf_request(QUERY, AT)
        vis = self.pipe.scf_restriction.evaluate_scf_items(items, AT, None)
        rec = self.pipe.scf_recall.retrieve_scf_candidates(parsed, items, vis, "")
        bundle = self.pipe.scf_telemetry.resolve_scf_bundle(items, AT, tuple(vis.scf_visible_ids))
        dl = TrussKitDispatchService().build_scf_dispatch_list(
            query_text=QUERY, evaluated_at=AT, recall_result=rec, rig_packs=items,
            signal_bundle=bundle, visibility=vis, min_load_kn=8, required_count=2,
        )
        self.assertEqual([i.kit_id for i in dl.scf_items], ["SCF-602", "SCF-603"])
        self.assertTrue(dl.scf_basis_notes)


class TestDispatchAllocatorSynthetic(unittest.TestCase):
    """用合成对象锁定“实测优先、标称补位不得挤位”的与种子无关的不变量。"""

    def _item(self, kid: str, nominal: float, base: float = 0.9) -> TrussKitCatalogItem:
        return TrussKitCatalogItem(
            kit_id=kid, rigkit_title=kid, truss_profile="T1", rigkit_code=kid,
            scf_tags=("扣件",), safe_load_kn=nominal, scf_base_score=base,
            rigkit_exp_pos=1, rigkit_is_new=False,
            scf_win_start="2026-01-01T00:00:00Z", scf_win_end="2027-01-01T00:00:00Z",
        )

    def _hit(self, kid: str, rrf: float = 0.04) -> TrussKitRecallHit:
        return TrussKitRecallHit(
            kit_id=kid, scf_bm25=1.0, scf_sec_raw=1.0, scf_rrf=rrf, scf_ips=1.0,
            scf_matched=("扣件",), scf_ch_note="t",
        )

    def _signal(self, kid: str, value: float, live: bool, confidence: float) -> TrussKitResolvedSignal:
        return TrussKitResolvedSignal(
            kit_id=kid, scf_canon_val=value, scf_obs_unit="kN", scf_zscore=0.0,
            scf_src_kind="telemetry_live" if live else "catalog_fallback",
            scf_schema_ver="v2" if live else "nominal",
            scf_fb_reason="" if live else "SCF_CATALOG_NOMINAL_FALLBACK",
            scf_decay=confidence if live else 1.0,
            scf_confidence=confidence,
            scf_contact_state="SCF_CONTACT_MEASURED" if live else "SCF_CONTACT_LOST_CONTACT",
        )

    def test_high_nominal_lost_cannot_displace_fresh_measured(self) -> None:
        items = [self._item("M-FRESH", 6.0), self._item("L-NOMINAL", 12.0)]
        hits = [self._hit("L-NOMINAL", 0.05), self._hit("M-FRESH", 0.03)]
        signals = {
            "M-FRESH": self._signal("M-FRESH", 6.2, True, 0.98),
            "L-NOMINAL": self._signal("L-NOMINAL", 12.0, False, 0.5),
        }
        # 需求 1：无论标称多高、RRF 多强，唯一席位给实测件
        dl1 = scf_build_dispatch_list(
            query_text="q", evaluated_at=AT, hits=hits, items=items, signals=signals,
            floor_kn=5.0, required_count=1,
        )
        self.assertEqual([i.kit_id for i in dl1.scf_items], ["M-FRESH"])
        self.assertEqual(dl1.scf_items[0].allocation_role, SCF_ROLE_MEASURED_PRIMARY)
        # 需求 2：实测领衔，失联件以补位角色第二
        dl2 = scf_build_dispatch_list(
            query_text="q", evaluated_at=AT, hits=hits, items=items, signals=signals,
            floor_kn=5.0, required_count=2,
        )
        self.assertEqual([(i.kit_id, i.allocation_role) for i in dl2.scf_items], [
            ("M-FRESH", SCF_ROLE_MEASURED_PRIMARY),
            ("L-NOMINAL", SCF_ROLE_LOST_CONTACT_SUBSTITUTE),
        ])
        self.assertEqual(dl2.scf_status, "SCF_DISPATCH_FULFILLED_WITH_SUBSTITUTES")

    def test_measured_below_floor_hard_gate_even_if_fresh(self) -> None:
        items = [self._item("M-LOW", 4.0)]
        hits = [self._hit("M-LOW")]
        signals = {"M-LOW": self._signal("M-LOW", 4.2, True, 1.0)}
        dl = scf_build_dispatch_list(
            query_text="q", evaluated_at=AT, hits=hits, items=items, signals=signals,
            floor_kn=5.0, required_count=2,
        )
        self.assertEqual(dl.scf_items, ())
        self.assertEqual(dl.scf_status, "SCF_DISPATCH_EMPTY")
        self.assertEqual(len(dl.scf_excluded), 1)
        self.assertEqual(dl.scf_excluded[0].reason_code, SCF_GATE_MEASURED_BELOW_FLOOR)
        self.assertNotIn("M-LOW", dl.scf_eligible_ids)


class TestDispatchCliAndHttp(unittest.TestCase):
    """CLI 与 HTTP 入口契约（与 README 快速开始同一入口）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "entry.sqlite3"
        self.store = StageRigLedger(self.db_path)
        load_scf_baseline_seed(self.store.connection)
        self.pipe = KitDispatchPipeline(self.store)
        self.server = create_scf_http_server("127.0.0.1", 0, self.pipe)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)
        self.store.close()
        self._tmp.cleanup()

    def _http(self, method: str, path: str, body: Dict[str, Any] | None = None) -> Tuple[int, Dict[str, Any]]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return int(err.code), json.loads(err.read().decode("utf-8"))

    def test_cli_recall_kits_and_dispatch_subcommand(self) -> None:
        cli_db = str(Path(self._tmp.name) / "cli.sqlite3")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = run_scf_cli([
                "--db", cli_db, "recall-kits", "--query", QUERY, "--at", AT,
                "--min-load-kn", "8", "--required-count", "2",
            ])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["load_floor_kn"], 8.0)
        self.assertEqual([i["kit_id"] for i in out["dispatch_list"]["items"]], ["SCF-602", "SCF-603"])

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = run_scf_cli([
                "--db", cli_db, "dispatch-list", "--query", f"{QUERY} 承载下限7kN 需3套", "--at", AT,
            ])
        self.assertEqual(rc2, 0)
        out2 = json.loads(buf2.getvalue())
        self.assertEqual(out2["entry"], "dispatch-list")
        self.assertEqual(out2["load_floor_kn"], 7.0)
        self.assertEqual(out2["required_count"], 3)
        self.assertEqual(
            [(i["kit_id"], i["allocation_role"]) for i in out2["dispatch_list"]["items"]],
            [
                ("SCF-602", SCF_ROLE_MEASURED_PRIMARY),
                ("SCF-601", SCF_ROLE_MEASURED_PRIMARY),
                ("SCF-603", SCF_ROLE_LOST_CONTACT_SUBSTITUTE),
            ],
        )

    def test_http_kits_and_dispatch_routes(self) -> None:
        st, qr = self._http("POST", "/api/v1/kits", {
            "text": QUERY, "at": AT, "min_load_kn": 8, "required_count": 2,
        })
        self.assertEqual(st, 200)
        self.assertEqual([i["kit_id"] for i in qr["dispatch_list"]["items"]], ["SCF-602", "SCF-603"])

        st, dr = self._http("POST", "/api/v1/dispatch-list", {
            "query": QUERY, "at": AT, "load_floor": "8kN", "demand_count": 2,
        })
        self.assertEqual(st, 200)
        self.assertEqual(dr["dispatch_list"]["status_code"], "SCF_DISPATCH_FULFILLED_WITH_SUBSTITUTES")

        st, gr = self._http("GET", f"/api/v1/dispatch?query={urllib.parse.quote(QUERY)}&at={AT}&min_load_kn=8&required_count=2")
        self.assertEqual(st, 200)
        self.assertIn("dispatch_list", gr)

        st, bad = self._http("POST", "/api/v1/kits", {"query": QUERY, "min_load_kn": -2})
        self.assertEqual(st, 400)
        self.assertIn("error", bad)

        st, routes = self._http("GET", "/routes")
        self.assertEqual(st, 200)
        paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/v1/dispatch-list", paths)
        self.assertIn("/api/v1/dispatch", paths)


if __name__ == "__main__":
    unittest.main()
