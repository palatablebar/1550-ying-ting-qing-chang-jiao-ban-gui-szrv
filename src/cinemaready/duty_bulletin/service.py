from dataclasses import replace
from hashlib import sha256

from ..show_handoffs import service as intake_service
from ..show_handoffs.contracts import MeasureIssue, Issue
from ..turnover_calendar import service as cohort_service
from ..turnover_calendar import contracts as window_contract
from ..hall_signature import service as feature_service
from ..cleanup_trend import service as model_service
from ..slot_backcheck import service as calibration_service
from ..programming_mix import service as monitor_service
from ..usher_windows import service as dispatch_service
from ..hall_handover.service import stable_digest, evidence_bytes, data_fingerprint, policy_fingerprint
from .contracts import (BulletinError, BulletinTicket, LateArrival, ShiftBulletin,
                        SUSPENDED_VERSION_ID, TrainingBundle, TrainingUnavailable, VoidNotice)
from .registry import VersionRegistry


def _digest(value):
    return sha256(evidence_bytes(value)).hexdigest()[:16]


def intake_with_cutoff(records, cutoff_day, voided_keys=frozenset()):
    """按关窗工日截收入站。

    晚到单据（received > cutoff）在入站隔离并单独登记，关窗后再到的改单
    永远进不了当时采信集合，因此无法顶掉公报里的估时。
    """

    rejected = []
    late = []
    register = {}
    total = 0
    for total, raw in enumerate(records, 1):
        try:
            parsed = intake_service.read_assay(raw)
            if parsed.received > cutoff_day:
                raise MeasureIssue('received', 'AFTER_CUTOFF')
        except MeasureIssue as error:
            ref = str(raw.get('key', ''))[:64] if isinstance(raw, dict) else ''
            issue = Issue(total, ref, error.field, error.code)
            rejected.append(issue)
            if error.code == 'AFTER_CUTOFF':
                late.append(LateArrival(total, ref, int(raw.get('received', 0)), cutoff_day, error.code))
        else:
            register.setdefault(parsed.key, []).append((total, parsed))

    selected = []
    for key, rows in register.items():
        ranked = sorted(rows, key=lambda pair: (-pair[1].revision, pair[1].received, pair[0]))
        source_id, latest = ranked[0]
        if any(row.revision == latest.revision and row.signature() != latest.signature() for _, row in ranked[1:]):
            rejected.extend(Issue(number, key, 'revision', 'CONFLICTING_REVISION') for number, _ in ranked)
        else:
            selected.append(latest)
            rejected.extend(Issue(number, key, 'revision',
                                  'REPEATED_REVISION' if entry.revision == latest.revision else 'OLDER_REVISION')
                            for number, entry in ranked[1:])
    selected = tuple(sorted(selected, key=lambda rec: (rec.day, rec.key)))
    issues = tuple(sorted(rejected, key=lambda err: err.source_row))

    # 已被证实作废的单据整体从采信集合剔除（无论是否带实绩），并留下作废隔离原因。
    voided_rows = tuple(row for row in selected if row.key in voided_keys)
    if voided_rows:
        selected = tuple(row for row in selected if row.key not in {item.key for item in voided_rows})
        issues = issues + tuple(Issue(-1, row.key, 'outcome', 'ACTUAL_VOIDED') for row in voided_rows)
        issues = tuple(sorted(issues, key=lambda err: (err.source_row, err.key)))
    return selected, issues, tuple(late), total


def build_bundle(entries, cutoff_day, *, training_fault=None):
    """用关窗时刻可见的单据拟合配套版本：特征、模型、校准一次成型。

    training_fault 用于模拟重训环节失败（如训练管线报错），故障在特征
    落库之后、版本登记之前抛出，保证失败不会留下半成品版本。
    """

    calendar = replace(window_contract.WindowRule.standard(allow_censor=False), as_of=cutoff_day)
    history = cohort_service.build_windows(entries, calendar)
    cohort_service.model_inputs(history)
    feature_stamp = feature_service.fit_features(history.train)
    prepared = feature_service.transform_windows(history, feature_stamp)
    if training_fault is not None:
        raise BulletinError(training_fault)
    forecaster = model_service.fit_model(prepared.train, feature_stamp.fingerprint)

    predictions = {}
    for name, points in prepared.segments():
        if name != 'train':
            predictions[name] = model_service.predict(forecaster, points, feature_stamp.fingerprint)
    verification = calibration_service.prepare_verification(predictions['calibration'])
    replay_checked = calibration_service.validate_predictions(predictions['replay'], verification)
    report = calibration_service.performance(replay_checked)

    training_keys = tuple(row.key for row in history.train)
    train_digest = _digest([(row.key, row.revision, row.received, row.outcome) for row in history.train])
    calibration_digest = _digest([(row.key, row.outcome, row.score) for row in predictions['calibration']])
    return TrainingBundle(
        feature_fingerprint=feature_stamp.fingerprint,
        model_name=forecaster.name,
        model_fingerprint=forecaster.fingerprint,
        calibration_method=verification.method,
        calibration_parameters=verification.parameters,
        calibration_size=verification.size,
        training_keys=training_keys,
        train_digest=train_digest,
        calibration_digest=calibration_digest,
        replay_status=report.status,
        replay_count=report.count,
        replay_mae=report.mae), (feature_stamp, prepared, forecaster, verification, history)


