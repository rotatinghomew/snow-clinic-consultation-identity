"""场馆医疗点本地协作服务（合成演练资料）。

在 ``transcript.py`` 的只读取件端之上，实现身份补验、临时编号合并、普通/紧急
访问判定、成套资料交付、收件确认、撤回与交班、联络人限制及三类角色视图。

资料仅包含类别标签与虚构短文本，时间为演练启动后的秒数，区间一律含起点、
不含终点。服务只做合成数据协作，不处理任何真实患者信息。
"""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from transcript import load as load_feed

# 决策状态码（稳定声明的最少类别）
ALLOWED = "allowed"                     # 可交付
DENIED_NO_BASIS = "denied:no-basis"     # 无授权依据，临时编号不能授权
DENIED_QUALIFICATION = "denied:qualification"   # 缺少本单位派驻资格
DENIED_ON_DUTY = "denied:off-duty"      # 非当班接任人
DENIED_CONSENT = "denied:consent"       # 普通同意缺失、超出窗口或已撤回
DENIED_EMERGENCY = "denied:emergency-ended"     # 紧急依据超出期限或不随关联转移
WAIT_LICENSE = "pending:supplementary-license"  # 成套上下文只获准其一，等待补许可
BLOCKED_SCOPE = "blocked:scope-unclear"         # 病例范围未查清，限制下一次交付
BLOCKED_RELINK = "blocked:relink"               # 原临时访问不随重新关联转移

STATUS_TEXT = {
    ALLOWED: "可交付",
    DENIED_NO_BASIS: "不予交付：没有同意或紧急依据，临时就诊号不能授权",
    DENIED_QUALIFICATION: "不予交付：缺少本单位认证且在有效期内的派驻资格",
    DENIED_ON_DUTY: "不予交付：请求人不是当前当班接任人",
    DENIED_CONSENT: "不予交付：普通同意缺失、超出窗口或已撤回",
    DENIED_EMERGENCY: "不予交付：紧急登记已到期或不能沿旧别名/旧负责组继续使用",
    WAIT_LICENSE: "暂不交付：成套上下文尚缺补许可，不得给出会被误读为完整结果的片段",
    BLOCKED_SCOPE: "暂停交付：病例范围尚未查清，先限制下一次交付",
    BLOCKED_RELINK: "暂停交付：记录已关联新病例，原紧急临时访问失效",
}

CONTACT_ONLY = "contact"


class CollaborationError(Exception):
    """资料或操作不满足协作规则。"""


class AccessError(PermissionError):
    """角色无权执行该查看或操作。"""


def _inside(at: int, start: int, end: int) -> bool:
    """含起点、不含终点的时段判断。"""
    return start <= at < end


@dataclass(frozen=True)
class Case:
    case_id: str
    site: str
    local_no: str
    patient_ref: str | None
    case_group: str
    source: str
    observed_at: int


@dataclass(frozen=True)
class IdentityProof:
    record_id: str
    site: str
    subject: str
    role: str
    observed_at: int


@dataclass(frozen=True)
class QualificationProof:
    record_id: str
    issuer: str
    subject: str
    categories: tuple[str, ...]
    expires: int
    observed_at: int


@dataclass(frozen=True)
class Shift:
    record_id: str
    issuer: str
    doctor: str
    role: str
    start: int
    end: int
    case_group: str
    case_id: str


@dataclass(frozen=True)
class Handoff:
    record_id: str
    case_id: str
    from_subject: str
    to_subject: str
    effective_at: int


@dataclass(frozen=True)
class Emergency:
    record_id: str
    case_id: str
    shift_id: str
    proof_id: str
    reason: str
    categories: tuple[str, ...]
    start: int
    end: int
    observed_at: int


@dataclass(frozen=True)
class Consent:
    record_id: str
    case_id: str
    patient: str
    proof_id: str
    categories: tuple[str, ...]
    start: int
    end: int
    observed_at: int
    withdrawn_at: int | None = None

    def valid_at(self, at: int) -> bool:
        end = self.withdrawn_at if self.withdrawn_at is not None else self.end
        return self.start <= at < end


@dataclass
class ClinicalRecord:
    record_id: str
    origin_case_id: str
    case_id: str
    category: str
    standalone: bool
    group: str | None
    text: str
    source: str
    relink_history: tuple[tuple[str, str, str, int], ...] = ()


@dataclass(frozen=True)
class Retrieve:
    record_id: str
    at: int
    claimant: str
    proof_id: str | None
    case_id: str
    record_ids: tuple[str, ...]
    observed_at: int


@dataclass(frozen=True)
class ReceiptEvent:
    record_id: str
    delivery_ref: str
    state: str
    received_at: int | None
    record_ids: tuple[str, ...]
    observed_at: int


@dataclass(frozen=True)
class IdentityLink:
    record_id: str
    case_ids: tuple[str, ...]
    person: str
    confirmer: str
    confirmed_at: int


