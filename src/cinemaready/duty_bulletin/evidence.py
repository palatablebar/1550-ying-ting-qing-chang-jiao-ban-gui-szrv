"""当班公报的导出凭证：工作台显示与下载文件共用同一份对账视图。"""

from .contracts import ShiftBulletin
from .registry import VersionRegistry


def version_evidence(registry: VersionRegistry):
    rows = []
    for entry in registry.versions():
        bundle = entry.bundle
        rows.append({'版本号': bundle.version_id, '状态': '生效' if entry.active else '已停用',
                     '建成工日': entry.built_at_day, '停用工日': entry.superseded_day or '—',
                     '特征指纹': bundle.feature_fingerprint, '模型指纹': bundle.model_fingerprint,
                     '校准方法': bundle.calibration_method, '校准样本': bundle.calibration_size,
                     '校准区间指纹': bundle.calibration_digest,
                     '训练单量': len(bundle.training_keys),
                     '污染实绩': '、'.join(sorted(registry.pollution(bundle.version_id))) or '—',
                     '回放MAE': bundle.replay_mae})
    return rows


def void_evidence(registry: VersionRegistry):
    return [notice.evidence() for notice in registry.void_notices()]


def bulletin_evidence(bulletin: ShiftBulletin):
    version = bulletin.version
    return {'公报编号': bulletin.bulletin_id, '当班工日': bulletin.shift_day,
            '关窗工日': bulletin.cutoff_day, '签发工日': bulletin.published_day,
            '关窗状态': '已关窗' if bulletin.closed else '当班中',
            '暂停分派': bulletin.suspended, '暂停原因': bulletin.suspension_reason or '—',
            '生效版本': bulletin.effective_version_id,
            '特征指纹': None if version is None else version.feature_fingerprint,
            '模型': None if version is None else version.model_name,
            '模型指纹': None if version is None else version.model_fingerprint,
            '校准方法': None if version is None else version.calibration_method,
            '校准区间指纹': None if version is None else version.calibration_digest,
            '数据指纹': bulletin.data_fingerprint, '策略指纹': bulletin.policy_fingerprint,
            '采信单据数': len(bulletin.accepted_keys),
            '回退版本链': '、'.join(bulletin.fallback_versions) or '—',
            '重训已尝试': bulletin.retrain_attempted,
            '重训失败原因': bulletin.retrain_error or '—'}


def export_credential(bulletin: ShiftBulletin, registry: VersionRegistry):
    """完整导出凭证：版本、采信实绩、票据三者可在同一文件内对账。"""

    accepted = [{'单号': key, '版次': revision} for key, revision in bulletin.accepted_revision]
    return {'公报': bulletin_evidence(bulletin),
            '版本溯源': None if bulletin.version is None else bulletin.version.lineage(),
            '采信实绩': accepted,
            '当班票据': [ticket.record() for ticket in bulletin.tickets],
            '作废登记': void_evidence(registry),
            '版本登记册': version_evidence(registry)}