def score_live_bundle(bundle, entries, cutoff_day):
    """用已登记的旧版重放当班估计：特征/模型/校准必须同版配套，禁止新估时配旧区间。"""

    calendar = replace(window_contract.WindowRule.standard(allow_censor=False), as_of=cutoff_day)
    history = cohort_service.build_windows(entries, calendar)
    feature_stamp = feature_service.fit_features(history.train)
    if feature_stamp.fingerprint != bundle.feature_fingerprint:
        raise BulletinError('旧版特征指纹与当前数据不兼容，不能套用该版本')
    prepared = feature_service.transform_windows(history, feature_stamp)
    forecaster = model_service.fit_model(prepared.train, feature_stamp.fingerprint)
    if forecaster.fingerprint != bundle.model_fingerprint:
        raise BulletinError('旧版模型指纹与重拟合结果不一致，禁止冒充历史版本')
    scored = model_service.predict(forecaster, prepared.live, feature_stamp.fingerprint)
    verification = replace(
        calibration_service.prepare_verification(
            model_service.predict(forecaster, prepared.calibration, feature_stamp.fingerprint)),
        method=bundle.calibration_method, parameters=bundle.calibration_parameters,
        size=bundle.calibration_size)
    checked_live = calibration_service.validate_predictions(scored, verification)
    baseline = monitor_service.fit_baseline(prepared.train, feature_stamp.fingerprint)
    drift = monitor_service.scan_current(baseline, prepared.live, feature_stamp.fingerprint)
    return checked_live, drift