@dataclass(frozen=True)
class Liaison:
    record_id: str
    subject: str
    case_id: str
    allows: tuple[str, ...]


@dataclass(frozen=True)
class Segment:
    """合并后保留的每段诊疗来源与负责组。"""

    case_id: str
    site: str
    local_no: str
    case_group: str
    source: str


@dataclass(frozen=True)
class Decision:
    record_id: str
    category: str
    status: str
    reason: str
    basis: tuple[str, ...]
    missing: tuple[str, ...] = ()
    group: str | None = None

    def as_dict(self) -> dict:
        return {
            "record_id": self.record_id,
            "category": self.category,
            "group": self.group,
            "status": self.status,
            "reason": self.reason,
            "basis": list(self.basis),
            "missing": list(self.missing),
            "deliverable": self.status == ALLOWED,
        }


@dataclass(frozen=True)
class Delivery:
    delivery_ref: str
    record_ids: tuple[str, ...]
    state: str
    received_at: int | None

    def as_dict(self) -> dict:
        return {
            "delivery_ref": self.delivery_ref,
            "record_ids": list(self.record_ids),
            "state": self.state,
            "received_at": self.received_at,
        }


class Collaboration:
    """从来件流构建的本地协作策略引擎。"""

    def __init__(self, observations: list[dict]):
        self._rows = sorted(observations, key=lambda row: row["observed"])
        self.cases: dict[str, Case] = {}
        self.identity_proofs: dict[str, IdentityProof] = {}
        self.qualifications: dict[str, QualificationProof] = {}
        self.shifts: dict[str, Shift] = {}
        self.handoffs: list[Handoff] = []
        self.emergencies: dict[str, Emergency] = {}
        self.consents: dict[str, Consent] = {}
        self.records: dict[str, ClinicalRecord] = {}
        self.retrieves: dict[str, Retrieve] = {}
        self.receipt_events: list[ReceiptEvent] = []
        self.identity_links: list[IdentityLink] = []
        self.liaisons: dict[str, Liaison] = {}
        self._case_person: dict[str, str] = {}
        self._person_cases: dict[str, list[str]] = {}
        self._representatives: dict[str, set[str]] = {}
        for row in self._rows:
            self._ingest(row)

    # ------------------------------------------------------------------ 载入
    def _ingest(self, row: dict) -> None:
        kind = row["kind"]
        payload = row["payload"]
        rid = row["record_id"]
        relates = row["relates_to"]
        if kind == "encounter":
            case = Case(
                case_id=rid,
                site=payload["site"],
                local_no=payload["local_no"],
                patient_ref=payload.get("patient_ref"),
                case_group=payload["case_group"],
                source=row["source"],
                observed_at=row["observed"],
            )
            self.cases[rid] = case
            if case.patient_ref:
                self._bind_person(rid, case.patient_ref)
        elif kind == "staff-proof":
            if row["source"] == "registry":
                self.identity_proofs[rid] = IdentityProof(
                    record_id=rid,
                    site=payload["site"],
                    subject=payload["subject"],
                    role=payload["role"],
                    observed_at=row["observed"],
                )
            else:
                self.qualifications[rid] = QualificationProof(
                    record_id=rid,
                    issuer=payload["issuer"],
                    subject=payload["subject"],
                    categories=tuple(payload["qualified"]),
                    expires=payload["expires"],
                    observed_at=row["observed"],
                )
        elif kind == "shift":
            self.shifts[rid] = Shift(
                record_id=rid,
                issuer=payload["issuer"],
                doctor=payload["doctor"],
                role=payload["role"],
                start=payload["from"],
                end=payload["until"],
                case_group=payload["case_group"],
                case_id=relates[0],
            )
        elif kind == "handoff":
            self.handoffs.append(
                Handoff(
                    record_id=rid,
                    case_id=next(ref for ref in relates if ref in self.cases),
                    from_subject=payload["from_subject"],
                    to_subject=payload["to_subject"],
                    effective_at=payload["effective_at"],
                )
            )
        elif kind == "liaison":
            self.liaisons[rid] = Liaison(
                record_id=rid,
                subject=payload["subject"],
                case_id=relates[0],
                allows=tuple(payload["allowed"]),
            )
        elif kind == "emergency":
            case_id = next(ref for ref in relates if ref in self.cases)
            shift_id = next(ref for ref in relates if ref in self.shifts)
            proof_id = next(ref for ref in relates if ref in self.qualifications)
            emergency = Emergency(
                record_id=rid,
                case_id=case_id,
                shift_id=shift_id,
                proof_id=proof_id,
                reason=payload["reason"],
                categories=tuple(payload["allowed"]),
                start=payload["from"],
                end=payload["until"],
                observed_at=row["observed"],
            )
            self._validate_emergency(emergency)
            self.emergencies[rid] = emergency
        elif kind == "record":
            case_id = next(ref for ref in relates if ref in self.cases)
            self.records[rid] = ClinicalRecord(
                record_id=rid,
                origin_case_id=case_id,
                case_id=case_id,
                category=payload["category"],
                standalone=payload["standalone"],
                group=payload.get("group"),
                text=payload["text"],
                source=row["source"],
            )
        elif kind == "retrieve":
            proof_id = next((ref for ref in relates if ref in self.qualifications), None)
            case_ref = next((ref for ref in relates if ref in self.cases), None)
            if case_ref is None:
                emergency_ref = next(ref for ref in relates if ref in self.emergencies)
                case_ref = self.emergencies[emergency_ref].case_id
            self.retrieves[rid] = Retrieve(
                record_id=rid,
                at=payload["requested_at"],
                claimant=payload["claimant"],
                proof_id=proof_id,
                case_id=case_ref,
                record_ids=tuple(ref for ref in relates if ref in self.records),
                observed_at=row["observed"],
            )
        elif kind == "receipt":
            record_ids = tuple(ref for ref in relates if ref in self.records)
            self.receipt_events.append(
                ReceiptEvent(
                    record_id=rid,
                    delivery_ref=payload["delivery_ref"],
                    state=payload["state"],
                    received_at=payload.get("received_at"),
                    record_ids=record_ids,
                    observed_at=row["observed"],
                )
            )
        elif kind == "identity-link":
            link_cases = tuple(ref for ref in relates if ref in self.cases)
            proof_id = next(ref for ref in relates if ref in self.identity_proofs)
            proof = self.identity_proofs[proof_id]
            if proof.role != "identity-link":
                raise CollaborationError(f"{proof.subject} 不具备病例核身职责，不能确认编号同一")
            for case_id in link_cases:
                if self.cases[case_id].site != proof.site:
                    raise CollaborationError("核身职责只覆盖本医疗点内的临时就诊号")
            self.identity_links.append(
                IdentityLink(
                    record_id=rid,
                    case_ids=link_cases,
                    person=payload["person"],
                    confirmer=proof.subject,
                    confirmed_at=payload["confirmed_at"],
                )
            )
            for case_id in link_cases:
                self._bind_person(case_id, payload["person"])
        elif kind == "consent":
            case_id = next(ref for ref in relates if ref in self.cases)
            proof_id = next(ref for ref in relates if ref in self.qualifications)
            self.consents[rid] = Consent(
                record_id=rid,
                case_id=case_id,
                patient=payload["patient"],
                proof_id=proof_id,
                categories=tuple(payload["allow"]),
                start=payload["from"],
                end=payload["until"],
                observed_at=row["observed"],
            )
        elif kind == "withdraw":
            consent_id = next(ref for ref in relates if ref in self.consents)
            consent = self.consents[consent_id]
            self.consents[consent_id] = Consent(
                record_id=consent.record_id,
                case_id=consent.case_id,
                patient=consent.patient,
                proof_id=consent.proof_id,
                categories=consent.categories,
                start=consent.start,
                end=consent.end,
                observed_at=consent.observed_at,
                withdrawn_at=payload["effective_at"],
            )
        else:
            raise CollaborationError(f"未知来件类型：{kind}")

    def _validate_emergency(self, emergency: Emergency) -> None:
        if not emergency.reason:
            raise CollaborationError("紧急登记必须写明启用理由，供事后审阅")
        if emergency.end <= emergency.start:
            raise CollaborationError("紧急登记必须给出明确期限")
        shift = self.shifts[emergency.shift_id]
        proof = self.qualifications[emergency.proof_id]
        case = self.cases[emergency.case_id]
        if shift.case_group != case.case_group:
            raise CollaborationError("紧急接案证据必须来自同一负责组的当班排班")
        if not set(emergency.categories) <= set(proof.categories):
            raise CollaborationError("紧急类别超出独立资格证明的范围")

    def _bind_person(self, case_id: str, person: str) -> None:
        existed = self._case_person.get(case_id)
        if existed is not None and existed != person:
            raise CollaborationError(f"{case_id} 已核身为 {existed}，不能改挂到 {person}")
        self._case_person[case_id] = person
        self._person_cases.setdefault(person, [])
        if case_id not in self._person_cases[person]:
            self._person_cases[person].append(case_id)

    # ------------------------------------------------------------- 登记与合并
    def register_encounter(self, site: str, local_no: str, case_group: str,
                           observed_at: int, case_id: str, source: str = "registry") -> Case:
        """登记入口：接受医疗点内临时就诊号，身份可事后补验。"""
        case = Case(case_id, site, local_no, None, case_group, source, observed_at)
        self.cases[case_id] = case
        return case

    def confirm_identity(self, link_id: str, case_ids: tuple[str, ...], person: str,
                         confirmer_proof_id: str, confirmed_at: int) -> IdentityLink:
        """仅有核身职责的人可确认两个编号对应同一人；合并保留各段来源与负责组。"""
        proof = self.identity_proofs.get(confirmer_proof_id)
        if proof is None or proof.role != "identity-link":
            raise CollaborationError("只有具备此病例核身职责的人可以确认编号同一")
        for case_id in case_ids:
            case = self.cases.get(case_id)
            if case is None or case.site != proof.site:
                raise CollaborationError("核身职责只覆盖本医疗点内的临时就诊号")
        link = IdentityLink(link_id, tuple(case_ids), person, proof.subject, confirmed_at)
        self.identity_links.append(link)
        for case_id in case_ids:
            self._bind_person(case_id, person)
        return link

    def relink_record(self, record_id: str, target_case_id: str, confirmer_proof_id: str,
                      at: int) -> ClinicalRecord:
        """手工把记录关联到新病例；原紧急临时访问不随之转移，来源段仍保留。"""
        proof = self.identity_proofs.get(confirmer_proof_id)
        if proof is None or proof.role != "identity-link":
            raise CollaborationError("只有核身职责人员可以手工关联记录")
        record = self.records[record_id]
        target = self.cases[target_case_id]
        if record.case_id == target_case_id:
            return record
        record.relink_history = record.relink_history + (
            (record.case_id, target_case_id, proof.subject, at),
        )
        record.case_id = target_case_id
        if target.patient_ref or target_case_id in self._case_person:
            # 仅建立病例归属，不改变记录原始来源段。
            pass
        return record

    def person_of(self, case_id: str) -> str | None:
        return self._case_person.get(case_id)

    def folder(self, person: str) -> dict:
        """合成病例：按人合并，逐段保留站点、临时号、负责组与来源。"""
        case_ids = self._person_cases.get(person, [])
        segments = [
            Segment(
                case_id=cid,
                site=self.cases[cid].site,
                local_no=self.cases[cid].local_no,
                case_group=self.cases[cid].case_group,
                source=self.cases[cid].source,
            )
            for cid in case_ids
        ]
        return {"person": person, "segments": [s.__dict__ for s in segments]}

    def add_representative(self, person: str, representative: str) -> None:
        self._representatives.setdefault(person, set()).add(representative)

    # ------------------------------------------------------------- 资格与当班
    def valid_proof(self, doctor: str, at: int,
                    category: str | None = None) -> QualificationProof | None:
        """返回医生以本单位认证身份持有的有效资格（可按类别过滤）。"""
        candidates = [
            proof for proof in self.qualifications.values()
            if proof.subject == doctor and proof.expires > at
            and (category is None or category in proof.categories)
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda proof: proof.expires)

    def missing_qualifications(self, doctor: str, categories: tuple[str, ...],
                               at: int) -> tuple[str, ...]:
        held = {
            category
            for proof in self.qualifications.values()
            if proof.subject == doctor and proof.expires > at
            for category in proof.categories
        }
        return tuple(category for category in categories if category not in held)

    def owner_at(self, case_id: str, at: int) -> str | None:
        """确定病例在某时刻的当班接任人（应用交班链）。"""
        person = self._case_person.get(case_id)
        case_ids = self._person_cases.get(person, [case_id]) if person else [case_id]
        covering = [
            shift for shift in self.shifts.values()
            if shift.case_id in case_ids and _inside(at, shift.start, shift.end)
        ]
        if not covering:
            return None
        relevant_handoffs = sorted(
            (h for h in self.handoffs if h.case_id in case_ids and h.effective_at <= at),
            key=lambda h: h.effective_at,
        )
        if relevant_handoffs:
            latest = relevant_handoffs[-1]
            if any(shift.doctor == latest.to_subject for shift in covering):
                return latest.to_subject
            return None
        owners = {shift.doctor for shift in covering}
        return next(iter(owners)) if len(owners) == 1 else None

    # ------------------------------------------------------------- 授权依据
    def _emergency_basis(self, doctor: str, access_case_id: str,
                         record: ClinicalRecord, at: int) -> Emergency | None:
        for emergency in self.emergencies.values():
            if emergency.case_id != access_case_id:
                continue  # 紧急授权绑定原别名，换病例编号不延续
            if not _inside(at, emergency.start, emergency.end):
                continue
            if record.category not in emergency.categories:
                continue
            proof = self.qualifications[emergency.proof_id]
            shift = self.shifts[emergency.shift_id]
            if proof.subject != doctor:
                continue
            if proof.expires <= at or not _inside(at, shift.start, shift.end):
                continue
            # 记录已手工关联到另一别名/另一负责组时，原临时访问失效。
            if record.case_id != emergency.case_id:
                continue
            if self.cases[record.case_id].case_group != shift.case_group:
                continue
            return emergency
        return None

    def _consent_basis(self, doctor: str, access_case_id: str,
                       record: ClinicalRecord, at: int) -> Consent | None:
        person = self._case_person.get(access_case_id)
        if person is None:
            return None
        proof = self.valid_proof(doctor, at, record.category)
        if proof is None or self.owner_at(access_case_id, at) != doctor:
            return None
        case_ids = self._person_cases.get(person, [access_case_id])
        for consent in self.consents.values():
            if consent.patient != person or consent.case_id not in case_ids:
                continue
            if consent.proof_id != proof.record_id:
                continue
            if record.category not in consent.categories or not consent.valid_at(at):
                continue
            return consent
        return None

    def _record_basis(self, doctor: str, access_case_id: str,
                      record: ClinicalRecord, at: int):
        emergency = self._emergency_basis(doctor, access_case_id, record, at)
        if emergency is not None:
            return "emergency", emergency
        consent = self._consent_basis(doctor, access_case_id, record, at)
        if consent is not None:
            return "consent", consent
        return None, None

    # ------------------------------------------------------------- 交付判定
    def evaluate_request(self, doctor: str, case_id: str,
                         record_ids: tuple[str, ...], at: int) -> dict:
        """当班医护的新就诊请求判定：份额、收件状态、缺的资格。"""
        if case_id not in self.cases:
            raise CollaborationError(f"未知病例 {case_id}")
        records = [self.records[rid] for rid in record_ids]
        categories = tuple(sorted({record.category for record in records}))
        missing = self.missing_qualifications(doctor, categories, at)
        owner = self.owner_at(case_id, at)
        scope_clear = self._case_person.get(case_id) is not None

        decisions: list[Decision] = []
        handled_groups: set[str] = set()
        for record in records:
            if not record.standalone and record.group:
                if record.group in handled_groups:
                    continue
                group_members = [
                    other for other in self.records.values()
                    if other.group == record.group and other.case_id == record.case_id
                ]
                handled_groups.add(record.group)
                decisions.extend(
                    self._decide_group(doctor, case_id, group_members, at, scope_clear)
                )
            else:
                decisions.append(
                    self._decide_standalone(doctor, case_id, record, at, scope_clear)
                )

        shareable = tuple(
            decision.category for decision in decisions if decision.status == ALLOWED
        )
        return {
            "at": at,
            "doctor": doctor,
            "case_id": case_id,
            "scope_clear": scope_clear,
            "owner": owner,
            "actor_is_owner": owner == doctor,
            "missing_qualifications": list(missing),
            "shareable_categories": list(shareable),
            "decisions": [decision.as_dict() for decision in decisions],
            "deliveries": [
                delivery.as_dict()
                for delivery in self.deliveries(as_of=None)
                if set(delivery.record_ids) & set(record_ids)
            ],
        }

    def _decide_standalone(self, doctor, case_id, record, at, scope_clear) -> Decision:
        kind, basis = self._record_basis(doctor, case_id, record, at)
        if kind is not None:
            return Decision(record.record_id, record.category, ALLOWED,
                            STATUS_TEXT[ALLOWED], (basis.record_id,), group=record.group)
        return self._deny(record, at, scope_clear, standalone=True)

    def _decide_group(self, doctor, case_id, members, at, scope_clear) -> list[Decision]:
        grounded: list[tuple[str, object]] = []
        for member in members:
            kind, basis = self._record_basis(doctor, case_id, member, at)
            grounded.append((kind, basis))
        if all(kind is not None for kind, _ in grounded):
            return [
                Decision(member.record_id, member.category, ALLOWED,
                         STATUS_TEXT[ALLOWED], (basis.record_id,), group=member.group)
                for member, (kind, basis) in zip(members, grounded)
            ]
        if any(kind is not None for kind, _ in grounded):
            licensed = {
                member.category for member, (kind, _) in zip(members, grounded)
                if kind is not None
            }
            missing = tuple(sorted(
                member.category for member, (kind, _) in zip(members, grounded)
                if kind is None
            ))
            return [
                Decision(member.record_id, member.category, WAIT_LICENSE,
                         STATUS_TEXT[WAIT_LICENSE],
                         tuple(basis.record_id for kind, basis in grounded if kind is not None),
                         missing=missing, group=member.group)
                for member in members
            ]
        return [self._deny(member, at, scope_clear, standalone=False,
                           licensed_peers=tuple(sorted(licensed)) if False else ())
                for member in members]

    def _deny(self, record: ClinicalRecord, at: int, scope_clear: bool,
              standalone: bool, licensed_peers: tuple[str, ...] = ()) -> Decision:
        if record.case_id != record.origin_case_id:
            return Decision(record.record_id, record.category, BLOCKED_RELINK,
                            STATUS_TEXT[BLOCKED_RELINK], (), group=record.group)
        if not scope_clear:
            return Decision(record.record_id, record.category, BLOCKED_SCOPE,
                            STATUS_TEXT[BLOCKED_SCOPE], (), group=record.group)
        emergency = next(
            (ex for ex in self.emergencies.values()
             if record.category in ex.categories and at >= ex.end),
            None,
        )
        if emergency is not None:
            return Decision(record.record_id, record.category, DENIED_EMERGENCY,
                            STATUS_TEXT[DENIED_EMERGENCY], (emergency.record_id,),
                            group=record.group)
        return Decision(record.record_id, record.category, DENIED_NO_BASIS,
                        STATUS_TEXT[DENIED_NO_BASIS], (), group=record.group)

    def evaluate_retrieve(self, retrieve_id: str, as_of: int | None = None) -> dict:
        """对会诊端实际提出的调取请求做事后/当时判定。"""
        retrieve = self.retrieves[retrieve_id]
        evaluation = self.evaluate_request(
            retrieve.claimant, retrieve.case_id, retrieve.record_ids, retrieve.at
        )
        evaluation["retrieve_id"] = retrieve_id
        evaluation["deliveries"] = [
            delivery.as_dict()
            for delivery in self.deliveries(as_of=as_of)
            if set(delivery.record_ids) & set(retrieve.record_ids)
        ]
        return evaluation

    # ------------------------------------------------------------- 收件流水
    def deliveries(self, as_of: int | None = None) -> list[Delivery]:
        """按交付编号汇总会诊端分别确认的实际收件事实，unknown 为尚未确认。"""
        grouped: dict[str, list[ReceiptEvent]] = {}
        for event in self.receipt_events:
            if as_of is not None and event.observed_at > as_of:
                continue
            grouped.setdefault(event.delivery_ref, []).append(event)
        result = []
        for ref, events in grouped.items():
            events = sorted(events, key=lambda event: event.observed_at)
            record_ids = tuple(sorted({rid for event in events for rid in event.record_ids}))
            explicit = [event for event in events if event.state != "unknown"]
            received = [event for event in events if event.state == "received"]
            if received:
                state = "received"
                received_at = min(event.received_at for event in received
                                  if event.received_at is not None)
            elif explicit:
                last = explicit[-1]
                state = last.state
                received_at = last.received_at
            else:
                state = "unknown"
                received_at = None
            result.append(Delivery(ref, record_ids, state, received_at))
        return sorted(result, key=lambda delivery: delivery.delivery_ref)

    # ------------------------------------------------------------- 角色视图
    def staff_view(self, doctor: str, case_id: str, at: int) -> dict:
        """当班医护：份额、收件状态、缺的资格一目了然。"""
        record_ids = tuple(
            rid for rid, record in self.records.items()
            if record.case_id == case_id or record.origin_case_id == case_id
        )
        view = self.evaluate_request(doctor, case_id, record_ids, at)
        view["role"] = "on-duty-staff"
        return view

    def patient_view(self, person: str, viewer: str) -> dict:
        """患者或获准代表：查看自己资料的使用范围与撤回结果。"""
        if viewer != person and viewer not in self._representatives.get(person, set()):
            raise AccessError("只有患者本人或获准代表可以查看使用范围")
        case_ids = self._person_cases.get(person, [])
        consents = []
        for consent in self.consents.values():
            if consent.patient != person:
                continue
            doctor = self.qualifications[consent.proof_id].subject
            consents.append({
                "consent_id": consent.record_id,
                "doctor": doctor,
                "categories": list(consent.categories),
                "window": [consent.start,
                           consent.withdrawn_at if consent.withdrawn_at is not None
                           else consent.end],
                "withdrawn": consent.withdrawn_at is not None,
                "withdrawn_at": consent.withdrawn_at,
                "result": ("已撤回：撤回后普通会诊不再放行，已结束的收件事实保留"
                           if consent.withdrawn_at is not None else "有效"),
            })
        emergency_uses = []
        for emergency in self.emergencies.values():
            if emergency.case_id not in case_ids:
                continue
            doctor = self.qualifications[emergency.proof_id].subject
            emergency_uses.append({
                "emergency_id": emergency.record_id,
                "reason": emergency.reason,
                "doctor": doctor,
                "categories": list(emergency.categories),
                "window": [emergency.start, emergency.end],
                "case_alias": self.cases[emergency.case_id].local_no,
            })
        receipts = [
            delivery.as_dict()
            for delivery in self.deliveries()
            if any(self.records[rid].origin_case_id in case_ids
                   or self.records[rid].case_id in case_ids
                   for rid in delivery.record_ids)
        ]
        return {
            "role": "patient",
            "person": person,
            "folder": self.folder(person),
            "ordinary_consents": consents,
            "emergency_uses": emergency_uses,
            "actual_receipts": receipts,
            "history_note": "撤回不改写已结束的会诊，也不恢复已失去紧急依据的访问",
        }

    def privacy_review(self, retrieve_id: str) -> dict:
        """隐私负责人：核查早期访问在后续姓名核对或交班后是否需要纠正。"""
        retrieve = self.retrieves[retrieve_id]
        then_view = self.evaluate_retrieve(retrieve_id, as_of=retrieve.observed_at)
        case = self.cases[retrieve.case_id]
        emergency = next(
            (ex for ex in self.emergencies.values() if ex.case_id == retrieve.case_id),
            None,
        )
        evidence = {
            "retrieve_id": retrieve_id,
            "at": retrieve.at,
            "claimant": retrieve.claimant,
            "identity_at_that_time": self._case_person.get(retrieve.case_id, "未核身"),
            "case_alias_at_that_time": case.local_no,
            "responsible_group": case.case_group,
        }
        if emergency is not None:
            shift = self.shifts[emergency.shift_id]
            proof = self.qualifications[emergency.proof_id]
            evidence["emergency"] = {
                "id": emergency.record_id,
                "reason": emergency.reason,
                "window": [emergency.start, emergency.end],
                "shift_evidence": shift.record_id,
                "qualification_proof": proof.record_id,
                "issuer": proof.issuer,
                "proof_expires": proof.expires,
            }
        evidence["receipts"] = [
            delivery.as_dict()
            for delivery in self.deliveries()
            if set(delivery.record_ids) & set(retrieve.record_ids)
        ]

        reasons: list[str] = []
        correction_required = False
        person = self._case_person.get(retrieve.case_id)
        if person is not None:
            groups = {self.cases[cid].case_group
                      for cid in self._person_cases.get(person, [])}
            if len(groups) > 1:
                correction_required = True
                reasons.append("姓名核对后发现合并段分属不同负责组，继续访问须按新归属重新授权")
        if emergency is not None:
            later = [
                later_id for later_id, other in self.retrieves.items()
                if other.claimant == retrieve.claimant
                and other.at >= emergency.end
                and set(other.record_ids) & set(retrieve.record_ids)
            ]
            if later:
                correction_required = True
                reasons.append("紧急期限结束后仍有同医生调取，原临时依据不能继续支撑")
        handoffs_after = [
            h.record_id for h in self.handoffs
            if (person is None
                or h.case_id in self._person_cases.get(person, []))
            and h.effective_at > retrieve.at
        ]
        if handoffs_after and not correction_required:
            reasons.append("交班已发生：历史收件保留，后续访问以新任当班人资格重新判定")
        if not reasons:
            reasons.append("当时证据链完整且与后续核身/交班一致，历史访问无需纠正")
        review = {
            "role": "privacy-officer",
            "correction_required": correction_required,
            "reasons": reasons,
            "handoffs_after_access": handoffs_after,
            "evidence": evidence,
            "then_decisions": then_view["decisions"],
            "immutability_note": "当时身份证明、授权依据与实际收件事实只追加、不改写",
        }
        return review

    def liaison_deliveries(self, liaison_id: str) -> dict:
        """挂名随队联络人：只能查联系是否送达，看不到病历内容与患者归属。"""
        liaison = self.liaisons.get(liaison_id)
        if liaison is None:
            raise AccessError("未登记的联络人")
        if liaison.allows != (CONTACT_ONLY,):
            raise AccessError("联络人仅有联系送达查询权")
        case = self.cases[liaison.case_id]
        visible = []
        for delivery in self.deliveries():
            if any(self.records[rid].case_id == liaison.case_id
                   or self.records[rid].origin_case_id == liaison.case_id
                   for rid in delivery.record_ids):
                visible.append({
                    "delivery_ref": delivery.delivery_ref,
                    "state": delivery.state,
                    "received_at": delivery.received_at,
                })
        return {
            "role": "liaison",
            "subject": liaison.subject,
            "assigned_case_site": case.site,
            "patient_ref": "***",
            "deliveries": visible,
            "note": "仅显示联系/交付是否送达，病历类别、正文与患者归属均不可见",
        }

    def liaison_attribution_lookup(self, liaison_id: str) -> None:
        """联络人试图借撤回或重新挂号探查隐藏患者归属：一律拒绝。"""
        liaison = self.liaisons.get(liaison_id)
        if liaison is None or liaison.allows != (CONTACT_ONLY,):
            raise AccessError("未登记的联络人")
        raise AccessError("联络人无权读取患者归属，撤回与重新挂号不开放该查询")


