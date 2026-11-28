"""本地协作服务的规则测试（全部使用虚构合成资料）。"""
import unittest

from collab import (
    ALLOWED,
    BLOCKED_RELINK,
    BLOCKED_SCOPE,
    DENIED_CONSENT,
    DENIED_EMERGENCY,
    DENIED_NO_BASIS,
    DENIED_ON_DUTY,
    DENIED_QUALIFICATION,
    WAIT_LICENSE,
    AccessError,
    Collaboration,
    CollaborationError,
    build_engine,
    build_snapshot,
)
from transcript import load


def synthetic_observation(observed, source, kind, record_id, payload,
                          relates_to=None):
    return {
        "observed": observed,
        "source": source,
        "kind": kind,
        "record_id": record_id,
        "relates_to": relates_to or [],
        "payload": payload,
    }


class DatasetRules(unittest.TestCase):
    """基于随仓库提供的演练事件流逐条核对题面规则。"""

    @classmethod
    def setUpClass(cls):
        _, rows = load()
        cls.rows = rows
        cls.engine = build_engine()

    def statuses(self, evaluation):
        return {item["record_id"]: item["status"] for item in evaluation["decisions"]}

    # R1/R2 登记入口与核身职责
    def test_encounter_accepts_temp_number_before_identity(self):
        case = self.engine.cases["case-old"]
        self.assertEqual(case.local_no, "T-16")
        self.assertIsNone(case.patient_ref)  # 身份事后补验
        before = build_snapshot(31)
        self.assertIsNone(before.person_of("case-old"))

    def test_same_local_no_at_other_site_is_distinct_case(self):
        folder_ids = {seg["case_id"] for seg in
                      self.engine.folder("person-72")["segments"]}
        self.assertEqual(folder_ids, {"case-old", "case-new"})
        self.assertEqual(self.engine.person_of("case-else"), "person-31")
        self.assertEqual(self.engine.cases["case-old"].local_no,
                         self.engine.cases["case-else"].local_no)
        self.assertNotEqual(self.engine.cases["case-old"].site,
                            self.engine.cases["case-else"].site)

    def test_only_identity_link_role_can_merge(self):
        rows = [row for row in self.rows if row["record_id"] != "link-confirm"]
        engine = Collaboration(rows)
        with self.assertRaises(CollaborationError):
            engine.confirm_identity("link-bad", ("case-old", "case-new"),
                                    "person-72", "doctor-a", 32)
        engine.confirm_identity("link-ok", ("case-old", "case-new"),
                                "person-72", "registrar", 32)
        self.assertEqual(engine.person_of("case-old"), "person-72")

    # R3 合并保留每段诊疗来源和负责组
    def test_merge_preserves_every_segment_provenance(self):
        segments = self.engine.folder("person-72")["segments"]
        by_id = {seg["case_id"]: seg for seg in segments}
        self.assertEqual(by_id["case-old"]["case_group"], "group-a")
        self.assertEqual(by_id["case-old"]["local_no"], "T-16")
        self.assertEqual(by_id["case-new"]["local_no"], "Q-52")
        self.assertEqual({seg["source"] for seg in segments}, {"registry"})
        # 记录原始来源段不因合并被改写
        self.assertEqual(self.engine.records["record-triage"].origin_case_id, "case-old")

    # R4 临时编号不能成为长期授权
    def test_temp_number_never_authorizes_by_itself(self):
        # 紧急窗口（5..55）之外、同意撤回之后：紧急依据已失去，临时号本身不授权
        view = self.engine.evaluate_request("doctor-12", "case-old",
                                            ("record-triage",), 60)
        self.assertEqual(self.statuses(view)["record-triage"], DENIED_EMERGENCY)

    # R5 会诊医生以本单位认证身份接案
    def test_own_organization_qualification_required(self):
        extra = self.rows + [
            synthetic_observation(40, "consult", "staff-proof", "doctor-x",
                                  {"issuer": "clinic-remote", "subject": "doctor-99",
                                   "qualified": ["triage"], "expires": 130}),
        ]
        engine = Collaboration(extra)
        self.assertIsNone(engine.valid_proof("doctor-99", 40, "image"))
        self.assertEqual(engine.missing_qualifications(
            "doctor-99", ("image", "triage"), 40), ("image",))
        view = engine.evaluate_request("doctor-99", "case-new",
                                       ("record-image",), 40)
        self.assertEqual(view["missing_qualifications"], ["image"])
        self.assertFalse(view["actor_is_owner"])

    def test_expired_qualification_does_not_qualify(self):
        self.assertIsNone(self.engine.valid_proof("doctor-10", 131, "image"))
        self.assertEqual(self.engine.missing_qualifications(
            "doctor-10", ("image",), 131), ("image",))

    # R6 派驻资格、当班接任、患者同意共同约束普通会诊
    def test_ordinary_consult_needs_all_three_conditions(self):
        # t=40：doctor-10 持资格、在班，但同意 t=37 才出现
        view = self.engine.evaluate_request("doctor-10", "case-new",
                                            ("record-image", "record-detail"), 40)
        statuses = self.statuses(view)
        self.assertEqual(set(statuses.values()), {ALLOWED})

        # t=36：同意尚未出现
        early = self.engine.evaluate_request("doctor-10", "case-new",
                                             ("record-image", "record-detail"), 36)
        self.assertEqual(set(self.statuses(early).values()), {DENIED_NO_BASIS})

        # 非当班医生（无排班覆盖）
        outsider = self.engine.evaluate_request("doctor-99", "case-new",
                                                ("record-image",), 40)
        self.assertFalse(outsider["actor_is_owner"])

    # R7 紧急登记：独立资格 + 现场接案证据，类别最少且有期限
    def test_emergency_requires_independent_proof_and_shift_evidence(self):
        with self.assertRaises(CollaborationError):
            Collaboration([
                synthetic_observation(0, "registry", "encounter", "c1",
                                      {"site": "north", "local_no": "Z-1",
                                       "patient_ref": None, "case_group": "g"}, []),
                synthetic_observation(1, "consult", "staff-proof", "p1",
                                      {"issuer": "clinic-remote", "subject": "d1",
                                       "qualified": ["triage"], "expires": 90}),
                synthetic_observation(2, "floor", "shift", "s1",
                                      {"issuer": "floor-north", "doctor": "d1",
                                       "role": "respond", "from": 0, "until": 50,
                                       "case_group": "g"}, ["c1"]),
                synthetic_observation(3, "floor", "emergency", "e-bad",
                                      {"reason": "", "allowed": ["triage"],
                                       "from": 3, "until": 20},
                                      ["c1", "s1", "p1"]),
            ])
        with self.assertRaises(CollaborationError):
            Collaboration([
                synthetic_observation(0, "registry", "encounter", "c1",
                                      {"site": "north", "local_no": "Z-1",
                                       "patient_ref": None, "case_group": "g"}, []),
                synthetic_observation(1, "consult", "staff-proof", "p1",
                                      {"issuer": "clinic-remote", "subject": "d1",
                                       "qualified": ["triage"], "expires": 90}),
                synthetic_observation(2, "floor", "shift", "s1",
                                      {"issuer": "floor-north", "doctor": "d1",
                                       "role": "respond", "from": 0, "until": 50,
                                       "case_group": "g"}, ["c1"]),
                synthetic_observation(3, "floor", "emergency", "e-wide",
                                      {"reason": "扩大类别", "allowed": ["full-note"],
                                       "from": 3, "until": 20},
                                      ["c1", "s1", "p1"]),
            ])

    def test_emergency_window_half_open_and_minimal_categories(self):
        at9 = self.engine.evaluate_retrieve("get-a", as_of=17)
        statuses = self.statuses(at9)
        self.assertEqual(statuses["record-triage"], ALLOWED)  # 独立可理解
        self.assertNotEqual(statuses["record-image"], ALLOWED)  # 成套、且不在最少类别
        # t=55 为区间终点（不含）：紧急依据失效
        edge = self.engine.evaluate_request("doctor-10", "case-old",
                                            ("record-triage",), 55)
        self.assertEqual(self.statuses(edge)["record-triage"], DENIED_EMERGENCY)

    # R8 事后审阅可看到启用理由和期限
    def test_review_shows_emergency_reason_and_window(self):
        review = self.engine.privacy_review("get-a")
        emergency = review["evidence"]["emergency"]
        self.assertEqual(emergency["window"], [5, 55])
        self.assertTrue(emergency["reason"])
        self.assertFalse(review["correction_required"])

    # R9 普通会诊资料等到相应许可出现
    def test_ordinary_material_waits_for_license(self):
        view = self.engine.evaluate_request("doctor-10", "case-new",
                                            ("record-image", "record-detail"), 30)
        self.assertEqual(set(self.statuses(view).values()), {DENIED_NO_BASIS})

    # R10 成套记录：只获准其一时说明等补许可，不交付会被误读的片段
    def test_grouped_record_partial_license_is_pending_not_partial(self):
        # 构造“只批准 image、未批准 full-note”的部分许可场景
        rows = [row for row in self.rows
                if row["record_id"] not in ("consent-case", "withdraw-case")]
        rows.append(synthetic_observation(
            36, "patient", "consent", "consent-partial",
            {"patient": "person-72", "allow": ["image"], "from": 36, "until": 120},
            ["case-new", "doctor-a"]))
        rows.append(synthetic_observation(
            64, "patient", "withdraw", "withdraw-partial",
            {"patient": "person-72", "effective_at": 64},
            ["consent-partial"]))
        engine = Collaboration(rows)
        partial = engine.evaluate_request("doctor-10", "case-new",
                                          ("record-image",), 40)
        decision = partial["decisions"][0]
        self.assertEqual(decision["status"], WAIT_LICENSE)
        self.assertIn("full-note", decision["missing"])
        # 两类均获准时整套可交付
        full = self.engine.evaluate_request("doctor-10", "case-new",
                                            ("record-image", "record-detail"), 40)
        self.assertTrue(all(item["deliverable"] for item in full["decisions"]))

    # R10 交付端分别确认收取；unknown 表示在路上
    def test_delivery_side_confirms_each_group_separately(self):
        on_route = {d.delivery_ref: d for d in self.engine.deliveries(as_of=17)}
        self.assertEqual(on_route["C-19"].state, "received")
        self.assertEqual(on_route["C-20"].state, "unknown")
        later = {d.delivery_ref: d for d in self.engine.deliveries()}
        self.assertEqual(later["C-20"].state, "not-received")
        # 重复来件去重，保留实际收到时刻
        self.assertEqual(later["C-19"].received_at, 15)

    # R11 手工关联到新病例后，原紧急访问不能继续读
    def test_relink_invalidates_old_emergency_access(self):
        engine = Collaboration(self.rows)
        # 紧急窗口内先验证可用
        before = engine.evaluate_request("doctor-10", "case-old",
                                         ("record-triage",), 20)
        self.assertEqual(self.statuses(before)["record-triage"], ALLOWED)
        engine.relink_record("record-triage", "case-new", "registrar", 25)
        after = engine.evaluate_request("doctor-10", "case-new",
                                        ("record-triage",), 26)
        self.assertEqual(self.statuses(after)["record-triage"], BLOCKED_RELINK)
        # 原始来源段保留
        self.assertEqual(engine.records["record-triage"].origin_case_id, "case-old")
        self.assertEqual(engine.records["record-triage"].case_id, "case-new")

    def test_relink_requires_identity_role(self):
        with self.assertRaises(CollaborationError):
            self.engine.relink_record("record-triage", "case-new", "doctor-a", 25)

    # R12 已交付部分保留当时身份证明、授权与收件事实
    def test_legally_delivered_emergency_part_keeps_evidence(self):
        review = build_snapshot(31).privacy_review("get-a")
        evidence = review["evidence"]
        self.assertEqual(evidence["identity_at_that_time"], "未核身")
        self.assertEqual(evidence["emergency"]["id"], "exception-a")
        refs = {item["delivery_ref"] for item in evidence["receipts"]}
        self.assertIn("C-19", refs)

    # R13 范围未查清：限制下一次交付；确知的当前患者可独立获准处置
    def test_unclear_scope_blocks_next_delivery_but_current_patient_can_proceed(self):
        rows = [
            synthetic_observation(0, "registry", "encounter", "c-fog",
                                  {"site": "north", "local_no": "F-9",
                                   "patient_ref": None, "case_group": "group-a"}, []),
            synthetic_observation(1, "registry", "record", "r-fog",
                                  {"category": "triage", "standalone": True,
                                   "text": "虚构待核身分诊文字。"}, ["c-fog"]),
        ]
        engine = Collaboration(rows)
        blocked = engine.evaluate_request("doctor-10", "c-fog", ("r-fog",), 10)
        self.assertEqual(self.statuses(blocked)["r-fog"], BLOCKED_SCOPE)
        # 另一已确知患者的获准处置不受影响
        current = self.engine.evaluate_request("doctor-10", "case-new",
                                               ("record-image", "record-detail"), 40)
        self.assertTrue(all(item["deliverable"] for item in current["decisions"]))

    # R14 撤回不改写已结束会诊，也不恢复已失去紧急依据的访问
    def test_withdraw_does_not_rewrite_history_or_revive_emergency(self):
        # 撤回（t=64）后 get-b 全部不予交付
        get_b = self.engine.evaluate_retrieve("get-b")
        self.assertTrue(all(item["status"] != ALLOWED
                            for item in get_b["decisions"]))
        # 历史收件仍是 received
        receipts = {d.delivery_ref: d.state for d in self.engine.deliveries()}
        self.assertEqual(receipts["C-19"], "received")
        # 紧急窗口已结束，撤回不能“恢复”它；状态明确标记为紧急依据失效
        after = self.engine.evaluate_request("doctor-10", "case-old",
                                             ("record-triage",), 66)
        self.assertEqual(self.statuses(after)["record-triage"], DENIED_EMERGENCY)

    # R15 交班：新任当班人接案，旧当班人请求被拒
    def test_handoff_changes_owner_and_binds_requests(self):
        self.assertEqual(self.engine.owner_at("case-new", 60), "doctor-10")
        self.assertEqual(self.engine.owner_at("case-new", 66), "doctor-12")
        old = self.engine.evaluate_request("doctor-10", "case-new",
                                           ("record-image",), 66)
        self.assertFalse(old["actor_is_owner"])
        self.assertNotIn(ALLOWED, self.statuses(old).values())

    # R15 联络人只查联系是否送达，看不到归属，也不能借撤回/重新挂号探查
    def test_liaison_is_contact_only(self):
        view = self.engine.liaison_deliveries("liaison-a")
        self.assertEqual(view["patient_ref"], "***")
        self.assertTrue(all("state" in item for item in view["deliveries"]))
        self.assertNotIn("record_id", str(view))
        with self.assertRaises(AccessError):
            self.engine.liaison_attribution_lookup("liaison-a")
        with self.assertRaises(AccessError):
            self.engine.patient_view("person-72", "link-22")

    # R16 当班医护视图：份额、收件状态、缺的资格
    def test_staff_view_reports_share_receipts_and_gaps(self):
        view = self.engine.staff_view("doctor-12", "case-new", 67)
        self.assertEqual(view["role"], "on-duty-staff")
        self.assertIn("shareable_categories", view)
        self.assertIn("missing_qualifications", view)
        self.assertIn("deliveries", view)

    # R17 患者/获准代表视图：使用范围与撤回结果
    def test_patient_view_shows_scope_and_withdrawal(self):
        view = self.engine.patient_view("person-72", "person-72")
        consent = next(item for item in view["ordinary_consents"]
                       if item["consent_id"] == "consent-case")
        self.assertTrue(consent["withdrawn"])
        self.assertEqual(consent["window"][1], 64)
        self.assertTrue(view["actual_receipts"])
        self.engine.add_representative("person-72", "rep-5")
        rep_view = self.engine.patient_view("person-72", "rep-5")
        self.assertEqual(rep_view["person"], "person-72")

    # R18 隐私负责人：后续核对/交班后判断是否需要纠正
    def test_privacy_officer_flags_cross_group_correction(self):
        rows = self.rows + [
            synthetic_observation(70, "registry", "encounter", "case-west",
                                  {"site": "north", "local_no": "W-2",
                                   "patient_ref": None, "case_group": "group-c"}, []),
            synthetic_observation(71, "registry", "identity-link", "link-west",
                                  {"person": "person-72", "confirmed_at": 71,
                                   "preserve_source": True},
                                  ["case-west", "case-old", "registrar"]),
        ]
        engine = Collaboration(rows)
        review = engine.privacy_review("get-a")
        self.assertTrue(review["correction_required"])
        self.assertTrue(any("负责组" in reason for reason in review["reasons"]))

    def test_privacy_officer_sees_handoff_note_when_no_correction(self):
        review = self.engine.privacy_review("get-a")
        self.assertIn("handoff-a", review["handoffs_after_access"])

    # 合成资料守卫：只有类别标签与虚构短文本
    def test_records_only_carry_categories_and_synthetic_text(self):
        for record in self.engine.records.values():
            self.assertIsInstance(record.text, str)
            self.assertLessEqual(len(record.text), 40)
            self.assertNotIn("patient", record.__dict__)
        # 全部状态码稳定声明
        from collab import STATUS_TEXT
        for status in (ALLOWED, WAIT_LICENSE, BLOCKED_SCOPE, BLOCKED_RELINK,
                       DENIED_NO_BASIS, DENIED_EMERGENCY, DENIED_QUALIFICATION,
                       DENIED_ON_DUTY, DENIED_CONSENT):
            self.assertIn(status, STATUS_TEXT)