class ShiftEngine:
    def __init__(self, registry: VersionRegistry | None = None):
        self.registry = registry or VersionRegistry()

    def prepare_shift(self, records, cutoff_day, *, retrain=True, training_fault=None):
        """关窗收单并决定当班生效版本。

        重训成功 → 登记新版并生效；重训失败 → 回退到未用过作废实绩且校准
        齐全的旧版；都没有 → 抛 TrainingUnavailable，当班暂停分派。
        """

        entries, issues, late, total = intake_with_cutoff(records, cutoff_day, self.registry.voided_keys())
        fallback_chain = []
        retrain_error = None
        bundle = None
        artifacts = None
        if retrain:
            try:
                bundle, fitted = build_bundle(entries, cutoff_day, training_fault=training_fault)
                if self.registry.is_polluted(bundle.version_id):
                    raise BulletinError('新拟合版本仍包含已作废实绩')
            except (ValueError, ArithmeticError) as error:
                retrain_error = str(error)
                bundle, fitted = None, None
        if bundle is None:
            selected_fallback = None
            for candidate in self.registry.clean_fallback(None):
                fallback_chain.append(candidate.bundle.version_id)
                try:
                    checked_live, drift = score_live_bundle(candidate.bundle, entries, cutoff_day)
                except (ValueError, ArithmeticError):
                    continue
                bundle = candidate.bundle
                artifacts = {'checked_live': checked_live, 'drift': drift}
                selected_fallback = bundle
                break
            if selected_fallback is None:
                raise TrainingUnavailable('重训失败且没有校准齐全的干净旧版，当班暂停分派')
        else:
            self.registry.register(bundle, cutoff_day)
            feature_stamp, prepared_runs, forecaster, verification, history = fitted
            scored = model_service.predict(forecaster, prepared_runs.live, feature_stamp.fingerprint)
            checked_live = calibration_service.validate_predictions(scored, verification)
            baseline = monitor_service.fit_baseline(prepared_runs.train, feature_stamp.fingerprint)
            drift = monitor_service.scan_current(baseline, prepared_runs.live, feature_stamp.fingerprint)
            artifacts = {'checked_live': checked_live, 'drift': drift}
        return {'entries': entries, 'issues': issues, 'late': late, 'total': total,
                'bundle': bundle, 'artifacts': artifacts, 'fallback_chain': tuple(fallback_chain),
                'retrain_error': retrain_error, 'retrain_attempted': retrain}

    def publish(self, records, cutoff_day, capacity, mode, *, shift_day=None,
                retrain=True, training_fault=None, allow_suspension=False):
        shift_day = cutoff_day if shift_day is None else shift_day
        suspension_reason = None
        try:
            prepared = self.prepare_shift(records, cutoff_day, retrain=retrain,
                                          training_fault=training_fault)
        except TrainingUnavailable as error:
            if not allow_suspension:
                raise
            suspension_reason = str(error)
            prepared = None

        entries = () if prepared is None else prepared['entries']
        data_hash = data_fingerprint(records)
        tickets = ()
        fallback_chain = ()
        retrain_error = None
        retrain_attempted = retrain
        bundle = None

        if suspension_reason is None:
            bundle = prepared['bundle']
            fallback_chain = prepared['fallback_chain']
            retrain_error = prepared['retrain_error']
            retrain_attempted = prepared['retrain_attempted']
            policy_hash = policy_fingerprint(capacity, mode, bundle.feature_fingerprint, bundle.model_name)
            checked_live = prepared['artifacts']['checked_live']
            drift = prepared['artifacts']['drift']
            plan = dispatch_service.plan_jobs(checked_live, drift.domain, capacity, mode)
            tickets = tuple(BulletinTicket(job.key, job.cohort, job.state, job.estimate,
                                           job.lower, job.upper, job.cost, job.reason) for job in plan.jobs)
        else:
            # 暂停分派：无生效版本，指纹仅锚定数据与策略，公报不携带任何估时票据
            policy_hash = stable_digest(('SUSPENDED', capacity, mode, data_hash))[:16]
            bundle = None

        bulletin_id = stable_digest((
            cutoff_day,
            SUSPENDED_VERSION_ID if bundle is None else bundle.version_id,
            data_hash, policy_hash,
            tuple((item.key, item.state, item.estimate) for item in tickets),
            suspension_reason is not None, capacity, mode))[:16]
        bulletin = ShiftBulletin(
            bulletin_id=bulletin_id, shift_day=shift_day, cutoff_day=cutoff_day,
            published_day=cutoff_day, version=bundle, data_fingerprint=data_hash,
            policy_fingerprint=policy_hash,
            accepted_keys=tuple(sorted(row.key for row in entries)),
            accepted_revision=tuple(sorted((row.key, row.revision) for row in entries)),
            tickets=tickets, capacity=capacity, mode=mode,
            suspended=suspension_reason is not None, suspension_reason=suspension_reason,
            fallback_versions=fallback_chain,
            retrain_attempted=retrain_attempted,
            retrain_error=retrain_error if suspension_reason is None else suspension_reason)
        return self.registry.publish(bulletin), prepared

    def close_window(self, bulletin_id, closed_day):
        return self.registry.close_window(bulletin_id, closed_day)

    def void_actual(self, key, voided_day, reason):
        notice = VoidNotice(key, voided_day, reason)
        return self.registry.void_actual(notice)

    def reproduce(self, bulletin: ShiftBulletin, records):
        """用关窗时刻的同一批单据复算，结果必须与签发票据逐单一致。"""

        if bulletin.suspended or bulletin.version is None:
            raise BulletinError('暂停分派的公报没有估时票据，无可复算内容')
        entries, issues, late, _ = intake_with_cutoff(
            records, bulletin.cutoff_day, self.registry.voided_keys())
        if tuple(sorted(row.key for row in entries)) != bulletin.accepted_keys:
            raise BulletinError('复算采信集合与公报存根不一致，回放不可复现')
        checked, drift = score_live_bundle(bulletin.version, entries, bulletin.cutoff_day)
        plan = dispatch_service.plan_jobs(checked, drift.domain, bulletin.capacity, bulletin.mode)
        reproduced = tuple(BulletinTicket(job.key, job.cohort, job.state, job.estimate,
                                          job.lower, job.upper, job.cost, job.reason) for job in plan.jobs)
        current = {(t.key, t.state, t.estimate, t.lower, t.upper, t.cost, t.reason) for t in reproduced}
        stored = {(t.key, t.state, t.estimate, t.lower, t.upper, t.cost, t.reason) for t in bulletin.tickets}
        if current != stored:
            raise BulletinError('复算结果与签发票据不符，回放被篡改或版本不配套')
        return reproduced, issues, late