# ---------------------------------------------------------------------- HTTP
def _handler(engine: Collaboration):
    class ServiceHandler(BaseHTTPRequestHandler):
        def reply(self, status, body):
            encoded = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self):
            parts = [segment for segment in urlsplit(self.path).path.split("/") if segment]
            try:
                if parts == ["cases"]:
                    self.reply(200, [engine.folder(person)
                                     for person in engine._person_cases])
                elif len(parts) == 2 and parts[0] == "cases":
                    person = engine.person_of(parts[1])
                    self.reply(200, engine.folder(person) if person else
                               {"case_id": parts[1], "person": None})
                elif len(parts) == 2 and parts[0] == "retrieves":
                    self.reply(200, engine.evaluate_retrieve(parts[1]))
                elif len(parts) == 2 and parts[0] == "persons":
                    self.reply(200, engine.patient_view(parts[1], parts[1]))
                elif len(parts) == 2 and parts[0] == "reviews":
                    self.reply(200, engine.privacy_review(parts[1]))
                elif len(parts) == 2 and parts[0] == "liaisons":
                    self.reply(200, engine.liaison_deliveries(parts[1]))
                elif parts and parts[0] == "staff":
                    query = dict(segment.split("=", 1)
                                 for segment in urlsplit(self.path).query.split("&")
                                 if segment)
                    self.reply(200, engine.staff_view(
                        query["doctor"], query["case"], int(query["at"])))
                else:
                    self.reply(404, {"message": "未找到资料入口"})
            except (CollaborationError, AccessError) as error:
                self.reply(403, {"message": str(error)})
            except KeyError as error:
                self.reply(404, {"message": f"缺少对象：{error.args[0]}"})

    return ServiceHandler