class SyntheticWorkflow(unittest.TestCase):
    """用自构合成事件验证登记台补报、独立处置与代表授权的完整流程。"""

    def _engine(self):
        return Collaboration([
            synthetic_observation(0, "registry", "encounter", "c-backlog",
                                  {"site": "north", "local_no": "B-7",
                                   "patient_ref": None, "case_group": "group-a"}, []),
            synthetic_observation(1, "registry", "staff-proof", "reg",
                                  {"site": "north", "subject": "registrar-1",
                                   "role": "identity-link"}, []),
            synthetic_observation(2, "registry", "record", "r-backlog",
                                  {"category": "triage", "standalone": True,
                                   "text": "合成的移动表单补报。"}, ["c-backlog"]),
        ])

    def test_mobile_backlog_record_blocked_until_identity_clears(self):
        engine = self._engine()
        blocked = engine.evaluate_request("doctor-10", "c-backlog",
                                          ("r-backlog",), 5)
        self.assertEqual(blocked["decisions"][0]["status"], BLOCKED_SCOPE)
        engine.register_encounter("north", "B-7", "group-a", 6, "c-backlog-new")
        engine.confirm_identity("link-backlog", ("c-backlog",), "person-80",
                                "reg", 7)
        cleared = engine.evaluate_request("doctor-10", "c-backlog",
                                          ("r-backlog",), 8)
        # 核身后病例范围清晰；仍需同意或紧急依据才交付
        self.assertTrue(cleared["scope_clear"])
        self.assertNotEqual(cleared["decisions"][0]["status"], BLOCKED_SCOPE)

    def test_emergency_cross_group_relink_blocks_continued_read(self):
        engine = self._engine()
        rows = [
            synthetic_observation(0, "registry", "encounter", "c1",
                                  {"site": "north", "local_no": "A-1",
                                   "patient_ref": None, "case_group": "g1"}, []),
            synthetic_observation(0, "registry", "encounter", "c2",
                                  {"site": "north", "local_no": "A-2",
                                   "patient_ref": None, "case_group": "g2"}, []),
            synthetic_observation(1, "registry", "staff-proof", "reg",
                                  {"site": "north", "subject": "r1",
                                   "role": "identity-link"}, []),
            synthetic_observation(2, "consult", "staff-proof", "p1",
                                  {"issuer": "clinic-remote", "subject": "d1",
                                   "qualified": ["triage"], "expires": 90}),
            synthetic_observation(3, "floor", "shift", "s1",
                                  {"issuer": "floor-north", "doctor": "d1",
                                   "role": "respond", "from": 0, "until": 80,
                                   "case_group": "g1"}, ["c1"]),
            synthetic_observation(4, "floor", "emergency", "e1",
                                  {"reason": "患者无法及时表达",
                                   "allowed": ["triage"], "from": 4, "until": 40},
                                  ["c1", "s1", "p1"]),
            synthetic_observation(5, "registry", "record", "r1",
                                  {"category": "triage", "standalone": True,
                                   "text": "虚构急诊分诊。"}, ["c1"]),
        ]
        engine = Collaboration(rows)
        self.assertEqual(
            engine.evaluate_request("d1", "c1", ("r1",), 10)["decisions"][0]["status"],
            ALLOWED,
        )
        engine.relink_record("r1", "c2", "reg", 12)
        self.assertEqual(
            engine.evaluate_request("d1", "c2", ("r1",), 13)["decisions"][0]["status"],
            BLOCKED_RELINK,
        )


if __name__ == "__main__":
    unittest.main()