def build_engine(data_root: Path | None = None) -> Collaboration:
    _, observations = load_feed(data_root) if data_root else load_feed()
    return Collaboration(observations)


def build_snapshot(cutoff: int, data_root: Path | None = None) -> Collaboration:
    """构建只含 observed <= cutoff 来件的快照，用于复核当时事实。"""
    _, observations = load_feed(data_root) if data_root else load_feed()
    return Collaboration([row for row in observations if row["observed"] <= cutoff])


def serve(host: str, port: int) -> ThreadingHTTPServer:
    engine = build_engine()
    return ThreadingHTTPServer((host, port), _handler(engine))


# ---------------------------------------------------------------------- 演示
def demo() -> None:
    engine = build_engine()
    print("== 1. 登记：临时就诊号可先于身份，T-16 在 north/east 是两个病例 ==")
    for cid in ("case-old", "case-else", "case-new"):
        case = engine.cases[cid]
        print(f"  {cid}: site={case.site} 临时号={case.local_no} "
              f"负责组={case.case_group} 核身={engine.person_of(cid)}")

    print("\n== 2. 紧急接案（t=9）：只放稳定声明的最少类别 triage ==")
    for decision in engine.evaluate_retrieve("get-a", as_of=17)["decisions"]:
        print(f"  {decision['record_id']} -> {decision['status']}：{decision['reason']}")
    print("  交付确认（t=17 视角）：",
          [(d.delivery_ref, d.state) for d in engine.deliveries(as_of=17)])

    print("\n== 3. 核身合并（t=32）：仅核身岗可确认，逐段保留来源与负责组 ==")
    print(" ", engine.folder("person-72"))

    print("\n== 4. 普通会诊三要件：派驻资格 + 当班接任 + 患者同意 ==")
    view = engine.evaluate_request("doctor-10", "case-new",
                                   ("record-image", "record-detail"), 40)
    for decision in view["decisions"]:
        print(f"  t=40 {decision['record_id']} -> {decision['status']}")
    partial_rows = [row for row in engine._rows
                    if row["record_id"] not in ("consent-case", "withdraw-case")]
    partial_rows.append({
        "observed": 36, "source": "patient", "kind": "consent",
        "record_id": "consent-partial",
        "relates_to": ["case-new", "doctor-a"],
        "payload": {"patient": "person-72", "allow": ["image"],
                    "from": 36, "until": 120},
    })
    partial_engine = Collaboration(partial_rows)
    partial = partial_engine.evaluate_request(
        "doctor-10", "case-new", ("record-image",), 40)
    print("  成套上下文只获准一份：", partial["decisions"][0]["status"],
          "（", partial["decisions"][0]["reason"], "）")

    print("\n== 5. 撤回（t=64）与交班（t=65）后，新请求 get-b（t=67） ==")
    for decision in engine.evaluate_retrieve("get-b")["decisions"]:
        print(f"  {decision['record_id']} -> {decision['status']}：{decision['reason']}")
    print("  历史收件不因撤回改写：",
          [(d.delivery_ref, d.state, d.received_at) for d in engine.deliveries()])

    print("\n== 6. 联络人只看送达，看不到归属 ==")
    print(" ", engine.liaison_deliveries("liaison-a"))

    print("\n== 7. 隐私负责人复核早期紧急访问 ==")
    review = engine.privacy_review("get-a")
    print("  需纠正：", review["correction_required"], "|", review["reasons"])


def main() -> None:
    parser = argparse.ArgumentParser(description="场馆医疗点本地协作服务（合成资料）")
    parser.add_argument("--port", type=int, help="本机监听端口；不传则运行演练叙事")
    args = parser.parse_args()
    if args.port is None:
        demo()
        return
    with serve("127.0.0.1", args.port) as server:
        print(f"本地协作服务端口 {server.server_address[1]}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
